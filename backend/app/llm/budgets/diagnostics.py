"""Operational CLI for inspecting persistent global provider budget state.

Usage:
    cd backend && uv run --locked python -m app.llm.budgets.diagnostics [--json]

Strictly reads local PostgreSQL tables via ProviderBudgetService without
triggering any LLM call or external provider API request.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

from app.core.config import Settings, get_settings
from app.db.session import get_engine, get_session_factory
from app.llm.budgets.service import provider_budget_service
from app.schemas.provider_budget import ProviderBudgetDiagnosticsSnapshot


def _collect_targets(settings: Settings) -> list[tuple[str, str, str]]:
    """Return configured (role, provider, model) tuples to inspect."""
    targets: list[tuple[str, str, str]] = [
        ("primary", settings.llm_provider, settings.llm_model),
    ]
    if settings.llm_failover_enabled and settings.llm_fallback_provider:
        fb_model = settings.llm_fallback_model or settings.llm_model
        if (
            settings.llm_fallback_provider.lower() != settings.llm_provider.lower()
            or fb_model != settings.llm_model
        ):
            targets.append(("fallback", settings.llm_fallback_provider, fb_model))
    return targets


async def collect_budget_diagnostics(
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Read current PostgreSQL budget snapshots for configured providers."""
    cfg = settings or get_settings()
    session_factory = get_session_factory()
    entries: list[dict[str, Any]] = []
    try:
        async with session_factory() as db:
            for role, provider_name, model_name in _collect_targets(cfg):
                snap: ProviderBudgetDiagnosticsSnapshot = (
                    await provider_budget_service.get_diagnostics(
                        db,
                        provider_name=provider_name,
                        model_name=model_name,
                        settings=cfg,
                    )
                )
                entries.append(
                    {
                        "role": role,
                        "snapshot": snap.model_dump(mode="json"),
                    }
                )
    finally:
        await get_engine().dispose()

    return {
        "global_budget_enabled": cfg.llm_global_budget_enabled,
        "failover_enabled": cfg.llm_failover_enabled,
        "providers": entries,
    }


def _format_limit(used: int, reserved: int, limit: int | None) -> str:
    if limit is None:
        return f"accounted={used} reserved={reserved} (limit=unconfigured)"
    remaining = max(0, limit - used - reserved)
    return f"accounted={used} reserved={reserved} limit={limit} remaining={remaining}"


def _print_human(payload: dict[str, Any]) -> None:
    print(f"AnalytIQ Global Provider Budgets (enabled={payload['global_budget_enabled']})")
    print("-" * 72)
    for item in payload["providers"]:
        role = item["role"]
        s = item["snapshot"]
        print(
            f"[{role.upper()}] provider={s['provider']} model={s['model']} scope={s['scope_key']}"
        )
        print(
            f"  verification={s['verification_status']} enforced={s['enforced']} "
            f"available={s['available']} daily_reset={s['daily_reset_mode']} "
            f"accounting={s['accounting_mode']}"
        )
        rpm_str = _format_limit(
            s["minute_accounted_requests"], s["minute_reserved_requests"], s["rpm_limit"]
        )
        tpm_str = _format_limit(
            s["minute_accounted_tokens"], s["minute_reserved_tokens"], s["tpm_limit"]
        )
        rpd_str = _format_limit(
            s["daily_accounted_requests"], s["daily_reserved_requests"], s["rpd_limit"]
        )
        tpd_str = (
            _format_limit(s["daily_accounted_tokens"], s["daily_reserved_tokens"], s["tpd_limit"])
            if s.get("tpd_applicable", True)
            else (
                f"not_applicable (accounted={s['daily_accounted_tokens']} "
                f"reserved={s['daily_reserved_tokens']})"
            )
        )
        print(f"  RPM: {rpm_str}")
        print(f"  TPM: {tpm_str}")
        print(f"  RPD: {rpd_str}")
        print(f"  TPD: {tpd_str}")
        print(
            f"  anomalies: unknown_usage_attempts={s['unknown_usage_attempts']} "
            f"estimation_overruns={s['estimation_overruns']}"
        )
        if s["limiting_dimensions"]:
            print(f"  limiting_dimensions: {', '.join(s['limiting_dimensions'])}")
        if s["estimated_recovery_at"]:
            print(f"  estimated_recovery_at: {s['estimated_recovery_at']}")
        print(f"  server_time: {s['server_time']}")
        print("-" * 72)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Inspect AnalytIQ PostgreSQL global AI provider budget state."
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args()
    payload = asyncio.run(collect_budget_diagnostics())
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        _print_human(payload)


if __name__ == "__main__":
    main()
