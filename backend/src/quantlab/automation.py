from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum
from threading import Event, Thread
from typing import TYPE_CHECKING, Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    and_,
    case,
    create_engine,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.orm import Mapped, Session, load_only, mapped_column

from quantlab.config import Settings
from quantlab.persistence import Base, DatasetSnapshotRecord, _sqlite_fk
from quantlab.phase4 import ReconciliationService, TradingCycleRecord, TradingCycleService

if TYPE_CHECKING:
    from quantlab.market_data import CorporateAction, Observation


class JobType(StrEnum):
    SYNC_MARKET_IDENTITIES = "SYNC_MARKET_IDENTITIES"
    SYNC_MARKET_PRICE_TASK = "SYNC_MARKET_PRICE_TASK"
    SYNC_MARKET_CATALOG = "SYNC_MARKET_CATALOG"
    RUN_PAPER_CYCLE = "RUN_PAPER_CYCLE"
    RUN_PAPER_DEPLOYMENT = "RUN_PAPER_DEPLOYMENT"
    PREPARE_PAPER_SESSION = "PREPARE_PAPER_SESSION"
    RUN_RECONCILIATION = "RUN_RECONCILIATION"
    MONITOR_PAPER_DEPLOYMENT = "MONITOR_PAPER_DEPLOYMENT"


class ScheduleType(StrEnum):
    INTERVAL = "INTERVAL"
    DAILY = "DAILY"


class MisfirePolicy(StrEnum):
    RUN_ONCE_IF_MISSED = "RUN_ONCE_IF_MISSED"
    SKIP_IF_TOO_OLD = "SKIP_IF_TOO_OLD"


class RunStatus(StrEnum):
    PENDING = "PENDING"
    CLAIMED = "CLAIMED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    FAILED = "FAILED"
    DEAD_LETTER = "DEAD_LETTER"
    CANCELLED = "CANCELLED"


class AttemptStatus(StrEnum):
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    LEASE_LOST = "LEASE_LOST"


MANAGED_JOB_TYPES = frozenset(
    {
        JobType.RUN_PAPER_DEPLOYMENT,
        JobType.PREPARE_PAPER_SESSION,
        JobType.MONITOR_PAPER_DEPLOYMENT,
    }
)
AUTONOMOUS_DAILY_TIME = "09:00"
AUTONOMOUS_TIMEZONE = "America/New_York"
MONITOR_INTERVAL_SECONDS = 3600
PREOPEN_EXECUTION_INTENT_BLOCK = "PREOPEN_EXECUTION_INTENT_NOT_PERSISTED"
PREOPEN_EXECUTION_INTENT_INVALID = "PREOPEN_EXECUTION_INTENT_INVALID"

TERMINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.DEAD_LETTER, RunStatus.CANCELLED}


