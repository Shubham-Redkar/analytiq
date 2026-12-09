"""Provider-specific global budget policies and window boundary calculations."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.config import Settings
from app.llm.budgets.contracts import (
    DailyResetMode,
    ProviderBudgetPolicy,
    TokenAccountingMode,
)

_PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def compute_window_boundaries(
    db_now: datetime,
    daily_reset_mode: DailyResetMode,
) -> tuple[datetime, datetime, datetime, datetime]:
    """Compute authoritative UTC window boundaries from ``db_now``.

    Returns:
        ``(minute_start, next_minute_reset, daily_start, next_daily_reset)``
    """
    now_utc = db_now.replace(tzinfo=UTC) if db_now.tzinfo is None else db_now.astimezone(UTC)
    minute_start = now_utc - timedelta(seconds=60)
    next_minute_reset = now_utc + timedelta(seconds=60)

    if daily_reset_mode == DailyResetMode.UTC_MIDNIGHT:
        daily_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        next_daily_reset = daily_start + timedelta(days=1)
    elif daily_reset_mode == DailyResetMode.PACIFIC_MIDNIGHT:
        now_pt = now_utc.astimezone(_PACIFIC_TZ)
        pt_midnight = now_pt.replace(hour=0, minute=0, second=0, microsecond=0)
        next_pt_midnight = pt_midnight + timedelta(days=1)
        daily_start = pt_midnight.astimezone(UTC)
        next_daily_reset = next_pt_midnight.astimezone(UTC)
    else:
        # ROLLING_24H
        daily_start = now_utc - timedelta(hours=24)
        next_daily_reset = now_utc + timedelta(hours=24)

    return minute_start, next_minute_reset, daily_start, next_daily_reset


def build_provider_budget_policy(
    *,
    provider_name: str,
    model_name: str,
    settings: Settings,
) -> ProviderBudgetPolicy:
    """Resolve the active global budget policy for a provider and configuration."""
    normalized = provider_name.strip().lower()

    if normalized in ("ollama", "mock"):
        return ProviderBudgetPolicy(
            provider=normalized,
            model=model_name,
            scope_key=f"{normalized}:local",
            applies=False,
            enforced=False,
            verification_status="not_applicable",
            daily_reset_mode=DailyResetMode.ROLLING_24H,
            accounting_mode=TokenAccountingMode.TOTAL,
            tpd_applicable=False,
        )

    if normalized == "groq":
        has_any_limit = any(
            v is not None
            for v in (
                settings.groq_budget_rpm,
                settings.groq_budget_rpd,
                settings.groq_budget_tpm,
                settings.groq_budget_tpd,
            )
        )
        enforced = bool(settings.llm_global_budget_enabled and has_any_limit)
        # Official Groq docs (console.groq.com/docs/rate-limits) do not verify a fixed
        # 00:00 UTC calendar reset across RPD/TPD; use conservative rolling 24-hour enforcement.
        return ProviderBudgetPolicy(
            provider="groq",
            model=model_name,
            scope_key=settings.groq_budget_scope_key.strip() or "groq:default_org",
            applies=True,
            enforced=enforced,
            verification_status="verified" if has_any_limit else "unverified",
            daily_reset_mode=DailyResetMode.ROLLING_24H,
            accounting_mode=TokenAccountingMode.TOTAL,
            rpm_limit=settings.groq_budget_rpm,
            rpd_limit=settings.groq_budget_rpd,
            tpm_limit=settings.groq_budget_tpm,
            tpd_limit=settings.groq_budget_tpd,
            account_rpm=settings.groq_budget_account_rpm,
            account_rpd=settings.groq_budget_account_rpd,
            account_tpm=settings.groq_budget_account_tpm,
            account_tpd=settings.groq_budget_account_tpd,
            tpd_applicable=True,
        )

    if normalized == "gemini":
        all_required_present = all(
            v is not None
            for v in (
                settings.gemini_budget_rpm,
                settings.gemini_budget_rpd,
                settings.gemini_budget_tpm,
            )
        )
        enforced = bool(settings.llm_global_budget_enabled and all_required_present)
        # Per Google AI Studio docs (ai.google.dev/gemini-api/docs/rate-limits) & dashboard,
        # Gemini flash-lite enforces RPM, TPM, and Pacific-midnight RPD; TPD is non-applicable
        # unless explicitly configured for another model/tier.
        tpd_applicable = (
            (not all_required_present)
            or (settings.gemini_budget_tpd is not None)
            or (settings.gemini_budget_account_tpd is not None)
        )
        return ProviderBudgetPolicy(
            provider="gemini",
            model=model_name,
            scope_key=settings.gemini_budget_scope_key.strip() or "gemini:default_project",
            applies=True,
            enforced=enforced,
            verification_status="verified" if all_required_present else "unverified",
            daily_reset_mode=DailyResetMode.PACIFIC_MIDNIGHT,
            accounting_mode=TokenAccountingMode(settings.gemini_budget_accounting_mode),
            rpm_limit=settings.gemini_budget_rpm,
            rpd_limit=settings.gemini_budget_rpd,
            tpm_limit=settings.gemini_budget_tpm,
            tpd_limit=settings.gemini_budget_tpd,
            account_rpm=settings.gemini_budget_account_rpm,
            account_rpd=settings.gemini_budget_account_rpd,
            account_tpm=settings.gemini_budget_account_tpm,
            account_tpd=settings.gemini_budget_account_tpd,
            tpd_applicable=tpd_applicable,
        )

    return ProviderBudgetPolicy(
        provider=normalized,
        model=model_name,
        scope_key=f"{normalized}:default",
        applies=False,
        enforced=False,
        verification_status="unverified",
        daily_reset_mode=DailyResetMode.UTC_MIDNIGHT,
        accounting_mode=TokenAccountingMode.TOTAL,
    )
