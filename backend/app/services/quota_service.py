"""Persistent, concurrency-safe per-user analytical query quota service (M8.3.3)."""

import hashlib
import json
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import Settings, get_settings
from app.db.session import get_session_factory
from app.models.analysis_quota import AnalysisQuotaReservation, QuotaReservationStatus
from app.models.user import User
from app.schemas.quota import QuotaStatusResponse
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

_SAFE_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class QuotaServiceError(Exception):
    """Base exception for analytical quota enforcement."""

    def __init__(self, message: str, *, code: str = "ANALYSIS_QUOTA_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class AnalysisQuotaExceededError(QuotaServiceError):
    """Raised when the user has exhausted their rolling analytical query quota."""

    def __init__(self, quota: QuotaStatusResponse) -> None:
        hours = quota.window_seconds // 3600
        window_label = f"{hours}-hour" if quota.window_seconds % 3600 == 0 else "rolling"
        msg = (
            f"You have used all {quota.limit} analysis queries in your "
            f"rolling {window_label} window."
        )
        super().__init__(msg, code="ANALYSIS_QUOTA_EXCEEDED")
        self.quota = quota
        self.retry_after_seconds: int | None = None
        if quota.next_available_at is not None:
            delta = (quota.next_available_at - quota.server_time).total_seconds()
            self.retry_after_seconds = max(1, math.ceil(delta))


class QuotaIdempotencyConflictError(QuotaServiceError):
    """Raised when an idempotency key is reused with a different request fingerprint."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="ANALYSIS_IDEMPOTENCY_CONFLICT")


class QuotaDuplicateInProgressError(QuotaServiceError):
    """Raised when a duplicate submission arrives while the original request is still active."""

    def __init__(
        self,
        message: str = "An analytical request with this idempotency key is already in progress.",
        *,
        request_id: str | None = None,
        session_id: uuid.UUID | None = None,
    ) -> None:
        super().__init__(message, code="ANALYSIS_REQUEST_IN_PROGRESS")
        self.request_id = request_id
        self.session_id = session_id


class QuotaDuplicateProcessedError(QuotaServiceError):
    """Raised when a duplicate submission arrives for an already-terminal request."""

    def __init__(
        self,
        message: str = (
            "This request identity has already been processed. "
            "Submit a new analytical attempt to run again."
        ),
        *,
        request_id: str | None = None,
        session_id: uuid.UUID | None = None,
    ) -> None:
        super().__init__(message, code="ANALYSIS_DUPLICATE_REQUEST")
        self.request_id = request_id
        self.session_id = session_id


class QuotaReservationExpiredError(QuotaServiceError):
    """Raised when an undispatched quota reservation expires before provider dispatch."""

    def __init__(
        self,
        message: str = "Analytical quota reservation expired before AI provider dispatch.",
    ) -> None:
        super().__init__(message, code="ANALYSIS_QUOTA_RESERVATION_EXPIRED")


class QuotaStorageUnavailableError(QuotaServiceError):
    """Raised when quota persistence fails (fail-closed policy)."""

    def __init__(
        self,
        message: str = "Analytical quota service is temporarily unavailable. Please try again.",
    ) -> None:
        super().__init__(message, code="ANALYSIS_QUOTA_UNAVAILABLE")


@dataclass(slots=True)
class QuotaAdmissionDecision:
    """Result of atomic quota admission / idempotency lookup."""

    action: str  # "reserved" | "replay_session" | "bypassed"
    reservation_id: uuid.UUID | None
    request_id: str
    idempotency_key: str
    session_id: uuid.UUID | None = None


def validate_idempotency_key(raw_key: str | None) -> str:
    """Validate client-supplied idempotency key or generate a fresh UUID."""
    if raw_key is None or not raw_key.strip():
        return str(uuid.uuid4())
    cleaned = raw_key.strip()
    if not _SAFE_IDEMPOTENCY_KEY_RE.match(cleaned):
        raise ValueError("Idempotency key must be 1-128 characters using [A-Za-z0-9._:-].")
    return cleaned


def compute_request_fingerprint(
    *,
    user_id: uuid.UUID,
    dataset_id: uuid.UUID,
    endpoint_kind: str,
    question: str,
    session_id: uuid.UUID | None = None,
) -> str:
    """Compute a canonical SHA-256 request fingerprint without storing raw question text."""
    payload = {
        "user_id": str(user_id),
        "dataset_id": str(dataset_id),
        "session_id": str(session_id) if session_id is not None else None,
        "endpoint_kind": endpoint_kind,
        "question": " ".join(question.strip().split()),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def make_session_factory_from_db(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """Create a session factory bound to the same database engine as ``db``."""
    bind = db.bind
    if bind is None:
        return get_session_factory()
    return async_sessionmaker(
        bind=bind,
        class_=AsyncSession,
        expire_on_commit=False,
    )


class QuotaService:
    """PostgreSQL-backed rolling-window per-user analytical query quota service."""

    def __init__(self, cleanup_interval_seconds: float = 1800.0) -> None:
        self._cleanup_interval_seconds = cleanup_interval_seconds
        self._last_cleanup_monotonic: float = 0.0

    @staticmethod
    async def _get_db_now(db: AsyncSession) -> datetime:
        """Read authoritative real-time UTC timestamp from PostgreSQL (post-lock)."""
        val = (await db.execute(select(func.clock_timestamp()))).scalar_one()
        if val.tzinfo is None:
            return val.replace(tzinfo=UTC)
        return val.astimezone(UTC)

    @staticmethod
    async def _lock_user_row(db: AsyncSession, user_id: uuid.UUID) -> None:
        """Acquire a short transaction-scoped row lock on the user's account row."""
        stmt = select(User.id).where(User.id == user_id).with_for_update()
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is None:
            raise QuotaStorageUnavailableError("User account not found for quota check.")

    @staticmethod
    async def _expire_stale_reservations_for_user(
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        db_now: datetime,
    ) -> int:
        """Transition expired undispatched reservations for ``user_id`` to EXPIRED."""
        stmt = (
            update(AnalysisQuotaReservation)
            .where(
                AnalysisQuotaReservation.user_id == user_id,
                AnalysisQuotaReservation.status == QuotaReservationStatus.RESERVED.value,
                AnalysisQuotaReservation.reservation_expires_at <= db_now,
            )
            .values(
                status=QuotaReservationStatus.EXPIRED.value,
                release_reason="reservation_expired",
                completed_at=db_now,
                updated_at=db_now,
            )
        )
        res = await db.execute(stmt)
        return int(getattr(res, "rowcount", 0) or 0)

    @staticmethod
    async def _compute_status_locked(
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        db_now: datetime,
        settings: Settings,
    ) -> QuotaStatusResponse:
        """Compute rolling-window quota status using authoritative DB time."""
        window_start = db_now - timedelta(seconds=settings.analysis_user_quota_window_seconds)

        charged_stmt = select(
            func.count(AnalysisQuotaReservation.id),
            func.min(AnalysisQuotaReservation.charged_at),
        ).where(
            AnalysisQuotaReservation.user_id == user_id,
            AnalysisQuotaReservation.status == QuotaReservationStatus.CHARGED.value,
            AnalysisQuotaReservation.charged_at > window_start,
        )
        used_count_raw, earliest_charged_at = (await db.execute(charged_stmt)).one()
        used_count = int(used_count_raw or 0)

        reserved_stmt = select(func.count(AnalysisQuotaReservation.id)).where(
            AnalysisQuotaReservation.user_id == user_id,
            AnalysisQuotaReservation.status == QuotaReservationStatus.RESERVED.value,
            AnalysisQuotaReservation.reservation_expires_at > db_now,
        )
        reserved_count = int((await db.execute(reserved_stmt)).scalar_one() or 0)

        limit = settings.analysis_user_quota_limit
        remaining = max(0, limit - used_count - reserved_count)

        next_available_at: datetime | None = None
        if earliest_charged_at is not None and used_count > 0:
            if earliest_charged_at.tzinfo is None:
                earliest_charged_at = earliest_charged_at.replace(tzinfo=UTC)
            next_available_at = earliest_charged_at + timedelta(
                seconds=settings.analysis_user_quota_window_seconds
            )

        return QuotaStatusResponse(
            enabled=settings.analysis_user_quota_enabled,
            limit=limit,
            window_seconds=settings.analysis_user_quota_window_seconds,
            used=used_count,
            reserved=reserved_count,
            remaining=remaining,
            next_available_at=next_available_at,
            server_time=db_now,
        )

    async def get_quota_status(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        settings: Settings | None = None,
    ) -> QuotaStatusResponse:
        """Return current rolling-window quota status for ``user_id``."""
        cfg = settings or get_settings()
        try:
            db_now = await self._get_db_now(db)
            return await self._compute_status_locked(
                db,
                user_id=user_id,
                db_now=db_now,
                settings=cfg,
            )
        except SQLAlchemyError as exc:
            logger.warning("Failed to query user quota status: %s", exc)
            raise QuotaStorageUnavailableError() from exc

    async def reserve_or_check_idempotency(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        user_id: uuid.UUID,
        request_id: str,
        idempotency_key: str,
        request_fingerprint: str,
        endpoint_kind: str,
        session_id: uuid.UUID | None = None,
        settings: Settings | None = None,
    ) -> QuotaAdmissionDecision:
        """Atomically check idempotency and reserve one quota slot in a short transaction."""
        cfg = settings or get_settings()
        if not cfg.analysis_user_quota_enabled:
            return QuotaAdmissionDecision(
                action="bypassed",
                reservation_id=None,
                request_id=request_id,
                idempotency_key=idempotency_key,
                session_id=session_id,
            )

        try:
            async with session_factory() as tx_db:
                async with tx_db.begin():
                    await self._lock_user_row(tx_db, user_id)
                    db_now = await self._get_db_now(tx_db)
                    await self._expire_stale_reservations_for_user(
                        tx_db, user_id=user_id, db_now=db_now
                    )

                    # 1. Idempotency check
                    existing_stmt = select(AnalysisQuotaReservation).where(
                        AnalysisQuotaReservation.user_id == user_id,
                        AnalysisQuotaReservation.idempotency_key == idempotency_key,
                    )
                    existing = (await tx_db.execute(existing_stmt)).scalar_one_or_none()
                    if existing is not None:
                        if existing.request_fingerprint != request_fingerprint:
                            raise QuotaIdempotencyConflictError(
                                "Idempotency key cannot be reused for a different "
                                "analytical request."
                            )

                        if existing.status == QuotaReservationStatus.RESERVED.value:
                            raise QuotaDuplicateInProgressError(
                                request_id=existing.request_id,
                                session_id=existing.session_id,
                            )

                        if existing.status == QuotaReservationStatus.CHARGED.value:
                            if existing.workflow_status in (None, "running"):
                                raise QuotaDuplicateInProgressError(
                                    request_id=existing.request_id,
                                    session_id=existing.session_id,
                                )
                            if (
                                existing.workflow_status == "completed"
                                and existing.session_id is not None
                            ):
                                return QuotaAdmissionDecision(
                                    action="replay_session",
                                    reservation_id=existing.id,
                                    request_id=existing.request_id,
                                    idempotency_key=idempotency_key,
                                    session_id=existing.session_id,
                                )
                            raise QuotaDuplicateProcessedError(
                                request_id=existing.request_id,
                                session_id=existing.session_id,
                            )

                        raise QuotaDuplicateProcessedError(
                            request_id=existing.request_id,
                            session_id=existing.session_id,
                        )

                    # 2. Capacity check
                    status_snapshot = await self._compute_status_locked(
                        tx_db,
                        user_id=user_id,
                        db_now=db_now,
                        settings=cfg,
                    )
                    if status_snapshot.remaining <= 0:
                        raise AnalysisQuotaExceededError(status_snapshot)

                    # 3. Create temporary reservation
                    expires_at = db_now + timedelta(
                        seconds=cfg.analysis_user_quota_reservation_ttl_seconds
                    )
                    reservation = AnalysisQuotaReservation(
                        user_id=user_id,
                        request_id=request_id,
                        idempotency_key=idempotency_key,
                        request_fingerprint=request_fingerprint,
                        endpoint_kind=endpoint_kind,
                        status=QuotaReservationStatus.RESERVED.value,
                        reserved_at=db_now,
                        reservation_expires_at=expires_at,
                        workflow_status="running",
                        session_id=session_id,
                    )
                    tx_db.add(reservation)
                    await tx_db.flush()
                    res_id = reservation.id

                return QuotaAdmissionDecision(
                    action="reserved",
                    reservation_id=res_id,
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    session_id=session_id,
                )
        except QuotaServiceError:
            raise
        except IntegrityError as exc:
            logger.warning("Quota reservation integrity conflict: %s", exc)
            raise QuotaDuplicateInProgressError() from exc
        except SQLAlchemyError as exc:
            logger.error("Quota reservation database error (fail-closed): %s", exc)
            raise QuotaStorageUnavailableError() from exc
        finally:
            await self._maybe_purge_expired_records(session_factory, settings=cfg)

    async def _maybe_purge_expired_records(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        settings: Settings,
    ) -> int:
        """Periodically execute bounded retention cleanup in a separate short transaction."""
        now_mono = time.monotonic()
        if (now_mono - self._last_cleanup_monotonic) < self._cleanup_interval_seconds:
            return 0
        self._last_cleanup_monotonic = now_mono
        try:
            async with session_factory() as clean_db:
                async with clean_db.begin():
                    return await self.purge_expired_ledger_records(
                        clean_db,
                        settings=settings,
                        batch_size=200,
                    )
        except SQLAlchemyError:
            logger.debug("Bounded quota retention cleanup skipped due to DB error", exc_info=True)
            return 0

    async def charge_reservation_on_dispatch(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        user_id: uuid.UUID,
        reservation_id: uuid.UUID,
    ) -> None:
        """Atomically transition a RESERVED slot to CHARGED before first provider dispatch."""
        try:
            async with session_factory() as tx_db:
                async with tx_db.begin():
                    stmt = (
                        select(AnalysisQuotaReservation)
                        .where(
                            AnalysisQuotaReservation.id == reservation_id,
                            AnalysisQuotaReservation.user_id == user_id,
                        )
                        .with_for_update()
                    )
                    res = (await tx_db.execute(stmt)).scalar_one_or_none()
                    if res is None:
                        raise QuotaReservationExpiredError(
                            "Analytical quota reservation not found."
                        )

                    db_now = await self._get_db_now(tx_db)
                    if res.status == QuotaReservationStatus.CHARGED.value:
                        return

                    if res.status != QuotaReservationStatus.RESERVED.value:
                        raise QuotaReservationExpiredError(
                            f"Analytical quota reservation is in '{res.status}' state."
                        )

                    expires_at = res.reservation_expires_at
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=UTC)
                    if expires_at <= db_now:
                        res.status = QuotaReservationStatus.EXPIRED.value
                        res.release_reason = "reservation_expired"
                        res.completed_at = db_now
                        res.updated_at = db_now
                        raise QuotaReservationExpiredError()

                    res.status = QuotaReservationStatus.CHARGED.value
                    res.charged_at = db_now
                    res.updated_at = db_now
        except QuotaServiceError:
            raise
        except SQLAlchemyError as exc:
            logger.error("Quota dispatch charge failed (fail-closed): %s", exc)
            raise QuotaStorageUnavailableError() from exc

    async def release_reservation_if_unspent(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        reason: str,
        workflow_status: str = "cancelled",
    ) -> bool:
        """Release an undispatched RESERVED slot; never touches a CHARGED record."""
        try:
            async with session_factory() as tx_db:
                async with tx_db.begin():
                    db_now = await self._get_db_now(tx_db)
                    stmt = (
                        update(AnalysisQuotaReservation)
                        .where(
                            AnalysisQuotaReservation.id == reservation_id,
                            AnalysisQuotaReservation.user_id == user_id,
                            AnalysisQuotaReservation.status
                            == QuotaReservationStatus.RESERVED.value,
                        )
                        .values(
                            status=QuotaReservationStatus.RELEASED.value,
                            released_at=db_now,
                            completed_at=db_now,
                            release_reason=reason[:64],
                            workflow_status=workflow_status[:32],
                            updated_at=db_now,
                        )
                    )
                    result = await tx_db.execute(stmt)
                    return int(getattr(result, "rowcount", 0) or 0) > 0
        except SQLAlchemyError as exc:
            logger.warning("Failed to release undispatched quota reservation: %s", exc)
            return False

    async def mark_workflow_finished(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        workflow_status: str,
        session_id: uuid.UUID | None = None,
    ) -> None:
        """Record terminal workflow status on the quota ledger without altering charge state."""
        try:
            async with session_factory() as tx_db:
                async with tx_db.begin():
                    db_now = await self._get_db_now(tx_db)
                    values: dict[str, Any] = {
                        "workflow_status": workflow_status[:32],
                        "completed_at": db_now,
                        "updated_at": db_now,
                    }
                    if session_id is not None:
                        values["session_id"] = session_id
                    stmt = (
                        update(AnalysisQuotaReservation)
                        .where(
                            AnalysisQuotaReservation.id == reservation_id,
                            AnalysisQuotaReservation.user_id == user_id,
                        )
                        .values(**values)
                    )
                    await tx_db.execute(stmt)
        except SQLAlchemyError as exc:
            logger.warning("Failed to update quota ledger workflow status: %s", exc)

    async def purge_expired_ledger_records(
        self,
        db: AsyncSession,
        *,
        settings: Settings | None = None,
        batch_size: int = 500,
    ) -> int:
        """Bounded retention cleanup for terminal quota records older than retention horizon."""
        cfg = settings or get_settings()
        db_now = await self._get_db_now(db)
        retention_cutoff = db_now - timedelta(seconds=cfg.analysis_user_quota_retention_seconds)
        window_cutoff = db_now - timedelta(seconds=cfg.analysis_user_quota_window_seconds)

        subq = (
            select(AnalysisQuotaReservation.id)
            .where(
                AnalysisQuotaReservation.created_at < retention_cutoff,
                or_(
                    AnalysisQuotaReservation.status.in_(
                        [
                            QuotaReservationStatus.RELEASED.value,
                            QuotaReservationStatus.EXPIRED.value,
                        ]
                    ),
                    and_(
                        AnalysisQuotaReservation.status == QuotaReservationStatus.CHARGED.value,
                        AnalysisQuotaReservation.charged_at < window_cutoff,
                    ),
                ),
            )
            .limit(batch_size)
        )
        stmt = delete(AnalysisQuotaReservation).where(AnalysisQuotaReservation.id.in_(subq))
        res = await db.execute(stmt)
        return int(getattr(res, "rowcount", 0) or 0)


quota_service = QuotaService()