class ScheduledJob(Base):
    __tablename__ = "scheduled_jobs"
    __table_args__ = (
        CheckConstraint(
            "interval_seconds IS NULL OR interval_seconds > 0", name="ck_job_interval_positive"
        ),
        CheckConstraint("misfire_grace_seconds >= 0", name="ck_job_misfire_nonnegative"),
        CheckConstraint("max_attempts BETWEEN 1 AND 100", name="ck_job_attempts_range"),
        Index("ix_scheduled_jobs_due", "enabled", "next_run_at"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_type: Mapped[str] = mapped_column(String(40), nullable=False)
    account_id: Mapped[str] = mapped_column(
        ForeignKey("paper_accounts.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_id: Mapped[str | None] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(nullable=False, default=True)
    schedule_type: Mapped[str] = mapped_column(String(20), nullable=False)
    interval_seconds: Mapped[int | None] = mapped_column(Integer)
    daily_time: Mapped[str | None] = mapped_column(String(8))
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    misfire_policy: Mapped[str] = mapped_column(String(30), nullable=False)
    misfire_grace_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    config_json: Mapped[str] = mapped_column(Text, nullable=False)
    correlation_metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class JobRun(Base):
    __tablename__ = "job_runs"
    __table_args__ = (
        UniqueConstraint("scheduled_job_id", "occurrence_key", name="uq_job_run_occurrence"),
        Index("ix_job_runs_claim", "status", "next_attempt_at", "lease_expires_at"),
        Index("ix_job_runs_schedule", "scheduled_job_id", "scheduled_for"),
        Index("ix_job_runs_created", "created_at"),
        Index("ix_job_runs_correlation", "correlation_id"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scheduled_job_id: Mapped[str] = mapped_column(
        ForeignKey("scheduled_jobs.id", ondelete="RESTRICT"), nullable=False
    )
    occurrence_key: Mapped[str] = mapped_column(String(128), nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_acquired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    fencing_token: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    config_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    trading_cycle_id: Mapped[str | None] = mapped_column(String(64))
    deployment_id: Mapped[str | None] = mapped_column(String(64), index=True)
    monitoring_id: Mapped[str | None] = mapped_column(String(64), index=True)
    reconciliation_id: Mapped[str | None] = mapped_column(String(64))
    outcome: Mapped[str | None] = mapped_column(String(40))
    no_action_reason: Mapped[str | None] = mapped_column(String(100))
    failure_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JobAttempt(Base):
    __tablename__ = "job_attempts"
    __table_args__ = (
        UniqueConstraint("job_run_id", "attempt_number"),
        CheckConstraint("attempt_number > 0", name="ck_attempt_number_positive"),
        Index("ix_attempt_worker", "worker_id"),
        Index("ix_attempt_correlation", "correlation_id"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_run_id: Mapped[str] = mapped_column(
        ForeignKey("job_runs.id", ondelete="RESTRICT"), nullable=False
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    worker_id: Mapped[str] = mapped_column(String(128), nullable=False)
    fencing_token: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    error_type: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(Text)
    retryable: Mapped[bool | None] = mapped_column()
    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False)


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"
    worker_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    scheduler_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("job_runs.id", ondelete="SET NULL")
    )
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PreOpenExecutionIntentRecord(Base):
    """Immutable ekonomická instrukce vytvořená před zamýšleným XNYS open."""

    __tablename__ = "preopen_execution_intents"
    __table_args__ = (
        UniqueConstraint(
            "deployment_id",
            "execution_session",
            "instrument_id",
            name="uq_preopen_intent_logical_identity",
        ),
        CheckConstraint("quantity > 0", name="ck_preopen_intent_quantity_positive"),
        CheckConstraint("side IN ('BUY', 'SELL')", name="ck_preopen_intent_side"),
        CheckConstraint("order_type = 'MARKET'", name="ck_preopen_intent_order_type"),
        CheckConstraint("sizing_reference_price > 0", name="ck_preopen_intent_reference_positive"),
        CheckConstraint(
            "created_at < intended_execution_open", name="ck_preopen_intent_created_preopen"
        ),
        CheckConstraint(
            "decision_time < intended_execution_open", name="ck_preopen_intent_decision_preopen"
        ),
        CheckConstraint(
            "sizing_reference_known_at <= decision_time", name="ck_preopen_intent_reference_causal"
        ),
    )
    intent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    deployment_id: Mapped[str] = mapped_column(
        ForeignKey("strategy_deployments.deployment_id", ondelete="RESTRICT"), nullable=False
    )
    account_id: Mapped[str] = mapped_column(
        ForeignKey("paper_accounts.id", ondelete="RESTRICT"), nullable=False
    )
    strategy_id: Mapped[str] = mapped_column(String(100), nullable=False)
    instrument_id: Mapped[str] = mapped_column(String(40), nullable=False)
    side: Mapped[str] = mapped_column(String(10), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 8), nullable=False)
    order_type: Mapped[str] = mapped_column(String(10), nullable=False)
    execution_session: Mapped[date] = mapped_column(Date, nullable=False)
    intended_execution_open: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    decision_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sizing_reference_price: Mapped[Decimal] = mapped_column(Numeric(24, 8), nullable=False)
    sizing_reference_known_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    snapshot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    universe_id: Mapped[str] = mapped_column(String(64), nullable=False)
    signal_observation_ids_json: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False)
    integrity_hash: Mapped[str] = mapped_column(String(64), nullable=False)


@dataclass(frozen=True, slots=True)
class _VerifiedPreOpenFields:
    instrument_id: str
    side: str
    quantity: Decimal
    decision_time: datetime
    intent_id: str
    order_type: str


def utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def mark_preopen_equity(
    cash: Decimal,
    positions: dict[str, Decimal],
    signal_references: dict[str, Decimal],
) -> Decimal:
    """Ocení účet pouze causal signal cenami dostupnými při PREPARE."""
    if set(positions) - set(signal_references):
        raise ValueError("Pre-open mark postrádá causal signal reference")
    values = (cash, *positions.values(), *signal_references.values())
    if any(not value.is_finite() for value in values) or any(
        value <= 0 for value in signal_references.values()
    ):
        raise ValueError("Pre-open mark obsahuje neplatnou hodnotu")
    return cash + sum(
        (quantity * signal_references[instrument] for instrument, quantity in positions.items()),
        Decimal(0),
    )


def preopen_execution_delta(
    *,
    marked_equity: Decimal,
    weight: Decimal,
    signal_reference: Decimal,
    split_ratio: Decimal,
    position: Decimal,
    pending: Decimal,
) -> tuple[Decimal, Decimal]:
    """Vrátí execution-unit reference a delta bez použití opening printu."""
    if signal_reference <= 0 or split_ratio <= 0:
        raise ValueError("Pre-open sizing reference a split ratio musí být kladné")
    execution_reference = signal_reference / split_ratio
    desired = (marked_equity * weight / execution_reference).to_integral_value(rounding=ROUND_DOWN)
    return execution_reference, desired - position * split_ratio - pending


def validate_payload(payload: dict[str, Any]) -> None:
    forbidden = {"broker", "live", "mode", "trading_mode", "live_trading_enabled"}
    stack: list[object] = [payload]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            normalized_keys = {str(key).lower() for key in value}
            if forbidden.intersection(normalized_keys):
                raise ValueError("Automation konfigurace nesmí obsahovat execution mode ani broker")
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)


def next_occurrence(job: ScheduledJob, previous: datetime) -> datetime:
    previous = utc(previous)
    if job.schedule_type == ScheduleType.INTERVAL:
        if not job.interval_seconds or job.interval_seconds <= 0:
            raise ValueError("Interval musí být kladný")
        return previous + timedelta(seconds=job.interval_seconds)
    try:
        zone = ZoneInfo(job.timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("Neplatná časová zóna") from exc
    if not job.daily_time:
        raise ValueError("Daily schedule vyžaduje čas")
    hour, minute = parse_daily_time(job.daily_time)
    local_day = previous.astimezone(zone).date() + timedelta(days=1)
    # fold=0 volí první výskyt opakované hodiny; neexistující hodina se normalizuje dopředu.
    candidate = datetime.combine(local_day, time(hour, minute), zone).replace(fold=0)
    roundtrip = candidate.astimezone(UTC).astimezone(zone)
    if (roundtrip.hour, roundtrip.minute) != (hour, minute):
        candidate = roundtrip
    return candidate.astimezone(UTC)


def parse_daily_time(value: str) -> tuple[int, int]:
    try:
        parsed = time.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Daily čas musí mít platný formát HH:MM") from exc
    if parsed.second or parsed.microsecond or len(value) != 5:
        raise ValueError("Daily čas musí mít platný formát HH:MM")
    return parsed.hour, parsed.minute


def daily_occurrence_at_or_after(value: datetime, daily_time: str, timezone: str) -> datetime:
    """Vrátí první timezone-aware daily occurrence, která není před value."""
    current = utc(value)
    try:
        zone = ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("Neplatná časová zóna") from exc
    hour, minute = parse_daily_time(daily_time)
    local = current.astimezone(zone)
    candidate = datetime.combine(local.date(), time(hour, minute), zone).replace(fold=0)
    roundtrip = candidate.astimezone(UTC).astimezone(zone)
    if (roundtrip.hour, roundtrip.minute) != (hour, minute):
        candidate = roundtrip
    candidate_utc = candidate.astimezone(UTC)
    if candidate_utc < current:
        next_day = local.date() + timedelta(days=1)
        candidate = datetime.combine(next_day, time(hour, minute), zone).replace(fold=0)
        roundtrip = candidate.astimezone(UTC).astimezone(zone)
        if (roundtrip.hour, roundtrip.minute) != (hour, minute):
            candidate = roundtrip
        candidate_utc = candidate.astimezone(UTC)
    return candidate_utc


class AutomationRepository:
    def __init__(self, database_url: str, bootstrap_test_schema: bool = False) -> None:
        self.engine = create_engine(database_url)
        if database_url.startswith("sqlite"):
            from sqlalchemy import event

            event.listen(self.engine, "connect", _sqlite_fk)
        if bootstrap_test_schema:
            Base.metadata.create_all(self.engine)

    def create_job(
        self,
        *,
        job_type: JobType,
        account_id: str,
        schedule_type: ScheduleType,
        next_run_at: datetime,
        strategy_id: str | None = None,
        interval_seconds: int | None = None,
        daily_time: str | None = None,
        timezone: str = "UTC",
        misfire_policy: MisfirePolicy = MisfirePolicy.RUN_ONCE_IF_MISSED,
        misfire_grace_seconds: int = 3600,
        max_attempts: int = 5,
        config: dict[str, Any] | None = None,
        enabled: bool = True,
        job_id: str | None = None,
    ) -> ScheduledJob:
        config = config or {}
        validate_payload(config)
        ZoneInfo(timezone)
        if job_type in {
            JobType.SYNC_MARKET_CATALOG,
            JobType.SYNC_MARKET_PRICE_TASK,
            JobType.SYNC_MARKET_IDENTITIES,
        } and (config or strategy_id is not None):
            raise ValueError("Katalog nepřijímá strategy_id ani vlastní konfiguraci")
        if job_type == JobType.RUN_PAPER_CYCLE and not strategy_id:
            raise ValueError("Paper cycle vyžaduje strategy_id")
        if job_type == JobType.RUN_PAPER_DEPLOYMENT:
            if strategy_id is not None or set(config) != {"deployment_id"}:
                raise ValueError("Deployment job přijímá pouze deployment_id")
            if not isinstance(config["deployment_id"], str) or not config["deployment_id"]:
                raise ValueError("Deployment job vyžaduje platné deployment_id")
        if job_type == JobType.PREPARE_PAPER_SESSION:
            if strategy_id is not None or set(config) != {"deployment_id"}:
                raise ValueError("Session orchestration přijímá pouze deployment_id")
            if not isinstance(config["deployment_id"], str) or not config["deployment_id"]:
                raise ValueError("Session orchestration vyžaduje platné deployment_id")
        if job_type == JobType.MONITOR_PAPER_DEPLOYMENT and set(config) != {"monitoring_id"}:
            raise ValueError("Monitoring job přijímá pouze monitoring_id")
        if schedule_type == ScheduleType.INTERVAL and (
            interval_seconds is None or interval_seconds <= 0
        ):
            raise ValueError("Interval musí být kladný")
        if schedule_type == ScheduleType.DAILY:
            if not daily_time:
                raise ValueError("Daily schedule vyžaduje čas")
            parse_daily_time(daily_time)
        now = datetime.now(UTC)
        row = ScheduledJob(
            id=job_id or str(uuid4()),
            job_type=job_type,
            account_id=account_id,
            strategy_id=strategy_id,
            enabled=enabled,
            schedule_type=schedule_type,
            interval_seconds=interval_seconds,
            daily_time=daily_time,
            timezone=timezone,
            misfire_policy=misfire_policy,
            misfire_grace_seconds=misfire_grace_seconds,
            next_run_at=utc(next_run_at),
            max_attempts=max_attempts,
            config_json=json.dumps(config, sort_keys=True),
            correlation_metadata_json="{}",
            created_at=now,
            updated_at=now,
        )
        with Session(self.engine) as session:
            session.add(row)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                if job_id is None:
                    raise
                concurrent = session.get(ScheduledJob, job_id)
                if concurrent is None:
                    raise
                session.expunge(concurrent)
                return concurrent
            session.refresh(row)
            session.expunge(row)
        return row

    @staticmethod
    def monitoring_job_id(monitoring_id: str) -> str:
        return hashlib.sha256(f"monitor-paper-deployment:{monitoring_id}".encode()).hexdigest()

    def ensure_monitoring_job(
        self,
        *,
        monitoring_id: str,
        account_id: str,
        now: datetime | None = None,
    ) -> ScheduledJob:
        """Idempotentně vytvoří nebo opraví deterministický monitoring schedule."""
        now = utc(now or datetime.now(UTC))
        job_id = self.monitoring_job_id(monitoring_id)
        expected_config = json.dumps({"monitoring_id": monitoring_id}, sort_keys=True)
        with Session(self.engine) as session, session.begin():
            row = session.get(ScheduledJob, job_id, with_for_update=True)
            if row is None:
                row = ScheduledJob(
                    id=job_id,
                    job_type=JobType.MONITOR_PAPER_DEPLOYMENT,
                    account_id=account_id,
                    strategy_id=None,
                    enabled=True,
                    schedule_type=ScheduleType.INTERVAL,
                    interval_seconds=MONITOR_INTERVAL_SECONDS,
                    daily_time=None,
                    timezone="UTC",
                    misfire_policy=MisfirePolicy.RUN_ONCE_IF_MISSED,
                    misfire_grace_seconds=MONITOR_INTERVAL_SECONDS,
                    next_run_at=now,
                    max_attempts=5,
                    config_json=expected_config,
                    correlation_metadata_json="{}",
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                session.flush()
            else:
                if (
                    row.job_type != JobType.MONITOR_PAPER_DEPLOYMENT
                    or row.account_id != account_id
                    or row.strategy_id is not None
                    or row.config_json != expected_config
                ):
                    raise ValueError("Monitoring job má konfliktní deterministickou identitu")
                drifted = (
                    not row.enabled
                    or row.schedule_type != ScheduleType.INTERVAL
                    or row.interval_seconds != MONITOR_INTERVAL_SECONDS
                    or row.daily_time is not None
                    or row.timezone != "UTC"
                    or row.misfire_policy != MisfirePolicy.RUN_ONCE_IF_MISSED
                    or row.misfire_grace_seconds != MONITOR_INTERVAL_SECONDS
                    or row.max_attempts != 5
                )
                row.enabled = True
                row.schedule_type = ScheduleType.INTERVAL
                row.interval_seconds = MONITOR_INTERVAL_SECONDS
                row.daily_time = None
                row.timezone = "UTC"
                row.misfire_policy = MisfirePolicy.RUN_ONCE_IF_MISSED
                row.misfire_grace_seconds = MONITOR_INTERVAL_SECONDS
                row.max_attempts = 5
                if drifted:
                    row.next_run_at = now
                row.updated_at = now
                session.flush()
            session.refresh(row)
            session.expunge(row)
            return row

    def reconcile_managed_schedules(self, now: datetime | None = None) -> int:
        """Před pollingem fail-closed vypne legacy/drifted autonomous schedule."""
        current = utc(now or datetime.now(UTC))
        disabled = 0
        with Session(self.engine) as session, session.begin():
            rows = tuple(
                session.scalars(
                    select(ScheduledJob)
                    .where(
                        ScheduledJob.job_type == JobType.PREPARE_PAPER_SESSION,
                        ScheduledJob.enabled.is_(True),
                    )
                    .with_for_update()
                )
            )
            for row in rows:
                canonical = (
                    row.schedule_type == ScheduleType.DAILY
                    and row.interval_seconds is None
                    and row.daily_time == AUTONOMOUS_DAILY_TIME
                    and row.timezone == AUTONOMOUS_TIMEZONE
                    and row.misfire_policy == MisfirePolicy.SKIP_IF_TOO_OLD
                    and row.misfire_grace_seconds == 1
                    and row.max_attempts == 1
                )
                if canonical:
                    continue
                row.enabled = False
                row.updated_at = current
                disabled += 1
        return disabled

    def retry_managed_run(
        self,
        run_id: str,
        *,
        actor: dict[str, str],
        reason: str,
        correlation_id: str,
        now: datetime | None = None,
    ) -> JobRun:
        """Atomicky persistuje managed retry transition i control audit evidence."""
        if not reason.strip():
            raise ValueError("Retry vyžaduje auditní důvod")
        current = utc(now or datetime.now(UTC))
        from quantlab.phase4 import AuditEventRecord

        event_type = "CONTROL_AUTOMATION_RUN_RETRY"
        entity_type = "job_run"
        identity = hashlib.sha256(
            json.dumps(
                [event_type, entity_type, run_id, actor["actor_id"], reason, correlation_id],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        with Session(self.engine) as session, session.begin():
            run = session.scalar(select(JobRun).where(JobRun.id == run_id).with_for_update())
            if run is None:
                raise KeyError(run_id)
            job = session.get(ScheduledJob, run.scheduled_job_id)
            if job is None or JobType(job.job_type) not in MANAGED_JOB_TYPES:
                raise ValueError("Operator retry je určen pouze pro managed PAPER jobs")
            if run.status == RunStatus.SUCCEEDED:
                raise ValueError("Úspěšný run nelze opakovat")
            if run.status not in {RunStatus.FAILED, RunStatus.DEAD_LETTER}:
                raise ValueError("Run není v retry stavu")
            run.status = RunStatus.RETRY_SCHEDULED
            run.next_attempt_at = current
            run.finished_at = None
            if session.get(AuditEventRecord, identity) is None:
                session.add(
                    AuditEventRecord(
                        id=identity,
                        timestamp=current,
                        event_type=event_type,
                        entity_type=entity_type,
                        entity_id=run_id,
                        trading_cycle_id=None,
                        correlation_id=correlation_id,
                        payload_json=json.dumps({"actor": actor, "reason": reason}, sort_keys=True),
                    )
                )
            session.flush()
            session.refresh(run)
            session.expunge(run)
            return run

    def create_deployment_job(self, *, deployment_id: str, **schedule: Any) -> ScheduledJob:
        """Vytvoří idempotentní job pouze z ověřené persistentní deployment lineage."""
        from quantlab.persistence import StrategyDeploymentRecord

        with Session(self.engine) as session:
            deployment = session.get(StrategyDeploymentRecord, deployment_id)
            if deployment is None:
                raise KeyError(deployment_id)
            if deployment.status != "APPROVED":
                raise ValueError("Deployment job vyžaduje APPROVED deployment")
            existing = session.scalar(
                select(ScheduledJob).where(
                    ScheduledJob.job_type == JobType.RUN_PAPER_DEPLOYMENT,
                    ScheduledJob.config_json
                    == json.dumps({"deployment_id": deployment_id}, sort_keys=True),
                )
            )
            if existing is not None:
                session.expunge(existing)
                return existing
            account_id = deployment.paper_account_id
        return self.create_job(
            job_type=JobType.RUN_PAPER_DEPLOYMENT,
            account_id=account_id,
            strategy_id=None,
            config={"deployment_id": deployment_id},
            job_id=hashlib.sha256(f"paper-deployment:{deployment_id}".encode()).hexdigest(),
            **schedule,
        )

    def set_autonomous_deployment(
        self, *, deployment_id: str, enabled: bool, now: datetime | None = None
    ) -> ScheduledJob:
        """Idempotentně zapne nebo vypne opt-in XNYS-open orchestrace deploymentu."""
        from quantlab.persistence import StrategyDeploymentRecord
        from quantlab.phase7 import PaperMonitoringRunRecord

        now = utc(now or datetime.now(UTC))
        job_id = hashlib.sha256(f"paper-session:{deployment_id}".encode()).hexdigest()
        expected_config = json.dumps({"deployment_id": deployment_id}, sort_keys=True)
        next_open_schedule = daily_occurrence_at_or_after(
            now, AUTONOMOUS_DAILY_TIME, AUTONOMOUS_TIMEZONE
        )
        with Session(self.engine) as session:
            deployment = session.get(StrategyDeploymentRecord, deployment_id)
            if deployment is None:
                raise KeyError(deployment_id)
            if deployment.status != "APPROVED":
                raise ValueError("Autonomous orchestrace vyžaduje APPROVED deployment")
            active = session.scalar(
                select(PaperMonitoringRunRecord).where(
                    PaperMonitoringRunRecord.deployment_id == deployment_id,
                    PaperMonitoringRunRecord.state == "ACTIVE",
                )
            )
            if enabled and active is None:
                raise ValueError("Autonomous orchestrace vyžaduje ACTIVE monitoring")
            if enabled and active is not None:
                monitoring_job = session.get(
                    ScheduledJob, self.monitoring_job_id(active.monitoring_id)
                )
                expected_monitor_config = json.dumps(
                    {"monitoring_id": active.monitoring_id}, sort_keys=True
                )
                if (
                    monitoring_job is None
                    or not monitoring_job.enabled
                    or monitoring_job.job_type != JobType.MONITOR_PAPER_DEPLOYMENT
                    or monitoring_job.account_id != deployment.paper_account_id
                    or monitoring_job.strategy_id is not None
                    or monitoring_job.config_json != expected_monitor_config
                    or monitoring_job.schedule_type != ScheduleType.INTERVAL
                    or monitoring_job.interval_seconds != MONITOR_INTERVAL_SECONDS
                    or monitoring_job.daily_time is not None
                    or monitoring_job.timezone != "UTC"
                    or monitoring_job.misfire_policy != MisfirePolicy.RUN_ONCE_IF_MISSED
                    or monitoring_job.misfire_grace_seconds != MONITOR_INTERVAL_SECONDS
                    or monitoring_job.max_attempts != 5
                    or utc(monitoring_job.next_run_at)
                    > now + timedelta(seconds=MONITOR_INTERVAL_SECONDS)
                ):
                    raise ValueError(
                        "Autonomous orchestrace vyžaduje validní enabled monitoring schedule"
                    )
            existing = session.get(ScheduledJob, job_id)
            if existing is not None:
                if (
                    existing.job_type != JobType.PREPARE_PAPER_SESSION
                    or existing.account_id != deployment.paper_account_id
                    or existing.strategy_id is not None
                    or existing.config_json != expected_config
                ):
                    raise ValueError("Autonomous job má konfliktní deterministickou identitu")
                existing.enabled = enabled
                if enabled:
                    existing.schedule_type = ScheduleType.DAILY
                    existing.interval_seconds = None
                    existing.daily_time = AUTONOMOUS_DAILY_TIME
                    existing.timezone = AUTONOMOUS_TIMEZONE
                    existing.misfire_policy = MisfirePolicy.SKIP_IF_TOO_OLD
                    existing.misfire_grace_seconds = 1
                    existing.max_attempts = 1
                    existing.next_run_at = next_open_schedule
                existing.updated_at = now
                session.commit()
                session.refresh(existing)
                session.expunge(existing)
                return existing
            account_id = deployment.paper_account_id
        return self.create_job(
            job_type=JobType.PREPARE_PAPER_SESSION,
            account_id=account_id,
            schedule_type=ScheduleType.DAILY,
            daily_time=AUTONOMOUS_DAILY_TIME,
            timezone=AUTONOMOUS_TIMEZONE,
            next_run_at=next_open_schedule,
            misfire_policy=MisfirePolicy.SKIP_IF_TOO_OLD,
            misfire_grace_seconds=1,
            max_attempts=1,
            config={"deployment_id": deployment_id},
            enabled=enabled,
            job_id=job_id,
        )

    def materialize_execution_session(
        self,
        *,
        deployment_id: str,
        account_id: str,
        execution_session: date,
        execution_time: datetime,
        created_at: datetime,
    ) -> str:
        """Vytvoří nejvýše jednu execution occurrence pro deployment a XNYS session."""
        job_id = hashlib.sha256(f"paper-deployment:{deployment_id}".encode()).hexdigest()
        with Session(self.engine) as session, session.begin():
            job = session.get(ScheduledJob, job_id)
            if job is None:
                job = ScheduledJob(
                    id=job_id,
                    job_type=JobType.RUN_PAPER_DEPLOYMENT,
                    account_id=account_id,
                    strategy_id=None,
                    enabled=False,
                    schedule_type=ScheduleType.INTERVAL,
                    interval_seconds=86400,
                    daily_time=None,
                    timezone="UTC",
                    misfire_policy=MisfirePolicy.SKIP_IF_TOO_OLD,
                    misfire_grace_seconds=0,
                    next_run_at=utc(execution_time),
                    max_attempts=5,
                    config_json=json.dumps({"deployment_id": deployment_id}, sort_keys=True),
                    correlation_metadata_json="{}",
                    created_at=utc(created_at),
                    updated_at=utc(created_at),
                )
                session.add(job)
                session.flush()
            occurrence = f"xnys:{execution_session.isoformat()}"
            run_id = hashlib.sha256(f"{job_id}|{occurrence}".encode()).hexdigest()
            if session.get(JobRun, run_id) is None:
                session.add(
                    JobRun(
                        id=run_id,
                        scheduled_job_id=job_id,
                        occurrence_key=occurrence,
                        scheduled_for=utc(execution_time),
                        status=RunStatus.PENDING,
                        attempt_count=0,
                        fencing_token=0,
                        config_snapshot_json=SchedulerService._snapshot(job),
                        correlation_id=run_id,
                        deployment_id=deployment_id,
                        created_at=utc(created_at),
                    )
                )
        return run_id

    def page(self, model: type[Any], limit: int = 50, offset: int = 0) -> list[Any]:
        order_column = model.created_at if hasattr(model, "created_at") else model.last_heartbeat_at
        with Session(self.engine) as session:
            rows = list(
                session.scalars(
                    select(model).order_by(order_column.desc()).limit(limit).offset(offset)
                )
            )
            for row in rows:
                session.expunge(row)
            return rows


class SchedulerService:
    def __init__(self, repository: AutomationRepository) -> None:
        self.repository = repository

    def tick(self, now: datetime | None = None, limit: int = 100) -> list[str]:
        now = utc(now or datetime.now(UTC))
        made: list[str] = []
        with Session(self.repository.engine) as session:
            query = (
                select(ScheduledJob)
                .where(ScheduledJob.enabled.is_(True), ScheduledJob.next_run_at <= now)
                .order_by(ScheduledJob.next_run_at, ScheduledJob.id)
                .limit(limit)
            )
            if session.bind and session.bind.dialect.name == "postgresql":
                query = query.with_for_update(skip_locked=True)
            for job in session.scalars(query):
                scheduled_for = utc(job.next_run_at)
                too_old = now - scheduled_for > timedelta(seconds=job.misfire_grace_seconds)
                if not (too_old and job.misfire_policy == MisfirePolicy.SKIP_IF_TOO_OLD):
                    occurrence = f"scheduled:{scheduled_for.isoformat()}"
                    run_id = hashlib.sha256(f"{job.id}|{occurrence}".encode()).hexdigest()
                    run = JobRun(
                        id=run_id,
                        scheduled_job_id=job.id,
                        occurrence_key=occurrence,
                        scheduled_for=scheduled_for,
                        status=RunStatus.PENDING,
                        attempt_count=0,
                        fencing_token=0,
                        config_snapshot_json=self._snapshot(job),
                        correlation_id=run_id,
                        created_at=now,
                    )
                    try:
                        # Savepoint zachová zámek i změny schedule, pokud již occurrence
                        # vložila jiná transakce a databáze ohlásí konflikt.
                        with session.begin_nested():
                            session.add(run)
                            session.flush()
                        made.append(run_id)
                    except IntegrityError:
                        # Vnější transakce zůstává použitelná a schedule se posune níže.
                        pass
                job.last_run_at = scheduled_for
                following = next_occurrence(job, scheduled_for)
                while following <= now:
                    following = next_occurrence(job, following)
                job.next_run_at = following
                job.updated_at = now
            session.commit()
        return made

    def run_now(self, job_id: str, idempotency_key: str, now: datetime | None = None) -> str:
        if not idempotency_key or len(idempotency_key) > 128:
            raise ValueError("Neplatný idempotency key")
        now = utc(now or datetime.now(UTC))
        occurrence = f"manual:{idempotency_key}"
        run_id = hashlib.sha256(f"{job_id}|{occurrence}".encode()).hexdigest()
        with Session(self.repository.engine) as session:
            job = session.get(ScheduledJob, job_id)
            if job is None:
                raise KeyError(job_id)
            if not job.enabled:
                raise ValueError("Zakázaný job nelze spustit ručně")
            existing = session.get(JobRun, run_id)
            if existing:
                return existing.id
            session.add(
                JobRun(
                    id=run_id,
                    scheduled_job_id=job.id,
                    occurrence_key=occurrence,
                    scheduled_for=now,
                    status=RunStatus.PENDING,
                    attempt_count=0,
                    fencing_token=0,
                    config_snapshot_json=self._snapshot(job),
                    correlation_id=run_id,
                    created_at=now,
                )
            )
            try:
                session.commit()
            except IntegrityError:
                # Souběžný request mohl vložit stejnou deterministickou identitu.
                session.rollback()
                if session.get(JobRun, run_id) is None:
                    raise
        return run_id

    @staticmethod
    def _snapshot(job: ScheduledJob) -> str:
        return json.dumps(
            {
                "snapshot_version": 1,
                "identity": {
                    "account_id": job.account_id,
                    "job_type": job.job_type,
                    "strategy_id": job.strategy_id,
                },
                "config": json.loads(job.config_json),
            },
            sort_keys=True,
        )


class LeaseLost(RuntimeError):
    pass


class PermanentJobError(RuntimeError):
    pass


class TransientJobError(RuntimeError):
    pass


class JobExecutor:
    def __init__(
        self,
        repository: AutomationRepository,
        *,
        provider_factory: Callable[[tuple[Any, ...]], Any] | None = None,
        provider_metadata: Any | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        from quantlab.phase4 import Phase4Repository

        phase4 = Phase4Repository(
            repository.engine.url.render_as_string(hide_password=False),
            bootstrap_test_schema=False,
        )
        self.trading = TradingCycleService(phase4)
        self.reconciliation = ReconciliationService(phase4)
        self.repository = repository
        self.provider_factory = provider_factory
        self.provider_metadata = provider_metadata
        self.clock = clock or (lambda: datetime.now(UTC))

    @staticmethod
    def _intent_content(row: PreOpenExecutionIntentRecord) -> dict[str, str | list[str]]:
        def decimal_value(value: Decimal) -> str:
            return format(Decimal(value).quantize(Decimal("0.00000001")), "f")

        return {
            "deployment_id": row.deployment_id,
            "account_id": row.account_id,
            "strategy_id": row.strategy_id,
            "instrument_id": row.instrument_id,
            "side": row.side,
            "quantity": decimal_value(row.quantity),
            "order_type": row.order_type,
            "execution_session": row.execution_session.isoformat(),
            "intended_execution_open": utc(row.intended_execution_open).isoformat(),
            "decision_time": utc(row.decision_time).isoformat(),
            "sizing_reference_price": decimal_value(row.sizing_reference_price),
            "sizing_reference_known_at": utc(row.sizing_reference_known_at).isoformat(),
            "snapshot_id": row.snapshot_id,
            "universe_id": row.universe_id,
            "signal_observation_ids": json.loads(row.signal_observation_ids_json),
            "evidence": row.evidence_json,
        }

    @classmethod
    def _intent_hash(cls, row: PreOpenExecutionIntentRecord) -> str:
        canonical = json.dumps(cls._intent_content(row), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    @staticmethod
    def _snapshot_header(session: Session, snapshot_id: str) -> DatasetSnapshotRecord | None:
        return session.get(
            DatasetSnapshotRecord,
            snapshot_id,
            options=[
                load_only(
                    DatasetSnapshotRecord.snapshot_id,
                    DatasetSnapshotRecord.start_at,
                    DatasetSnapshotRecord.status,
                    raiseload=True,
                )
            ],
        )

    @classmethod
    def _write_preopen_rows(
        cls, session: Session, rows: Iterable[PreOpenExecutionIntentRecord]
    ) -> tuple[str, ...]:
        """Flush one evidence-bearing intent at a time in the caller's transaction."""
        intent_ids: list[str] = []
        for row in rows:
            existing = session.get(PreOpenExecutionIntentRecord, row.intent_id)
            if existing is not None:
                if (
                    existing.integrity_hash != row.integrity_hash
                    or cls._intent_hash(existing) != existing.integrity_hash
                ):
                    raise PermanentJobError("PREOPEN_EXECUTION_INTENT_CONFLICT")
                session.expunge(existing)
            else:
                session.add(row)
                session.flush()
                session.expunge(row)
            intent_ids.append(row.intent_id)
        return tuple(intent_ids)

    def _require_preopen(self, execution_open: datetime) -> None:
        if utc(self.clock()) >= execution_open:
            raise PermanentJobError("PREOPEN_EXECUTION_INTENT_CREATED_TOO_LATE")

    def _commit_preopen_rows(
        self, rows: Iterable[PreOpenExecutionIntentRecord], execution_open: datetime
    ) -> tuple[str, ...]:
        # The causal cutoff predates provider I/O and is not a wall-clock deadline check.
        with Session(self.trading.repository.engine) as session, session.begin():
            self._require_preopen(execution_open)
            ids = self._write_preopen_rows(session, rows)
            # A slow flush must roll back the entire batch before it can be scheduled.
            self._require_preopen(execution_open)
            return ids

    @staticmethod
    def _preopen_prices(
        history: dict[str, tuple[Observation, ...]],
        actions: tuple[CorporateAction, ...],
        cutoff: datetime,
    ) -> dict[str, tuple[Decimal, ...]]:
        from quantlab.market_data import causal_adjusted_close

        prices: dict[str, tuple[Decimal, ...]] = {}
        for instrument, values in history.items():
            adjusted = causal_adjusted_close(values, actions, cutoff)
            prices[instrument] = tuple(adjusted[item.session_date] for item in values)
        return prices

    @classmethod
    def _verified_preopen_rows(
        cls,
        session: Session,
        deployment_id: str,
        account_id: str,
        execution_session: date,
        execution_open: datetime,
    ) -> list[_VerifiedPreOpenFields] | None:
        """Verify all evidence before execution, retaining only compact order fields."""
        query = (
            select(PreOpenExecutionIntentRecord)
            .where(
                PreOpenExecutionIntentRecord.deployment_id == deployment_id,
                PreOpenExecutionIntentRecord.execution_session == execution_session,
            )
            .execution_options(yield_per=1)
        )
        verified: list[_VerifiedPreOpenFields] = []
        with closing(session.scalars(query)) as rows:
            for row in rows:
                if (
                    row.account_id != account_id
                    or row.strategy_id != f"phase6:{deployment_id}"
                    or utc(row.intended_execution_open) != execution_open
                    or utc(row.created_at) >= execution_open
                    or utc(row.decision_time) >= execution_open
                    or utc(row.sizing_reference_known_at) > utc(row.decision_time)
                    or row.quantity <= 0
                    or row.side not in {"BUY", "SELL"}
                    or cls._intent_hash(row) != row.integrity_hash
                ):
                    return None
                verified.append(
                    _VerifiedPreOpenFields(
                        row.instrument_id,
                        row.side,
                        row.quantity,
                        row.decision_time,
                        row.intent_id,
                        row.order_type,
                    )
                )
                session.expunge(row)
        return verified

    def _persist_preopen_intents(
        self,
        *,
        deployment: Any,
        snapshot: Any,
        eligible_ids: set[str],
        execution_instrument_ids: tuple[str, ...],
        signal_session: date,
        signal_close: datetime,
        execution_session: date,
        execution_open: datetime,
        created_at: datetime,
    ) -> tuple[str, ...]:
        """Vytvoří side/quantity výhradně z causal adjusted signal close."""
        from quantlab.market_data import CorporateAction, CorporateActionKind
        from quantlab.market_data_service import _database_utc
        from quantlab.multi_asset import STRATEGY_REGISTRY, StrategyContext
        from quantlab.persistence import CorporateActionRecord, ExperimentRecord
        from quantlab.phase4 import PaperAccountRecord, PositionRecord
        from quantlab.phase6_runtime import DeploymentService, ValidatedCurrentDataAccessor

        if created_at >= execution_open:
            raise PermanentJobError("PREOPEN_EXECUTION_INTENT_CREATED_TOO_LATE")
        with Session(self.trading.repository.engine) as session:
            experiment = session.get(ExperimentRecord, deployment.experiment_id)
            if experiment is None:
                raise PermanentJobError("Deployment experiment neexistuje")
            # Keep a strong reference in this session while validate_experiment
            # reads the same snapshot by identity. Its manifest can be very large.
            header = (
                self._snapshot_header(session, experiment.snapshot_id)
                if experiment.snapshot_id
                else None
            )
            _, _, selected = DeploymentService.validate_experiment(session, experiment)
            del header
            strategy_type = STRATEGY_REGISTRY.get(deployment.strategy_name)
            if strategy_type is None:
                raise PermanentJobError("Deployment strategy není allowlisted")
            strategy = strategy_type(**selected)
            account = session.get(PaperAccountRecord, deployment.paper_account_id)
            if account is None:
                raise PermanentJobError("Paper account neexistuje")
            positions = {
                row.instrument_id: row.quantity
                for row in session.scalars(
                    select(PositionRecord).where(PositionRecord.account_id == account.id)
                )
            }
            pending: dict[str, Decimal] = {}
            for order in self.trading.broker.get_open_orders(account.id):
                signed = (
                    order.remaining_quantity if order.side == "BUY" else -order.remaining_quantity
                )
                pending[order.instrument_id] = pending.get(order.instrument_id, Decimal(0)) + signed
            actions = tuple(
                session.scalars(
                    select(CorporateActionRecord).where(
                        CorporateActionRecord.instrument_id.in_(execution_instrument_ids),
                        CorporateActionRecord.known_at <= created_at,
                        CorporateActionRecord.effective_at <= execution_open,
                    )
                )
            )
        accessor = ValidatedCurrentDataAccessor(lambda: Session(self.trading.repository.engine))
        history = accessor.history(
            execution_instrument_ids,
            created_at,
            strategy.required_lookback,
            before_session=execution_session,
            known_at=created_at,
        )
        domain_actions = tuple(
            CorporateAction(
                item.action_id,
                item.instrument_id,
                CorporateActionKind(item.kind),
                _database_utc(item.effective_at),
                _database_utc(item.known_at),
                Decimal(item.value) if item.value is not None else None,
                item.new_symbol,
            )
            for item in actions
        )
        prices = self._preopen_prices(history, domain_actions, created_at)
        target = strategy.generate_targets(
            StrategyContext(
                created_at,
                {key: value for key, value in history.items() if key in eligible_ids},
                tuple(sorted(eligible_ids)),
                {key: value for key, value in prices.items() if key in eligible_ids},
            )
        )
        weights = {instrument: Decimal("0") for instrument in positions}
        weights.update(dict(target.weights))
        observation_ids_json = json.dumps(
            sorted(item.observation_id for values in history.values() for item in values)
        )
        reference_known_at = max(
            utc(item.observed_at) for values in history.values() for item in values
        )
        if reference_known_at > created_at:
            raise PermanentJobError("PREOPEN_EXECUTION_INTENT_NON_CAUSAL_REFERENCE")
        marked_equity = mark_preopen_equity(
            account.cash,
            positions,
            {instrument: values[-1] for instrument, values in prices.items()},
        )
        split_ratios: dict[str, Decimal] = {}
        for action in domain_actions:
            if (
                action.kind is CorporateActionKind.SPLIT
                and signal_close < action.effective_at <= execution_open
            ):
                ratio = action.value or Decimal(0)
                if ratio <= 0:
                    raise PermanentJobError("PREOPEN_EXECUTION_INTENT_INVALID_SPLIT_RATIO")
                split_ratios[action.instrument_id] = (
                    split_ratios.get(action.instrument_id, Decimal(1)) * ratio
                )

        def intents() -> Iterator[PreOpenExecutionIntentRecord]:
            strategy_id = f"phase6:{deployment.deployment_id}"
            for instrument, weight in sorted(weights.items()):
                signal_reference = prices.get(instrument, ())[-1]
                split_ratio = split_ratios.get(instrument, Decimal(1))
                if split_ratio != 1 and pending.get(instrument, Decimal(0)) != 0:
                    raise PermanentJobError("PREOPEN_EXECUTION_INTENT_SPLIT_WITH_PENDING_ORDER")
                execution_unit_reference, delta = preopen_execution_delta(
                    marked_equity=marked_equity,
                    weight=weight,
                    signal_reference=signal_reference,
                    split_ratio=split_ratio,
                    position=positions.get(instrument, Decimal(0)),
                    pending=pending.get(instrument, Decimal(0)),
                )
                if delta == 0:
                    continue
                logical = f"{deployment.deployment_id}|{execution_session.isoformat()}|{instrument}"
                intent_id = hashlib.sha256(logical.encode()).hexdigest()
                row = PreOpenExecutionIntentRecord(
                    intent_id=intent_id,
                    deployment_id=deployment.deployment_id,
                    account_id=account.id,
                    strategy_id=strategy_id,
                    instrument_id=instrument,
                    side="BUY" if delta > 0 else "SELL",
                    quantity=abs(delta),
                    order_type="MARKET",
                    execution_session=execution_session,
                    intended_execution_open=execution_open,
                    decision_time=created_at,
                    created_at=created_at,
                    sizing_reference_price=execution_unit_reference,
                    sizing_reference_known_at=reference_known_at,
                    snapshot_id=snapshot.snapshot_id,
                    universe_id=deployment.universe_id,
                    signal_observation_ids_json=observation_ids_json,
                    evidence_json=json.dumps(
                        {
                            "method": "equity_weight_over_causal_adjusted_close",
                            "target_weight": str(weight),
                            "marked_equity": str(marked_equity),
                            "signal_time": signal_close.isoformat(),
                            "signal_reference_price": str(signal_reference),
                            "execution_unit_split_ratio": str(split_ratio),
                        },
                        sort_keys=True,
                    ),
                    integrity_hash="",
                )
                row.integrity_hash = self._intent_hash(row)
                yield row

        return self._commit_preopen_rows(intents(), execution_open)

    def __call__(self, job: ScheduledJob, run: JobRun) -> dict[str, str | None]:
        snapshot = json.loads(run.config_snapshot_json)
        if not isinstance(snapshot, dict) or snapshot.get("snapshot_version") != 1:
            raise PermanentJobError("JobRun používá nepodporovaný legacy snapshot")
        identity = snapshot.get("identity")
        payload = snapshot.get("config")
        if not isinstance(identity, dict) or not isinstance(payload, dict):
            raise PermanentJobError("JobRun obsahuje neplatný immutable snapshot")
        account_id = identity.get("account_id")
        job_type = identity.get("job_type")
        strategy_id = identity.get("strategy_id")
        if (
            not isinstance(account_id, str)
            or not isinstance(job_type, str)
            or (strategy_id is not None and not isinstance(strategy_id, str))
        ):
            raise PermanentJobError("JobRun obsahuje neplatnou execution identitu")
        validate_payload(payload)
        if job_type == JobType.SYNC_MARKET_IDENTITIES:
            if payload or strategy_id is not None:
                raise PermanentJobError("Adresář identit nepřijímá vlastní konfiguraci")
            from quantlab.asset_directory import AssetDirectoryService, fetch_assets
            from quantlab.config import get_settings

            body = fetch_assets(get_settings())
            AssetDirectoryService(lambda: Session(self.repository.engine)).sync(
                body,
                actor="scheduled-worker",
                reason=f"Denní adresář: {run.id}",
                received_at=self.clock(),
            )
            return {"outcome": "MARKET_IDENTITIES_RECEIVED", "trading_cycle_id": None}
        if job_type == JobType.SYNC_MARKET_PRICE_TASK:
            if payload or strategy_id is not None:
                raise PermanentJobError("Datová fronta nepřijímá vlastní konfiguraci")
            from quantlab.config import get_settings
            from quantlab.resource_guard import ResourcePressure, require_capacity

            resource_settings = get_settings()
            try:
                require_capacity(
                    host_min_mib=resource_settings.market_job_min_available_mb,
                    cgroup_min_mib=resource_settings.market_job_min_cgroup_headroom_mb,
                    purpose="MARKET",
                )
            except ResourcePressure as exc:
                raise TransientJobError(str(exc)) from exc
            try:
                completed = subprocess.run(  # noqa: S603
                    [sys.executable, "-m", "quantlab.market_task_worker"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=540,
                )
            except subprocess.TimeoutExpired as exc:
                raise TransientJobError("MARKET_TASK_PROCESS_TIMEOUT") from exc
            if completed.returncode != 0:
                detail = completed.stderr.strip().splitlines()
                reason = detail[-1][:500] if detail else "child process failed"
                raise TransientJobError(f"MARKET_TASK_PROCESS_FAILED: {reason}")
            try:
                result = json.loads(completed.stdout)
            except json.JSONDecodeError as exc:
                raise TransientJobError("MARKET_TASK_PROCESS_INVALID_RESULT") from exc
            if (
                not isinstance(result, dict)
                or set(result) != {"outcome", "trading_cycle_id"}
                or not isinstance(result["outcome"], str)
                or result["trading_cycle_id"] is not None
            ):
                raise TransientJobError("MARKET_TASK_PROCESS_INVALID_RESULT")
            if result["outcome"] == "NO_PENDING_MARKET_DATA":
                from quantlab.market_pipeline import MarketTask

                with Session(self.repository.engine) as session, session.begin():
                    scheduled = session.scalar(
                        select(ScheduledJob).where(ScheduledJob.id == job.id).with_for_update()
                    )
                    pending = session.scalar(
                        select(func.count())
                        .select_from(MarketTask)
                        .where(MarketTask.state.in_(("PENDING", "RETRY", "RUNNING")))
                    )
                    if scheduled is not None and not pending:
                        scheduled.enabled = False
                        scheduled.updated_at = self.clock()
            return {"outcome": result["outcome"], "trading_cycle_id": None}
        if job_type == JobType.SYNC_MARKET_CATALOG:
            if payload or strategy_id is not None:
                raise PermanentJobError("Katalog nepřijímá vlastní konfiguraci")
            from quantlab.market_catalog import MarketCatalogService

            MarketCatalogService(lambda: Session(self.repository.engine)).sync(
                actor="scheduled-worker",
                reason=f"Pravidelná aktualizace: {run.id}",
                clock=self.clock,
            )
            return {
                "trading_cycle_id": None,
                "reconciliation_id": None,
                "outcome": "CATALOG_RECEIVED",
            }
        if job_type == JobType.MONITOR_PAPER_DEPLOYMENT:
            monitoring_id = payload.get("monitoring_id")
            if not isinstance(monitoring_id, str) or not monitoring_id:
                raise PermanentJobError("Monitoring job nemá platné monitoring_id")
            from quantlab.phase6_runtime import ValidatedCurrentDataAccessor
            from quantlab.phase7 import (
                PaperPerformanceEvaluationService,
                PaperPerformanceService,
            )

            def sessions() -> Session:
                return Session(self.trading.repository.engine)

            performance = PaperPerformanceService(sessions, ValidatedCurrentDataAccessor(sessions))
            # Ledger účtu není historicky rekonstruovatelný. Opožděný job proto musí
            # ocenit skutečný stav v čase execution, nikdy jej backdatovat na occurrence.
            execution_time = datetime.now(UTC)
            snapshot = performance.capture(monitoring_id, execution_time)
            evaluation = PaperPerformanceEvaluationService(sessions).evaluate(
                monitoring_id, snapshot.snapshot_id, execution_time
            )
            return {
                "trading_cycle_id": None,
                "reconciliation_id": None,
                "outcome": evaluation.verdict,
            }
        if job_type == JobType.RUN_PAPER_DEPLOYMENT:
            return self._run_paper_deployment(account_id, payload, run)
        if job_type == JobType.PREPARE_PAPER_SESSION:
            return self._prepare_paper_session(account_id, payload)
        connection = self.trading.repository.engine.connect()
        advisory_lock_acquired = False
        try:
            if connection.dialect.name == "postgresql":
                connection.execute(select(func.pg_advisory_lock(func.hashtext(account_id))))
                advisory_lock_acquired = True
            if job_type == JobType.RUN_RECONCILIATION:
                result = self.reconciliation.reconcile(account_id)
                return {
                    "reconciliation_id": result.id,
                    "outcome": result.status,
                    "trading_cycle_id": None,
                }
            if job_type == JobType.RUN_PAPER_CYCLE:
                raise PermanentJobError(
                    "RUN_PAPER_CYCLE je legacy demo contract a production worker jej nespouští"
                )
            raise PermanentJobError("Neznámý job type")
        finally:
            if advisory_lock_acquired:
                connection.execute(select(func.pg_advisory_unlock(func.hashtext(account_id))))
            connection.close()

    def _prepare_paper_session(
        self, account_id: str, payload: dict[str, Any]
    ) -> dict[str, str | None]:
        """Obnoví PIT scope po close a připraví pouze next-session execution occurrence."""
        from quantlab.market_data import (
            AssetType,
            DatasetInvalid,
            Instrument,
            ProviderError,
            StooqProvider,
            XNYSCalendar,
        )
        from quantlab.market_data_service import PersistentMarketDataService
        from quantlab.persistence import (
            InstrumentRecord,
            MarketDataIngestionRecord,
            MarketObservationRecord,
            StrategyDeploymentRecord,
            UniverseMembershipRecord,
        )
        from quantlab.phase4 import PositionRecord
        from quantlab.phase7 import PaperMonitoringRunRecord

        if set(payload) != {"deployment_id"} or not isinstance(payload["deployment_id"], str):
            raise PermanentJobError("PREPARE_PAPER_SESSION přijímá pouze deployment_id")
        deployment_id = payload["deployment_id"]
        now = utc(self.clock())
        calendar = XNYSCalendar()
        signal_session = calendar.latest_completed_session(now)
        signal_close = calendar.session_close(signal_session)
        execution_session = calendar.next_session(signal_session)
        execution_open = calendar.session_open(execution_session)
        execution_cutoff = calendar.executable_open_cutoff(execution_session)

        def sessions() -> Session:
            return Session(self.trading.repository.engine)

        with sessions() as session:
            deployment = session.get(StrategyDeploymentRecord, deployment_id)
            if deployment is None or deployment.status != "APPROVED":
                raise PermanentJobError("Orchestrace vyžaduje APPROVED deployment")
            if deployment.paper_account_id != account_id:
                raise PermanentJobError("Orchestration account neodpovídá deployment lineage")
            snapshot = self._snapshot_header(session, deployment.snapshot_id)
            if snapshot is None:
                raise PermanentJobError("Deployment snapshot neexistuje")
            monitoring = session.scalar(
                select(PaperMonitoringRunRecord).where(
                    PaperMonitoringRunRecord.deployment_id == deployment_id,
                    PaperMonitoringRunRecord.state == "ACTIVE",
                )
            )
            if monitoring is None:
                return {
                    "deployment_id": deployment_id,
                    "trading_cycle_id": None,
                    "reconciliation_id": None,
                    "outcome": "BLOCKED_BY_LIFECYCLE",
                    "no_action_reason": "MONITORING_NOT_ACTIVE",
                }
            eligible_ids = set(
                session.scalars(
                    select(UniverseMembershipRecord.instrument_id).where(
                        UniverseMembershipRecord.universe_id == deployment.universe_id,
                        UniverseMembershipRecord.known_at <= signal_close,
                        UniverseMembershipRecord.valid_from <= signal_close,
                        or_(
                            UniverseMembershipRecord.valid_to.is_(None),
                            UniverseMembershipRecord.valid_to > signal_close,
                        ),
                    )
                )
            )
            held_ids = set(
                session.scalars(
                    select(PositionRecord.instrument_id).where(
                        PositionRecord.account_id == account_id,
                        PositionRecord.quantity > 0,
                    )
                )
            )
            instrument_ids = tuple(sorted(eligible_ids | held_ids))
            rows = (
                tuple(
                    session.scalars(
                        select(InstrumentRecord).where(
                            InstrumentRecord.instrument_id.in_(instrument_ids)
                        )
                    )
                )
                if instrument_ids
                else ()
            )
        if not rows or len(rows) != len(instrument_ids):
            raise PermanentJobError("PIT universe scope je prázdný nebo nekonzistentní")
        # Intent smí vzniknout pouze před open; pozdní PREPARE jej nesmí backdatovat.
        if now >= execution_open:
            return {
                "deployment_id": deployment_id,
                "monitoring_id": monitoring.monitoring_id,
                "trading_cycle_id": None,
                "reconciliation_id": None,
                "outcome": "NO_ACTION",
                "no_action_reason": PREOPEN_EXECUTION_INTENT_BLOCK,
            }
        scoped_instruments = tuple(
            Instrument(
                row.instrument_id,
                row.symbol,
                row.exchange,
                row.calendar,
                row.currency,
                AssetType(row.asset_type),
                row.active_from.date(),
                row.active_to.date() if row.active_to else None,
                utc(row.created_at),
            )
            for row in sorted(rows, key=lambda item: item.instrument_id)
        )
        provider = (
            self.provider_factory(scoped_instruments) if self.provider_factory else StooqProvider()
        )
        ingestions: list[str] = []
        action_evidence: list[str] = []
        for instrument in scoped_instruments:
            if instrument.asset_type == AssetType.EQUITY:
                try:
                    action_evidence.append(
                        PersistentMarketDataService(
                            sessions, calendar, clock=lambda: now
                        ).verify_corporate_action_readiness(
                            provider,
                            instrument,
                            snapshot.start_at.date(),
                            execution_session,
                            now,
                        )
                    )
                except DatasetInvalid as exc:
                    return {
                        "deployment_id": deployment_id,
                        "monitoring_id": monitoring.monitoring_id,
                        "trading_cycle_id": None,
                        "reconciliation_id": None,
                        "outcome": "NOT_READY",
                        "no_action_reason": str(exc),
                        "corporate_action_evidence_ids": ",".join(action_evidence),
                    }
                except ProviderError as exc:
                    raise TransientJobError("CORPORATE_ACTIONS_UNAVAILABLE") from exc
            if instrument.instrument_id in eligible_ids:
                with sessions() as session:
                    signal_ready = session.scalar(
                        select(func.count())
                        .select_from(MarketObservationRecord)
                        .join(MarketDataIngestionRecord)
                        .where(
                            MarketObservationRecord.instrument_id == instrument.instrument_id,
                            MarketObservationRecord.session_date
                            == datetime.combine(signal_session, time(), UTC),
                            MarketObservationRecord.timeframe == "1d",
                            MarketObservationRecord.observed_at <= now,
                            MarketDataIngestionRecord.status == "SUCCEEDED",
                        )
                    )
                if not signal_ready:
                    try:
                        result = PersistentMarketDataService(sessions, calendar).ingest(
                            provider, instrument, signal_session, signal_session, now
                        )
                    except ProviderError as exc:
                        raise TransientJobError(str(exc)) from exc
                    ingestions.append(result.ingestion_id)
                    if result.status != "SUCCEEDED":
                        raise TransientJobError(result.error or "Market-data refresh selhal")
                with sessions() as session:
                    signal_ready = session.scalar(
                        select(func.count())
                        .select_from(MarketObservationRecord)
                        .join(MarketDataIngestionRecord)
                        .where(
                            MarketObservationRecord.instrument_id == instrument.instrument_id,
                            MarketObservationRecord.session_date
                            == datetime.combine(signal_session, time(), UTC),
                            MarketObservationRecord.timeframe == "1d",
                            MarketObservationRecord.observed_at <= now,
                            MarketDataIngestionRecord.status == "SUCCEEDED",
                        )
                    )
                if not signal_ready:
                    raise TransientJobError(
                        "STALE_DATA: provider nevrátil completed signal session"
                    )
            if now < execution_open:
                continue
            if now >= execution_cutoff:
                continue
            open_result = PersistentMarketDataService(
                sessions, calendar, clock=lambda: utc(self.clock())
            ).ingest_open(provider, instrument, execution_session, now)
            ingestions.append(open_result.ingestion_id)
            if open_result.status != "SUCCEEDED":
                raise TransientJobError(open_result.error or "Raw executable open refresh selhal")
            with sessions() as session:
                open_ready = session.scalar(
                    select(func.count())
                    .select_from(MarketObservationRecord)
                    .join(MarketDataIngestionRecord)
                    .where(
                        MarketObservationRecord.instrument_id == instrument.instrument_id,
                        MarketObservationRecord.session_date
                        == datetime.combine(execution_session, time(), UTC),
                        MarketObservationRecord.timeframe == "open",
                        MarketObservationRecord.timestamp == execution_open,
                        MarketObservationRecord.observed_at < execution_cutoff,
                        MarketDataIngestionRecord.status == "SUCCEEDED",
                    )
                )
            if not open_ready:
                raise TransientJobError("DATA_NOT_READY: provider nevrátil raw executable open")
        if now < execution_open:
            intent_ids = self._persist_preopen_intents(
                deployment=deployment,
                snapshot=snapshot,
                eligible_ids=eligible_ids,
                execution_instrument_ids=instrument_ids,
                signal_session=signal_session,
                signal_close=signal_close,
                execution_session=execution_session,
                execution_open=execution_open,
                created_at=now,
            )
            # A commit itself can cross the deadline. Never queue a late batch.
            if intent_ids:
                self._require_preopen(execution_open)
            run_id = (
                self.repository.materialize_execution_session(
                    deployment_id=deployment_id,
                    account_id=account_id,
                    execution_session=execution_session,
                    execution_time=execution_open,
                    created_at=now,
                )
                if intent_ids
                else None
            )
            return {
                "deployment_id": deployment_id,
                "monitoring_id": monitoring.monitoring_id,
                "trading_cycle_id": None,
                "reconciliation_id": None,
                "outcome": "INTENT_READY" if intent_ids else "NO_ACTION",
                "no_action_reason": None if intent_ids else "NO_TRADE_DELTA",
                "execution_run_id": run_id,
                "intent_ids": ",".join(intent_ids),
                "ingestion_ids": ",".join(ingestions),
                "corporate_action_evidence_ids": ",".join(action_evidence),
            }
        execution_now = utc(self.clock())
        if execution_now >= execution_cutoff:
            return {
                "deployment_id": deployment_id,
                "monitoring_id": monitoring.monitoring_id,
                "trading_cycle_id": None,
                "reconciliation_id": None,
                "outcome": "NO_ACTION",
                "no_action_reason": "MISSED_EXECUTION_OPEN",
                "ingestion_ids": ",".join(ingestions),
            }
        run_id = self.repository.materialize_execution_session(
            deployment_id=deployment_id,
            account_id=account_id,
            execution_session=execution_session,
            execution_time=execution_open,
            created_at=execution_now,
        )
        return {
            "deployment_id": deployment_id,
            "monitoring_id": monitoring.monitoring_id,
            "trading_cycle_id": None,
            "reconciliation_id": None,
            "outcome": "DATA_READY",
            "no_action_reason": None,
            "execution_run_id": run_id,
            "ingestion_ids": ",".join(ingestions),
            "corporate_action_evidence_ids": ",".join(action_evidence),
        }

    def _run_paper_deployment(
        self, account_id: str, payload: dict[str, Any], run: JobRun
    ) -> dict[str, str | None]:
        from quantlab.market_data import DatasetInvalid, StooqProvider
        from quantlab.persistence import StrategyDeploymentRecord
        from quantlab.phase4 import PositionRecord
        from quantlab.phase6_runtime import (
            Phase6PaperExecutionService,
            ValidatedCurrentDataAccessor,
            persisted_execution_open_scope,
        )
        from quantlab.phase7 import PaperMonitoringRunRecord

        if set(payload) != {"deployment_id"} or not isinstance(payload["deployment_id"], str):
            raise PermanentJobError("RUN_PAPER_DEPLOYMENT přijímá pouze deployment_id")
        deployment_id = payload["deployment_id"]
        execution_now = utc(self.clock())

        def sessions() -> Session:
            return Session(self.trading.repository.engine)

        with sessions() as session:
            deployment = session.get(StrategyDeploymentRecord, deployment_id)
            if deployment is None:
                raise PermanentJobError("Deployment neexistuje")
            if deployment.status != "APPROVED":
                raise PermanentJobError("Paper execution vyžaduje APPROVED deployment")
            if deployment.paper_account_id != account_id:
                raise PermanentJobError("Job account neodpovídá deployment lineage")
            monitoring_runs = list(
                session.scalars(
                    select(PaperMonitoringRunRecord)
                    .where(PaperMonitoringRunRecord.deployment_id == deployment_id)
                    .order_by(PaperMonitoringRunRecord.started_at.desc())
                )
            )
            open_monitoring = [
                item for item in monitoring_runs if item.state in {"ACTIVE", "PAUSED", "SUSPENDED"}
            ]
            if len(open_monitoring) != 1:
                if monitoring_runs and monitoring_runs[0].state == "RETIRED":
                    return {
                        "deployment_id": deployment_id,
                        "monitoring_id": monitoring_runs[0].monitoring_id,
                        "trading_cycle_id": None,
                        "reconciliation_id": None,
                        "outcome": "BLOCKED_BY_LIFECYCLE",
                        "no_action_reason": "MONITORING_RETIRED",
                    }
                raise PermanentJobError("Paper execution vyžaduje právě jeden monitoring context")
            monitoring = open_monitoring[0]
            if monitoring.state != "ACTIVE":
                return {
                    "deployment_id": deployment_id,
                    "monitoring_id": monitoring.monitoring_id,
                    "trading_cycle_id": None,
                    "reconciliation_id": None,
                    "outcome": "BLOCKED_BY_LIFECYCLE",
                    "no_action_reason": f"MONITORING_{monitoring.state}",
                }
        persisted_intents = None
        if run.occurrence_key.startswith("xnys:"):
            from quantlab.domain import OrderIntent, OrderType, Side
            from quantlab.market_data import AssetType, Instrument, XNYSCalendar
            from quantlab.market_data_service import PersistentMarketDataService
            from quantlab.persistence import InstrumentRecord

            try:
                execution_session = date.fromisoformat(run.occurrence_key.removeprefix("xnys:"))
            except ValueError as exc:
                raise PermanentJobError(PREOPEN_EXECUTION_INTENT_INVALID) from exc
            execution_open = XNYSCalendar().session_open(execution_session)
            with sessions() as session:
                rows = self._verified_preopen_rows(
                    session, deployment_id, account_id, execution_session, execution_open
                )
            if rows is None:
                return {
                    "deployment_id": deployment_id,
                    "monitoring_id": monitoring.monitoring_id,
                    "trading_cycle_id": None,
                    "reconciliation_id": None,
                    "outcome": "NO_ACTION",
                    "no_action_reason": PREOPEN_EXECUTION_INTENT_INVALID,
                }
            if not rows:
                return {
                    "deployment_id": deployment_id,
                    "monitoring_id": monitoring.monitoring_id,
                    "trading_cycle_id": None,
                    "reconciliation_id": None,
                    "outcome": "NO_ACTION",
                    "no_action_reason": PREOPEN_EXECUTION_INTENT_BLOCK,
                }
            calendar = XNYSCalendar()
            if not calendar.is_executable_open_time(execution_session, execution_now):
                reason = (
                    "EXECUTION_SESSION_NOT_OPEN"
                    if execution_now < execution_open
                    else "MISSED_EXECUTION_OPEN"
                )
                return {
                    "deployment_id": deployment_id,
                    "monitoring_id": monitoring.monitoring_id,
                    "trading_cycle_id": None,
                    "reconciliation_id": None,
                    "outcome": "NO_ACTION",
                    "no_action_reason": reason,
                }
            with sessions() as session:
                held_instruments = set(
                    session.scalars(
                        select(PositionRecord.instrument_id).where(
                            PositionRecord.account_id == account_id,
                            PositionRecord.quantity > 0,
                        )
                    )
                )
                required_open_instruments = set(
                    persisted_execution_open_scope(
                        {row.instrument_id for row in rows}, held_instruments
                    )
                )
                instrument_rows = tuple(
                    session.scalars(
                        select(InstrumentRecord).where(
                            InstrumentRecord.instrument_id.in_(required_open_instruments)
                        )
                    )
                )
            if {item.instrument_id for item in instrument_rows} != required_open_instruments:
                raise PermanentJobError(PREOPEN_EXECUTION_INTENT_INVALID)
            scoped_instruments = tuple(
                Instrument(
                    item.instrument_id,
                    item.symbol,
                    item.exchange,
                    item.calendar,
                    item.currency,
                    AssetType(item.asset_type),
                    item.active_from.date(),
                    item.active_to.date() if item.active_to else None,
                    utc(item.created_at),
                )
                for item in instrument_rows
            )
            provider = (
                self.provider_factory(scoped_instruments)
                if self.provider_factory
                else StooqProvider()
            )
            for instrument in scoped_instruments:
                request_time = utc(self.clock())
                if not calendar.is_executable_open_time(execution_session, request_time):
                    return {
                        "deployment_id": deployment_id,
                        "monitoring_id": monitoring.monitoring_id,
                        "trading_cycle_id": None,
                        "reconciliation_id": None,
                        "outcome": "NO_ACTION",
                        "no_action_reason": "MISSED_EXECUTION_OPEN",
                    }
                try:
                    result = PersistentMarketDataService(
                        sessions, calendar, clock=lambda: utc(self.clock())
                    ).ingest_open(provider, instrument, execution_session, request_time)
                except DatasetInvalid as exc:
                    if "MISSED_EXECUTION_OPEN" not in str(exc):
                        raise
                    return {
                        "deployment_id": deployment_id,
                        "monitoring_id": monitoring.monitoring_id,
                        "trading_cycle_id": None,
                        "reconciliation_id": None,
                        "outcome": "NO_ACTION",
                        "no_action_reason": "MISSED_EXECUTION_OPEN",
                    }
                if result.status != "SUCCEEDED":
                    raise TransientJobError(result.error or "Raw executable open refresh selhal")
            execution_now = utc(self.clock())
            if not calendar.is_executable_open_time(execution_session, execution_now):
                return {
                    "deployment_id": deployment_id,
                    "monitoring_id": monitoring.monitoring_id,
                    "trading_cycle_id": None,
                    "reconciliation_id": None,
                    "outcome": "NO_ACTION",
                    "no_action_reason": "MISSED_EXECUTION_OPEN",
                }
            persisted_intents = tuple(
                OrderIntent(
                    row.instrument_id,
                    Side(row.side),
                    row.quantity,
                    utc(row.decision_time),
                    "persisted-preopen-target-delta",
                    row.intent_id,
                    OrderType(row.order_type),
                )
                for row in sorted(rows, key=lambda item: item.instrument_id)
            )
        metadata = self.provider_metadata or StooqProvider.metadata
        service = Phase6PaperExecutionService(
            sessions,
            ValidatedCurrentDataAccessor(sessions),
            self.trading,
            require_corporate_action_readiness=True,
            corporate_action_provider_identity=(
                metadata.persistent_name,
                metadata.version,
            ),
        )
        try:
            cycle_id = service.run(
                deployment_id,
                execution_now,
                execution_intent_time=run.scheduled_for
                if run.occurrence_key.startswith("xnys:")
                else None,
                persisted_intents=persisted_intents,
            )
        except DatasetInvalid as exc:
            message = str(exc)
            if (
                "executable session" in message
                or "Current data" in message
                or "observation" in message
            ):
                raise TransientJobError(message) from exc
            raise PermanentJobError(message) from exc
        with sessions() as session:
            persisted_monitoring = session.scalar(
                select(PaperMonitoringRunRecord).where(
                    PaperMonitoringRunRecord.deployment_id == deployment_id,
                    PaperMonitoringRunRecord.state == "ACTIVE",
                )
            )
            cycle = session.get(TradingCycleRecord, cycle_id)
            if persisted_monitoring is None or cycle is None:
                raise TransientJobError("Execution lineage po Phase 6 execution chybí")
            if cycle.account_id != account_id:
                raise PermanentJobError("Job account neodpovídá deployment lineage")
        return {
            "deployment_id": deployment_id,
            "monitoring_id": persisted_monitoring.monitoring_id,
            "trading_cycle_id": cycle_id,
            "reconciliation_id": None,
            "outcome": "EXECUTED",
            "no_action_reason": None,
        }


class WorkerService:
    def __init__(
        self,
        repository: AutomationRepository,
        settings: Settings,
        executor: Callable[[ScheduledJob, JobRun], dict[str, str | None]] | None = None,
        worker_id: str | None = None,
    ) -> None:
        self.repository = repository
        self.settings = settings
        self.executor = executor or JobExecutor(repository)
        self.worker_id = worker_id or (
            f"{settings.worker_id_prefix}:{socket.gethostname()}:{os.getpid()}:{uuid4()}"
        )
        self.stop_event = Event()

    def heartbeat(
        self,
        run_id: str | None = None,
        token: int | None = None,
        now: datetime | None = None,
        *,
        scheduler_ticked: bool = False,
    ) -> bool:
        now = utc(now or datetime.now(UTC))
        expires = now + timedelta(seconds=self.settings.worker_lease_timeout)
        with Session(self.repository.engine) as session:
            heartbeat = session.get(WorkerHeartbeat, self.worker_id)
            if heartbeat is None:
                heartbeat = WorkerHeartbeat(
                    worker_id=self.worker_id, started_at=now, last_heartbeat_at=now
                )
                session.add(heartbeat)
            heartbeat.last_heartbeat_at = now
            heartbeat.stopped_at = None
            if scheduler_ticked:
                heartbeat.scheduler_heartbeat_at = now
            heartbeat.active_run_id = run_id
            renewed = True
            if run_id and token is not None:
                result = session.execute(
                    update(JobRun)
                    .where(
                        JobRun.id == run_id,
                        JobRun.lease_owner == self.worker_id,
                        JobRun.fencing_token == token,
                        JobRun.status == RunStatus.RUNNING,
                        JobRun.lease_expires_at > now,
                    )
                    .values(lease_expires_at=expires)
                )
                renewed = isinstance(result, CursorResult) and result.rowcount == 1
                if not renewed:
                    # A displaced owner cannot advertise another attempt as active.
                    session.rollback()
                    return False
            session.commit()
            return renewed

    def claim(self, now: datetime | None = None) -> tuple[str, int] | None:
        if not self.settings.automation_enabled or self.stop_event.is_set():
            return None
        live_clock = now is None
        now = utc(now or datetime.now(UTC))
        with Session(self.repository.engine) as session:
            query = (
                select(JobRun)
                .where(
                    or_(
                        JobRun.scheduled_for <= now,
                        JobRun.occurrence_key.like("manual:%"),
                    ),
                    or_(
                        and_(
                            JobRun.status.in_([RunStatus.PENDING, RunStatus.RETRY_SCHEDULED]),
                            or_(JobRun.next_attempt_at.is_(None), JobRun.next_attempt_at <= now),
                        ),
                        and_(
                            JobRun.status.in_([RunStatus.CLAIMED, RunStatus.RUNNING]),
                            JobRun.lease_expires_at <= now,
                        ),
                    ),
                )
                .order_by(
                    case((JobRun.occurrence_key.like("xnys:%"), 0), else_=1),
                    JobRun.scheduled_for,
                    JobRun.created_at,
                    JobRun.id,
                )
                .limit(1)
            )
            if session.bind and session.bind.dialect.name == "postgresql":
                query = query.with_for_update(skip_locked=True)
            # SIGKILL bypasses fail(). Reclaim must enforce the same attempt
            # budget. Bound each poll even if many stale runs accumulated.
            for _ in range(8):
                run = session.scalar(query)
                if run is None:
                    return None
                if run.status not in {RunStatus.CLAIMED, RunStatus.RUNNING}:
                    # Includes a separately authorized manual retry.
                    break
                limit = session.scalar(
                    select(ScheduledJob.max_attempts).where(ScheduledJob.id == run.scheduled_job_id)
                )
                if limit is None:
                    raise RuntimeError("Automation job nebyl nalezen")
                exhausted = run.attempt_count >= limit
                superseded = session.scalar(
                    select(JobAttempt).where(
                        JobAttempt.job_run_id == run.id,
                        JobAttempt.attempt_number == run.attempt_count,
                        JobAttempt.status == AttemptStatus.RUNNING,
                    )
                )
                if superseded is not None:
                    superseded.status = AttemptStatus.LEASE_LOST
                    superseded.finished_at = now
                    superseded.error_type = "LEASE_LOST"
                    superseded.error_message = (
                        "Lease expiroval a limit pokusů je vyčerpán"
                        if exhausted
                        else "Lease expiroval a run převzal jiný worker"
                    )
                    superseded.retryable = not exhausted
                if not exhausted:
                    break
                # Preserve the original attempt and any durable side effects.
                # A stale owner may neither publish success nor renew this lease.
                run.status = RunStatus.DEAD_LETTER
                run.finished_at = now
                run.failure_reason = "LEASE_LOST_ATTEMPT_LIMIT: outcome unknown, reconcile first"
                run.next_attempt_at = None
                run.lease_owner = None
                run.lease_expires_at = None
                run.fencing_token += 1
                session.commit()
                if self.stop_event.is_set():
                    return None
            else:
                return None
            # Selection uses one cutoff. Time spent committing earlier dead
            # letters must not consume the next owner's lease.
            if live_clock:
                now = datetime.now(UTC)
            expires = now + timedelta(seconds=self.settings.worker_lease_timeout)
            run.fencing_token += 1
            run.lease_owner = self.worker_id
            run.lease_acquired_at = now
            run.lease_expires_at = expires
            run.status = RunStatus.RUNNING
            run.attempt_count += 1
            session.add(
                JobAttempt(
                    id=str(uuid4()),
                    job_run_id=run.id,
                    attempt_number=run.attempt_count,
                    started_at=now,
                    worker_id=self.worker_id,
                    fencing_token=run.fencing_token,
                    status=AttemptStatus.RUNNING,
                    correlation_id=run.correlation_id,
                )
            )
            claim = run.id, run.fencing_token
            session.commit()
            return claim

    def next_xnys_dispatch_delay(self, now: datetime | None = None) -> float | None:
        """Vrátí přesné čekání k nejbližší připravené XNYS occurrence."""
        current = utc(now or datetime.now(UTC))
        with Session(self.repository.engine) as session:
            due = session.scalar(
                select(func.min(JobRun.scheduled_for)).where(
                    JobRun.occurrence_key.like("xnys:%"),
                    JobRun.status.in_([RunStatus.PENDING, RunStatus.RETRY_SCHEDULED]),
                )
            )
        if due is None:
            return None
        return max(0.0, (utc(due) - current).total_seconds())

    def finish(
        self, run_id: str, token: int, result: dict[str, str | None], now: datetime | None = None
    ) -> None:
        now = utc(now or datetime.now(UTC))
        with Session(self.repository.engine) as session:
            run = session.scalar(
                select(JobRun)
                .where(
                    JobRun.id == run_id,
                    JobRun.lease_owner == self.worker_id,
                    JobRun.fencing_token == token,
                    JobRun.status == RunStatus.RUNNING,
                    JobRun.lease_expires_at > now,
                )
                .with_for_update()
            )
            if run is None:
                raise LeaseLost("Stale worker nesmí dokončit převzatý run")
            attempt = session.scalar(
                select(JobAttempt).where(
                    JobAttempt.job_run_id == run_id, JobAttempt.attempt_number == run.attempt_count
                )
            )
            if attempt is None:
                raise RuntimeError("Aktivní automation attempt nebyl nalezen")
            run.status = RunStatus.SUCCEEDED
            run.finished_at = now
            run.outcome = result.get("outcome")
            run.trading_cycle_id = result.get("trading_cycle_id")
            run.deployment_id = result.get("deployment_id")
            run.monitoring_id = result.get("monitoring_id")
            run.reconciliation_id = result.get("reconciliation_id")
            run.no_action_reason = result.get("no_action_reason")
            run.lease_owner = None
            run.lease_expires_at = None
            attempt.status = AttemptStatus.SUCCEEDED
            attempt.finished_at = now
            session.commit()

    def fail(self, run_id: str, token: int, exc: Exception, now: datetime | None = None) -> None:
        now = utc(now or datetime.now(UTC))
        retryable = isinstance(
            exc, (OperationalError, DBAPIError, TimeoutError, ConnectionError, TransientJobError)
        )
        with Session(self.repository.engine) as session:
            run = session.scalar(
                select(JobRun)
                .where(
                    JobRun.id == run_id,
                    JobRun.lease_owner == self.worker_id,
                    JobRun.fencing_token == token,
                    JobRun.status == RunStatus.RUNNING,
                    JobRun.lease_expires_at > now,
                )
                .with_for_update()
            )
            if run is None:
                raise LeaseLost("Lease byl ztracen")
            job = session.get(ScheduledJob, run.scheduled_job_id)
            if job is None:
                raise RuntimeError("Automation job nebyl nalezen")
            attempt = session.scalar(
                select(JobAttempt).where(
                    JobAttempt.job_run_id == run_id, JobAttempt.attempt_number == run.attempt_count
                )
            )
            if attempt is None:
                raise RuntimeError("Aktivní automation attempt nebyl nalezen")
            attempt.status = AttemptStatus.FAILED
            attempt.finished_at = now
            attempt.error_type = type(exc).__name__
            attempt.error_message = str(exc)[:2000]
            attempt.retryable = retryable
            if retryable and run.attempt_count < job.max_attempts:
                delay = min(
                    self.settings.retry_base_delay * 2 ** (run.attempt_count - 1),
                    self.settings.retry_max_delay,
                )
                run.status = RunStatus.RETRY_SCHEDULED
                run.next_attempt_at = now + timedelta(seconds=delay)
            else:
                run.status = (
                    RunStatus.DEAD_LETTER
                    if run.attempt_count >= job.max_attempts
                    else RunStatus.FAILED
                )
                run.finished_at = now
            run.failure_reason = f"{type(exc).__name__}: {str(exc)[:1900]}"
            run.lease_owner = None
            run.lease_expires_at = None
            session.commit()

    def execute_one(self, now: datetime | None = None) -> str | None:
        claimed = self.claim(now)
        if claimed is None:
            return None
        run_id, token = claimed
        try:
            with Session(self.repository.engine) as session:
                run = session.get(JobRun, run_id)
                if run is None:
                    raise RuntimeError("Automation run nebyl nalezen")
                job = session.get(ScheduledJob, run.scheduled_job_id)
                if job is None:
                    raise RuntimeError("Automation job nebyl nalezen")
                session.expunge(run)
                session.expunge(job)
            heartbeat_stop = Event()
            heartbeat_failed = Event()

            def renew() -> None:
                while not heartbeat_stop.wait(self.settings.worker_heartbeat_interval):
                    try:
                        renewed = self.heartbeat(run_id, token)
                    except Exception:
                        heartbeat_failed.set()
                        return
                    if not renewed:
                        heartbeat_failed.set()
                        return

            # Loading the run and job may have outlived the original claim.
            # Renew only this live token before permitting any executor effects.
            dispatch_at = utc(now or datetime.now(UTC))
            if not self.heartbeat(run_id, token, dispatch_at):
                raise LeaseLost("Worker před spuštěním ztratil oprávnění k běhu")
            heartbeat_thread = Thread(target=renew, daemon=True)
            heartbeat_thread.start()
            try:
                if now is None and datetime.now(UTC) >= dispatch_at + timedelta(
                    seconds=self.settings.worker_lease_timeout
                ):
                    raise LeaseLost("Lease vypršel během přípravy spuštění")
                result = self.executor(job, run)
            finally:
                heartbeat_stop.set()
                heartbeat_thread.join()
            if heartbeat_failed.is_set():
                raise LeaseLost("Heartbeat selhal nebo lease mezitím ztratil vlastníka")
            self.finish(run_id, token, result, now)
        except Exception as exc:
            if isinstance(exc, LeaseLost):
                raise
            self.fail(run_id, token, exc, now)
        return run_id

    def retry(self, run_id: str, now: datetime | None = None) -> None:
        if not self.settings.automation_enabled:
            raise ValueError("Automation je globálně vypnutá")
        now = utc(now or datetime.now(UTC))
        with Session(self.repository.engine) as session:
            run = session.scalar(select(JobRun).where(JobRun.id == run_id).with_for_update())
            if run is None:
                raise KeyError(run_id)
            if run.status == RunStatus.SUCCEEDED:
                raise ValueError("Úspěšný run nelze opakovat")
            if run.status not in {RunStatus.FAILED, RunStatus.DEAD_LETTER}:
                raise ValueError("Run není v retry stavu")
            run.status = RunStatus.RETRY_SCHEDULED
            run.next_attempt_at = now
            run.finished_at = None
            session.commit()

    def request_stop(self) -> None:
        self.stop_event.set()

    def mark_stopped(self, now: datetime | None = None) -> None:
        now = utc(now or datetime.now(UTC))
        with Session(self.repository.engine) as session:
            heartbeat = session.get(WorkerHeartbeat, self.worker_id)
            if heartbeat is not None:
                heartbeat.stopped_at = now
                heartbeat.active_run_id = None
                session.commit()

    def install_signal_handlers(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: self.request_stop())
        signal.signal(signal.SIGINT, lambda *_: self.request_stop())
