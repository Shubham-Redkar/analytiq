"""Persistent, concurrency-safe global provider budget service (M8.3.4)."""

import logging
import math
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.llm.budgets.contracts import (
    DailyResetMode,
    ProviderBudgetDimension,
    ProviderBudgetError,
    ProviderBudgetExhaustedError,
    ProviderBudgetPolicy,
    ProviderBudgetReservation,
    ProviderBudgetUnavailableError,
    ProviderRequestTooLargeError,
    TokenAccountingMode,
)
from app.llm.budgets.estimation import estimate_request_tokens
from app.llm.budgets.policy import build_provider_budget_policy, compute_window_boundaries
from app.llm.contracts import LLMRequest, LLMResponse
from app.models.analysis_quota import AnalysisQuotaReservation, QuotaReservationStatus
from app.models.provider_budget import (
    ProviderAttemptStatus,
    ProviderBudgetScope,
    ProviderUsageAttempt,
)
from app.schemas.provider_budget import ProviderBudgetDiagnosticsSnapshot
from app.services.quota_service import QuotaReservationExpiredError

logger = logging.getLogger(__name__)


def _normalize_dt(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _compute_sliding_recovery(
    active_entries: list[tuple[datetime, int]],
    *,
    current_used: int,
    requested: int,
    limit: int,
    window: timedelta = timedelta(seconds=60),
) -> datetime | None:
    """Compute the earliest time sliding-window usage drops enough to fit ``requested``."""
    if requested > limit:
        return None
    excess = (current_used + requested) - limit
    if excess <= 0:
        return None
    freed = 0
    for ts, units in sorted(active_entries, key=lambda pair: pair[0]):
        freed += units
        if freed >= excess:
            return _normalize_dt(ts) + window
    return None


class ProviderBudgetService:
    """PostgreSQL-backed global provider request and token budget coordinator."""

    def __init__(self, cleanup_interval_seconds: float = 1800.0) -> None:
        self._cleanup_interval_seconds = cleanup_interval_seconds
        self._last_cleanup_monotonic: float = 0.0

    @staticmethod
    async def _get_db_now(db: AsyncSession) -> datetime:
        """Read authoritative real-time UTC timestamp from PostgreSQL (post-lock)."""
        val = (await db.execute(select(func.clock_timestamp()))).scalar_one()
        return _normalize_dt(val)

    @staticmethod
    async def _ensure_and_lock_scope(
        db: AsyncSession,
        *,
        scope_key: str,
        provider: str,
    ) -> uuid.UUID:
        """Ensure the budget scope row exists and acquire a transaction-scoped FOR UPDATE lock."""
        ins_stmt = (
            pg_insert(ProviderBudgetScope)
            .values(
                id=uuid.uuid4(),
                scope_key=scope_key,
                provider=provider,
            )
            .on_conflict_do_nothing(index_elements=["scope_key"])
        )
        await db.execute(ins_stmt)
        lock_stmt = (
            select(ProviderBudgetScope.id)
            .where(ProviderBudgetScope.scope_key == scope_key)
            .with_for_update()
        )
        scope_id = (await db.execute(lock_stmt)).scalar_one()
        return scope_id

    @staticmethod
    async def _expire_stale_reservations_for_scope(
        db: AsyncSession,
        *,
        scope_id: uuid.UUID,
        db_now: datetime,
    ) -> int:
        """Transition expired undispatched reservations for ``scope_id`` to EXPIRED."""
        stmt = (
            update(ProviderUsageAttempt)
            .where(
                ProviderUsageAttempt.budget_scope_id == scope_id,
                ProviderUsageAttempt.status == ProviderAttemptStatus.RESERVED.value,
                ProviderUsageAttempt.reservation_expires_at <= db_now,
            )
            .values(
                status=ProviderAttemptStatus.EXPIRED.value,
                release_reason="reservation_expired",
                accounted_request_units=0,
                accounted_token_units=0,
                updated_at=db_now,
            )
        )
        res = await db.execute(stmt)
        return int(getattr(res, "rowcount", 0) or 0)

    @staticmethod
    async def _load_window_totals_locked(
        db: AsyncSession,
        *,
        scope_id: uuid.UUID,
        db_now: datetime,
        policy: ProviderBudgetPolicy,
    ) -> dict[str, Any]:
        """Compute active minute and daily request/token usage under scope lock."""
        minute_start, next_minute_reset, daily_start, next_daily_reset = compute_window_boundaries(
            db_now, policy.daily_reset_mode
        )
        earliest_window = min(minute_start, daily_start)

        rows_stmt = select(
            ProviderUsageAttempt.status,
            ProviderUsageAttempt.dispatched_at,
            ProviderUsageAttempt.reserved_at,
            ProviderUsageAttempt.reserved_request_units,
            ProviderUsageAttempt.reserved_token_units,
            ProviderUsageAttempt.accounted_request_units,
            ProviderUsageAttempt.accounted_token_units,
            ProviderUsageAttempt.usage_available,
            ProviderUsageAttempt.estimation_overrun,
        ).where(
            ProviderUsageAttempt.budget_scope_id == scope_id,
            or_(
                and_(
                    ProviderUsageAttempt.status == ProviderAttemptStatus.RESERVED.value,
                    ProviderUsageAttempt.reservation_expires_at > db_now,
                ),
                and_(
                    ProviderUsageAttempt.status.in_(
                        [
                            ProviderAttemptStatus.DISPATCHED.value,
                            ProviderAttemptStatus.RECONCILED.value,
                        ]
                    ),
                    ProviderUsageAttempt.dispatched_at > earliest_window,
                ),
            ),
        )
        rows = (await db.execute(rows_stmt)).all()

        min_acc_req = 0
        min_res_req = 0
        min_acc_tok = 0
        min_res_tok = 0
        day_acc_req = 0
        day_res_req = 0
        day_acc_tok = 0
        day_res_tok = 0
        unknown_usage = 0
        overruns = 0
        minute_req_entries: list[tuple[datetime, int]] = []
        minute_tok_entries: list[tuple[datetime, int]] = []
        daily_req_entries: list[tuple[datetime, int]] = []
        daily_tok_entries: list[tuple[datetime, int]] = []

        for (
            status,
            dispatched_at,
            reserved_at,
            res_req,
            res_tok,
            acc_req,
            acc_tok,
            usage_avail,
            est_overrun,
        ) in rows:
            if status == ProviderAttemptStatus.RESERVED.value:
                min_res_req += res_req
                min_res_tok += res_tok
                day_res_req += res_req
                day_res_tok += res_tok
                res_ts = _normalize_dt(reserved_at)
                minute_req_entries.append((res_ts, res_req))
                minute_tok_entries.append((res_ts, res_tok))
                daily_req_entries.append((res_ts, res_req))
                daily_tok_entries.append((res_ts, res_tok))
                continue

            if dispatched_at is None:
                continue
            disp_ts = _normalize_dt(dispatched_at)
            if disp_ts > minute_start:
                min_acc_req += acc_req
                min_acc_tok += acc_tok
                minute_req_entries.append((disp_ts, acc_req))
                minute_tok_entries.append((disp_ts, acc_tok))
            if disp_ts > daily_start:
                day_acc_req += acc_req
                day_acc_tok += acc_tok
                daily_req_entries.append((disp_ts, acc_req))
                daily_tok_entries.append((disp_ts, acc_tok))
                if usage_avail is False:
                    unknown_usage += 1
                if est_overrun:
                    overruns += 1

        return {
            "minute_start": minute_start,
            "next_minute_reset": next_minute_reset,
            "daily_start": daily_start,
            "next_daily_reset": next_daily_reset,
            "minute_accounted_requests": min_acc_req,
            "minute_reserved_requests": min_res_req,
            "minute_accounted_tokens": min_acc_tok,
            "minute_reserved_tokens": min_res_tok,
            "daily_accounted_requests": day_acc_req,
            "daily_reserved_requests": day_res_req,
            "daily_accounted_tokens": day_acc_tok,
            "daily_reserved_tokens": day_res_tok,
            "unknown_usage_attempts": unknown_usage,
            "estimation_overruns": overruns,
            "minute_req_entries": minute_req_entries,
            "minute_tok_entries": minute_tok_entries,
            "daily_req_entries": daily_req_entries,
            "daily_tok_entries": daily_tok_entries,
        }

    async def reserve_attempt(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        provider_name: str,
        model_name: str,
        request: LLMRequest,
        workflow_request_id: str,
        operation_id: str,
        attempt_id: str,
        attempt_number: int,
        stage: str,
        settings: Settings | None = None,
    ) -> ProviderBudgetReservation | None:
        """Atomically evaluate all dimensions and reserve provider budget before dispatch.

        Returns ``None`` when budget enforcement does not apply (e.g. Ollama/mock or disabled).
        """
        cfg = settings or get_settings()
        policy = build_provider_budget_policy(
            provider_name=provider_name,
            model_name=model_name,
            settings=cfg,
        )
        if not policy.applies or not cfg.llm_global_budget_enabled:
            return None

        estimate = estimate_request_tokens(
            request,
            provider_name=policy.provider,
            accounting_mode=policy.accounting_mode,
            safety_margin_ratio=cfg.llm_budget_safety_margin_ratio,
            default_max_output_tokens=cfg.llm_max_output_tokens,
        )

        # Oversized single-request check before acquiring DB lock
        if policy.enforced:
            if policy.tpm_limit is not None and estimate.reserved_token_units > policy.tpm_limit:
                raise ProviderRequestTooLargeError(
                    provider=policy.provider,
                    scope_key=policy.scope_key,
                    reserved_tokens=estimate.reserved_token_units,
                    limit_tokens=policy.tpm_limit,
                    dimension=ProviderBudgetDimension.TPM.value,
                )
            if policy.tpd_limit is not None and estimate.reserved_token_units > policy.tpd_limit:
                raise ProviderRequestTooLargeError(
                    provider=policy.provider,
                    scope_key=policy.scope_key,
                    reserved_tokens=estimate.reserved_token_units,
                    limit_tokens=policy.tpd_limit,
                    dimension=ProviderBudgetDimension.TPD.value,
                )

        try:
            async with session_factory() as tx_db:
                async with tx_db.begin():
                    scope_id = await self._ensure_and_lock_scope(
                        tx_db,
                        scope_key=policy.scope_key,
                        provider=policy.provider,
                    )
                    db_now = await self._get_db_now(tx_db)
                    await self._expire_stale_reservations_for_scope(
                        tx_db, scope_id=scope_id, db_now=db_now
                    )

                    # Idempotent check on unique attempt_id
                    existing_stmt = select(ProviderUsageAttempt).where(
                        ProviderUsageAttempt.budget_scope_id == scope_id,
                        ProviderUsageAttempt.attempt_id == attempt_id,
                    )
                    existing = (await tx_db.execute(existing_stmt)).scalar_one_or_none()
                    if existing is not None:
                        if existing.status == ProviderAttemptStatus.RESERVED.value:
                            return ProviderBudgetReservation(
                                attempt_record_id=existing.id,
                                budget_scope_id=scope_id,
                                scope_key=policy.scope_key,
                                provider=policy.provider,
                                model=model_name,
                                attempt_id=attempt_id,
                                reserved_request_units=existing.reserved_request_units,
                                reserved_token_units=existing.reserved_token_units,
                                dispatched=False,
                            )
                        raise ProviderBudgetUnavailableError(
                            provider=policy.provider,
                            scope_key=policy.scope_key,
                        )

                    if policy.enforced:
                        totals = await self._load_window_totals_locked(
                            tx_db,
                            scope_id=scope_id,
                            db_now=db_now,
                            policy=policy,
                        )
                        limiting: list[str] = []
                        recovery_candidates: list[datetime] = []

                        min_req_total = (
                            totals["minute_accounted_requests"] + totals["minute_reserved_requests"]
                        )
                        if policy.rpm_limit is not None and min_req_total + 1 > policy.rpm_limit:
                            limiting.append(ProviderBudgetDimension.RPM.value)
                            rec = _compute_sliding_recovery(
                                totals["minute_req_entries"],
                                current_used=min_req_total,
                                requested=1,
                                limit=policy.rpm_limit,
                                window=timedelta(seconds=60),
                            )
                            if rec is not None:
                                recovery_candidates.append(rec)

                        day_req_total = (
                            totals["daily_accounted_requests"] + totals["daily_reserved_requests"]
                        )
                        if policy.rpd_limit is not None and day_req_total + 1 > policy.rpd_limit:
                            limiting.append(ProviderBudgetDimension.RPD.value)
                            if policy.daily_reset_mode == DailyResetMode.ROLLING_24H:
                                rec_rpd = _compute_sliding_recovery(
                                    totals["daily_req_entries"],
                                    current_used=day_req_total,
                                    requested=1,
                                    limit=policy.rpd_limit,
                                    window=timedelta(hours=24),
                                )
                                recovery_candidates.append(rec_rpd or totals["next_daily_reset"])
                            else:
                                recovery_candidates.append(totals["next_daily_reset"])

                        min_tok_total = (
                            totals["minute_accounted_tokens"] + totals["minute_reserved_tokens"]
                        )
                        if (
                            policy.tpm_limit is not None
                            and min_tok_total + estimate.reserved_token_units > policy.tpm_limit
                        ):
                            limiting.append(ProviderBudgetDimension.TPM.value)
                            rec = _compute_sliding_recovery(
                                totals["minute_tok_entries"],
                                current_used=min_tok_total,
                                requested=estimate.reserved_token_units,
                                limit=policy.tpm_limit,
                                window=timedelta(seconds=60),
                            )
                            if rec is not None:
                                recovery_candidates.append(rec)

                        day_tok_total = (
                            totals["daily_accounted_tokens"] + totals["daily_reserved_tokens"]
                        )
                        if (
                            policy.tpd_limit is not None
                            and day_tok_total + estimate.reserved_token_units > policy.tpd_limit
                        ):
                            limiting.append(ProviderBudgetDimension.TPD.value)
                            if policy.daily_reset_mode == DailyResetMode.ROLLING_24H:
                                rec_tpd = _compute_sliding_recovery(
                                    totals["daily_tok_entries"],
                                    current_used=day_tok_total,
                                    requested=estimate.reserved_token_units,
                                    limit=policy.tpd_limit,
                                    window=timedelta(hours=24),
                                )
                                recovery_candidates.append(rec_tpd or totals["next_daily_reset"])
                            else:
                                recovery_candidates.append(totals["next_daily_reset"])

                        if limiting:
                            retry_at = max(recovery_candidates) if recovery_candidates else None
                            retry_after: int | None = None
                            if retry_at is not None:
                                retry_after = max(1, math.ceil((retry_at - db_now).total_seconds()))
                            raise ProviderBudgetExhaustedError(
                                provider=policy.provider,
                                scope_key=policy.scope_key,
                                limiting_dimensions=limiting,
                                retry_at=retry_at,
                                retry_after_seconds=retry_after,
                            )

                    expires_at = db_now + timedelta(seconds=cfg.llm_budget_reservation_ttl_seconds)
                    rec_row = ProviderUsageAttempt(
                        budget_scope_id=scope_id,
                        provider=policy.provider,
                        model=model_name,
                        workflow_request_id=workflow_request_id[:64],
                        operation_id=operation_id[:96],
                        attempt_id=attempt_id[:96],
                        attempt_number=attempt_number,
                        stage=stage[:32],
                        status=ProviderAttemptStatus.RESERVED.value,
                        reserved_at=db_now,
                        reservation_expires_at=expires_at,
                        reserved_request_units=1,
                        reserved_input_tokens=estimate.estimated_input_tokens,
                        reserved_output_tokens=estimate.reserved_output_tokens,
                        reserved_token_units=estimate.reserved_token_units,
                        accounted_request_units=0,
                        accounted_token_units=0,
                    )
                    tx_db.add(rec_row)
                    await tx_db.flush()
                    record_id = rec_row.id

                return ProviderBudgetReservation(
                    attempt_record_id=record_id,
                    budget_scope_id=scope_id,
                    scope_key=policy.scope_key,
                    provider=policy.provider,
                    model=model_name,
                    attempt_id=attempt_id,
                    reserved_request_units=1,
                    reserved_token_units=estimate.reserved_token_units,
                    dispatched=False,
                )
        except ProviderBudgetError:
            raise
        except IntegrityError as exc:
            logger.warning("Global provider budget reservation conflict: %s", exc)
            raise ProviderBudgetUnavailableError(
                provider=policy.provider,
                scope_key=policy.scope_key,
            ) from exc
        except SQLAlchemyError as exc:
            logger.error("Global provider budget DB error (fail-closed): %s", exc)
            raise ProviderBudgetUnavailableError(
                provider=policy.provider,
                scope_key=policy.scope_key,
            ) from exc
        finally:
            await self._maybe_purge_expired_records(session_factory, settings=cfg)

    async def authorize_dispatch_and_charge_user(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        provider_reservation: ProviderBudgetReservation | None,
        user_id: uuid.UUID | None = None,
        user_quota_reservation_id: uuid.UUID | None = None,
    ) -> None:
        """Atomically commit provider dispatch authorization and first-dispatch user charge.

        Lock order is strictly fixed: user quota row first, then provider budget attempt row,
        preventing lock-order deadlocks across concurrent requests.
        """
        if provider_reservation is None and user_quota_reservation_id is None:
            return

        try:
            async with session_factory() as tx_db:
                async with tx_db.begin():
                    db_now = await self._get_db_now(tx_db)

                    if user_quota_reservation_id is not None and user_id is not None:
                        u_stmt = (
                            select(AnalysisQuotaReservation)
                            .where(
                                AnalysisQuotaReservation.id == user_quota_reservation_id,
                                AnalysisQuotaReservation.user_id == user_id,
                            )
                            .with_for_update()
                        )
                        u_res = (await tx_db.execute(u_stmt)).scalar_one_or_none()
                        if u_res is None:
                            raise QuotaReservationExpiredError(
                                "Analytical quota reservation not found."
                            )
                        if u_res.status == QuotaReservationStatus.RESERVED.value:
                            u_exp = _normalize_dt(u_res.reservation_expires_at)
                            if u_exp <= db_now:
                                u_res.status = QuotaReservationStatus.EXPIRED.value
                                u_res.release_reason = "reservation_expired"
                                u_res.completed_at = db_now
                                u_res.updated_at = db_now
                                raise QuotaReservationExpiredError()
                            u_res.status = QuotaReservationStatus.CHARGED.value
                            u_res.charged_at = db_now
                            u_res.updated_at = db_now
                        elif u_res.status != QuotaReservationStatus.CHARGED.value:
                            raise QuotaReservationExpiredError(
                                f"Analytical quota reservation is in '{u_res.status}' state."
                            )

                    if provider_reservation is not None:
                        p_stmt = (
                            select(ProviderUsageAttempt)
                            .where(
                                ProviderUsageAttempt.id == provider_reservation.attempt_record_id,
                                ProviderUsageAttempt.budget_scope_id
                                == provider_reservation.budget_scope_id,
                            )
                            .with_for_update()
                        )
                        p_row = (await tx_db.execute(p_stmt)).scalar_one_or_none()
                        if p_row is None:
                            raise ProviderBudgetUnavailableError(
                                provider=provider_reservation.provider,
                                scope_key=provider_reservation.scope_key,
                            )
                        if p_row.status != ProviderAttemptStatus.RESERVED.value:
                            raise ProviderBudgetUnavailableError(
                                provider=provider_reservation.provider,
                                scope_key=provider_reservation.scope_key,
                            )
                        p_exp = _normalize_dt(p_row.reservation_expires_at)
                        if p_exp <= db_now:
                            p_row.status = ProviderAttemptStatus.EXPIRED.value
                            p_row.release_reason = "reservation_expired"
                            p_row.accounted_request_units = 0
                            p_row.accounted_token_units = 0
                            p_row.updated_at = db_now
                            raise ProviderBudgetUnavailableError(
                                provider=provider_reservation.provider,
                                scope_key=provider_reservation.scope_key,
                            )

                        p_row.status = ProviderAttemptStatus.DISPATCHED.value
                        p_row.dispatched_at = db_now
                        p_row.accounted_request_units = p_row.reserved_request_units
                        p_row.accounted_token_units = p_row.reserved_token_units
                        p_row.updated_at = db_now
                        provider_reservation.dispatched = True
        except (ProviderBudgetError, QuotaReservationExpiredError):
            raise
        except SQLAlchemyError as exc:
            logger.error("Coordinated dispatch authorization failed (fail-closed): %s", exc)
            if provider_reservation is not None:
                raise ProviderBudgetUnavailableError(
                    provider=provider_reservation.provider,
                    scope_key=provider_reservation.scope_key,
                ) from exc
            raise

    async def release_reservation_if_unspent(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        reservation: ProviderBudgetReservation | None,
        reason: str,
    ) -> bool:
        """Release an undispatched RESERVED attempt; never touches DISPATCHED/RECONCILED."""
        if reservation is None or reservation.dispatched:
            return False
        try:
            async with session_factory() as tx_db:
                async with tx_db.begin():
                    db_now = await self._get_db_now(tx_db)
                    stmt = (
                        update(ProviderUsageAttempt)
                        .where(
                            ProviderUsageAttempt.id == reservation.attempt_record_id,
                            ProviderUsageAttempt.status == ProviderAttemptStatus.RESERVED.value,
                        )
                        .values(
                            status=ProviderAttemptStatus.RELEASED.value,
                            released_at=db_now,
                            release_reason=reason[:64],
                            accounted_request_units=0,
                            accounted_token_units=0,
                            updated_at=db_now,
                        )
                    )
                    res = await tx_db.execute(stmt)
                    return int(getattr(res, "rowcount", 0) or 0) > 0
        except SQLAlchemyError as exc:
            logger.warning("Failed to release unspent provider budget reservation: %s", exc)
            return False

    async def reconcile_attempt(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        reservation: ProviderBudgetReservation | None,
        outcome: str,
        response: LLMResponse | None = None,
        error_category: str | None = None,
        settings: Settings | None = None,
    ) -> None:
        """Idempotently reconcile actual token usage or conservative fallback after dispatch."""
        if reservation is None or not reservation.dispatched:
            return

        cfg = settings or get_settings()
        policy = build_provider_budget_policy(
            provider_name=reservation.provider,
            model_name=reservation.model,
            settings=cfg,
        )

        in_tok = response.input_tokens if response is not None else None
        out_tok = response.output_tokens if response is not None else None
        meta = response.metadata if response is not None else {}
        reas_raw = meta.get("reasoning_tokens")
        if not isinstance(reas_raw, int):
            reas_raw = meta.get("thinking_tokens")
        reas_tok = reas_raw if isinstance(reas_raw, int) else None
        tot_raw = meta.get("total_tokens")

        # Prevent double-counting reasoning tokens:
        # Provider total_tokens / total_token_count is authoritative when present.
        if isinstance(tot_raw, int):
            tot_tok: int | None = tot_raw
        elif isinstance(in_tok, int) and isinstance(out_tok, int):
            if reservation.provider == "gemini" and isinstance(reas_tok, int):
                tot_tok = in_tok + out_tok + reas_tok
            else:
                tot_tok = in_tok + out_tok
        else:
            tot_tok = None

        usage_available = in_tok is not None or out_tok is not None or tot_tok is not None

        try:
            async with session_factory() as tx_db:
                async with tx_db.begin():
                    stmt = (
                        select(ProviderUsageAttempt)
                        .where(ProviderUsageAttempt.id == reservation.attempt_record_id)
                        .with_for_update()
                    )
                    row = (await tx_db.execute(stmt)).scalar_one_or_none()
                    if row is None:
                        return
                    if row.status != ProviderAttemptStatus.DISPATCHED.value:
                        return

                    db_now = await self._get_db_now(tx_db)
                    if policy.accounting_mode == TokenAccountingMode.INPUT_ONLY:
                        if isinstance(in_tok, int):
                            accounted_tokens = max(0, in_tok)
                        else:
                            accounted_tokens = row.reserved_input_tokens
                    elif isinstance(tot_tok, int):
                        accounted_tokens = max(0, tot_tok)
                    elif isinstance(in_tok, int) and isinstance(out_tok, int):
                        accounted_tokens = max(0, in_tok + out_tok)
                    else:
                        # Unknown usage retains conservative reservation without inventing zero
                        accounted_tokens = row.reserved_token_units

                    overrun = accounted_tokens > row.reserved_token_units
                    if overrun:
                        logger.warning(
                            "Provider token estimation overrun scope=%s reserved=%d accounted=%d",
                            policy.scope_key,
                            row.reserved_token_units,
                            accounted_tokens,
                        )

                    row.status = ProviderAttemptStatus.RECONCILED.value
                    row.reconciled_at = db_now
                    row.outcome = outcome[:32]
                    row.error_category = error_category[:64] if error_category else None
                    row.actual_input_tokens = in_tok
                    row.actual_completion_tokens = out_tok
                    row.actual_reasoning_tokens = reas_tok
                    row.actual_total_tokens = tot_tok
                    row.usage_available = usage_available
                    row.accounted_request_units = row.reserved_request_units
                    row.accounted_token_units = accounted_tokens
                    row.estimation_overrun = overrun
                    row.updated_at = db_now
                    reservation.reconciled = True
        except SQLAlchemyError as exc:
            logger.warning(
                "Failed to reconcile provider budget attempt %s "
                "(conservative reservation kept): %s",
                reservation.attempt_id,
                exc,
            )

    async def purge_expired_records(
        self,
        db: AsyncSession,
        *,
        settings: Settings | None = None,
        batch_size: int = 200,
    ) -> int:
        """Bounded retention cleanup removing terminal records past retention & active windows."""
        cfg = settings or get_settings()
        db_now = await self._get_db_now(db)
        retention_cutoff = db_now - timedelta(seconds=cfg.llm_budget_retention_seconds)
        daily_cutoff = db_now - timedelta(hours=24)

        subq = (
            select(ProviderUsageAttempt.id)
            .where(
                ProviderUsageAttempt.created_at < retention_cutoff,
                or_(
                    ProviderUsageAttempt.status.in_(
                        [
                            ProviderAttemptStatus.RELEASED.value,
                            ProviderAttemptStatus.EXPIRED.value,
                        ]
                    ),
                    and_(
                        ProviderUsageAttempt.status.in_(
                            [
                                ProviderAttemptStatus.DISPATCHED.value,
                                ProviderAttemptStatus.RECONCILED.value,
                            ]
                        ),
                        ProviderUsageAttempt.dispatched_at < daily_cutoff,
                    ),
                ),
            )
            .limit(batch_size)
        )
        stmt = delete(ProviderUsageAttempt).where(ProviderUsageAttempt.id.in_(subq))
        res = await db.execute(stmt)
        return int(getattr(res, "rowcount", 0) or 0)

    async def _maybe_purge_expired_records(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        settings: Settings,
    ) -> int:
        now_mono = time.monotonic()
        if (now_mono - self._last_cleanup_monotonic) < self._cleanup_interval_seconds:
            return 0
        self._last_cleanup_monotonic = now_mono
        try:
            async with session_factory() as clean_db:
                async with clean_db.begin():
                    return await self.purge_expired_records(
                        clean_db, settings=settings, batch_size=200
                    )
        except SQLAlchemyError:
            logger.debug("Provider budget retention cleanup skipped due to DB error", exc_info=True)
            return 0

    async def get_diagnostics(
        self,
        db: AsyncSession,
        *,
        provider_name: str,
        model_name: str,
        settings: Settings | None = None,
    ) -> ProviderBudgetDiagnosticsSnapshot:
        """Inspect live operational budget status for ``provider_name`` without LLM calls."""
        cfg = settings or get_settings()
        policy = build_provider_budget_policy(
            provider_name=provider_name,
            model_name=model_name,
            settings=cfg,
        )
        db_now = await self._get_db_now(db)
        if not policy.applies:
            return ProviderBudgetDiagnosticsSnapshot(
                provider=policy.provider,
                model=model_name,
                scope_key=policy.scope_key,
                verification_status=policy.verification_status,
                enforced=False,
                daily_reset_mode=policy.daily_reset_mode.value,
                accounting_mode=policy.accounting_mode.value,
                tpd_applicable=policy.tpd_applicable,
                available=True,
                server_time=db_now,
            )

        scope_stmt = select(ProviderBudgetScope.id).where(
            ProviderBudgetScope.scope_key == policy.scope_key
        )
        scope_id = (await db.execute(scope_stmt)).scalar_one_or_none()
        if scope_id is None:
            return ProviderBudgetDiagnosticsSnapshot(
                provider=policy.provider,
                model=model_name,
                scope_key=policy.scope_key,
                verification_status=policy.verification_status,
                enforced=policy.enforced,
                daily_reset_mode=policy.daily_reset_mode.value,
                accounting_mode=policy.accounting_mode.value,
                rpm_limit=policy.rpm_limit,
                rpd_limit=policy.rpd_limit,
                tpm_limit=policy.tpm_limit,
                tpd_limit=policy.tpd_limit,
                tpd_applicable=policy.tpd_applicable,
                available=True,
                server_time=db_now,
            )

        totals = await self._load_window_totals_locked(
            db, scope_id=scope_id, db_now=db_now, policy=policy
        )
        limiting: list[str] = []
        recovery: list[datetime] = []
        min_req = totals["minute_accounted_requests"] + totals["minute_reserved_requests"]
        day_req = totals["daily_accounted_requests"] + totals["daily_reserved_requests"]
        min_tok = totals["minute_accounted_tokens"] + totals["minute_reserved_tokens"]
        day_tok = totals["daily_accounted_tokens"] + totals["daily_reserved_tokens"]

        if policy.enforced:
            if policy.rpm_limit is not None and min_req >= policy.rpm_limit:
                limiting.append("rpm")
                rec = _compute_sliding_recovery(
                    totals["minute_req_entries"],
                    current_used=min_req,
                    requested=1,
                    limit=policy.rpm_limit,
                    window=timedelta(seconds=60),
                )
                if rec:
                    recovery.append(rec)
            if policy.rpd_limit is not None and day_req >= policy.rpd_limit:
                limiting.append("rpd")
                if policy.daily_reset_mode == DailyResetMode.ROLLING_24H:
                    rec_rpd = _compute_sliding_recovery(
                        totals["daily_req_entries"],
                        current_used=day_req,
                        requested=1,
                        limit=policy.rpd_limit,
                        window=timedelta(hours=24),
                    )
                    recovery.append(rec_rpd or totals["next_daily_reset"])
                else:
                    recovery.append(totals["next_daily_reset"])
            if policy.tpm_limit is not None and min_tok >= policy.tpm_limit:
                limiting.append("tpm")
                rec = _compute_sliding_recovery(
                    totals["minute_tok_entries"],
                    current_used=min_tok,
                    requested=1,
                    limit=policy.tpm_limit,
                    window=timedelta(seconds=60),
                )
                if rec:
                    recovery.append(rec)
            if policy.tpd_limit is not None and day_tok >= policy.tpd_limit:
                limiting.append("tpd")
                if policy.daily_reset_mode == DailyResetMode.ROLLING_24H:
                    rec_tpd = _compute_sliding_recovery(
                        totals["daily_tok_entries"],
                        current_used=day_tok,
                        requested=1,
                        limit=policy.tpd_limit,
                        window=timedelta(hours=24),
                    )
                    recovery.append(rec_tpd or totals["next_daily_reset"])
                else:
                    recovery.append(totals["next_daily_reset"])

        return ProviderBudgetDiagnosticsSnapshot(
            provider=policy.provider,
            model=model_name,
            scope_key=policy.scope_key,
            verification_status=policy.verification_status,
            enforced=policy.enforced,
            daily_reset_mode=policy.daily_reset_mode.value,
            accounting_mode=policy.accounting_mode.value,
            rpm_limit=policy.rpm_limit,
            rpd_limit=policy.rpd_limit,
            tpm_limit=policy.tpm_limit,
            tpd_limit=policy.tpd_limit,
            tpd_applicable=policy.tpd_applicable,
            minute_accounted_requests=totals["minute_accounted_requests"],
            minute_reserved_requests=totals["minute_reserved_requests"],
            minute_accounted_tokens=totals["minute_accounted_tokens"],
            minute_reserved_tokens=totals["minute_reserved_tokens"],
            daily_accounted_requests=totals["daily_accounted_requests"],
            daily_reserved_requests=totals["daily_reserved_requests"],
            daily_accounted_tokens=totals["daily_accounted_tokens"],
            daily_reserved_tokens=totals["daily_reserved_tokens"],
            unknown_usage_attempts=totals["unknown_usage_attempts"],
            estimation_overruns=totals["estimation_overruns"],
            available=len(limiting) == 0,
            limiting_dimensions=limiting,
            estimated_recovery_at=max(recovery) if recovery else None,
            server_time=db_now,
        )


provider_budget_service = ProviderBudgetService()
