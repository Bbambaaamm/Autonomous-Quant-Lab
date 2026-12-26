from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, func, inspect, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import ORMExecuteState, Session

from quantlab.automation import JobExecutor, PermanentJobError, PreOpenExecutionIntentRecord
from quantlab.persistence import Base, DatasetSnapshotRecord

OPEN = datetime(2026, 1, 2, 14, 30, tzinfo=UTC)
DECISION = OPEN - timedelta(hours=1)
EVIDENCE = json.dumps([f"{i:064d}" for i in range(256)])


@pytest.fixture
def engine() -> Iterator[Engine]:
    database = create_engine("sqlite://")
    Base.metadata.create_all(
        database,
        tables=[PreOpenExecutionIntentRecord.__table__, DatasetSnapshotRecord.__table__],
    )
    try:
        yield database
    finally:
        database.dispose()


def _row(index: int, quantity: int = 1) -> PreOpenExecutionIntentRecord:
    row = PreOpenExecutionIntentRecord(
        intent_id=f"intent-{index}",
        deployment_id="dep",
        strategy_id="phase6:dep",
        account_id="paper",
        instrument_id=f"asset-{index}",
        side="BUY",
        quantity=Decimal(quantity),
        order_type="MARKET",
        execution_session=OPEN.date(),
        intended_execution_open=OPEN,
        decision_time=DECISION,
        created_at=DECISION,
        sizing_reference_price=Decimal("4"),
        sizing_reference_known_at=DECISION,
        snapshot_id="s",
        universe_id="u",
        signal_observation_ids_json=EVIDENCE,
        evidence_json="{}",
        integrity_hash="",
    )
    row.integrity_hash = JobExecutor._intent_hash(row)
    return row


def test_preopen_flushes_incrementally_and_replays_idempotently(engine: Engine) -> None:
    def intents(session: Session) -> Iterator[PreOpenExecutionIntentRecord]:
        for index in range(12):
            assert not session.new
            assert not session.identity_map
            yield _row(index)

    for _ in range(2):
        with Session(engine) as session, session.begin():
            ids = JobExecutor._write_preopen_rows(session, intents(session))
            assert ids == tuple(f"intent-{index}" for index in range(12))
            assert not session.new
            assert not session.identity_map
            count = select(func.count()).select_from(PreOpenExecutionIntentRecord)
            assert session.scalar(count) == 12


def test_preopen_late_conflict_rolls_back_earlier_flush(engine: Engine) -> None:
    with Session(engine) as session, session.begin():
        session.add(_row(0))

    with pytest.raises(PermanentJobError, match="PREOPEN_EXECUTION_INTENT_CONFLICT"):
        with Session(engine) as session, session.begin():
            JobExecutor._write_preopen_rows(session, [_row(1), _row(0, quantity=2)])

    with Session(engine) as session:
        assert session.get(PreOpenExecutionIntentRecord, "intent-1") is None
        original = session.get(PreOpenExecutionIntentRecord, "intent-0")
        assert original is not None and original.quantity == Decimal("1")


def test_preopen_verification_streams_evidence_and_keeps_only_order_fields(engine: Engine) -> None:
    with Session(engine) as session, session.begin():
        session.add_all(_row(index) for index in range(12))

    with Session(engine) as session:
        batches: list[int | None] = []

        @event.listens_for(session, "do_orm_execute")
        def observe_batch(state: ORMExecuteState) -> None:
            if state.is_select:
                batches.append(state.execution_options.get("yield_per"))

        rows = JobExecutor._verified_preopen_rows(session, "dep", "paper", OPEN.date(), OPEN)
        assert batches == [1]
        assert not session.identity_map
        assert rows is not None
        assert all(not hasattr(row, "signal_observation_ids_json") for row in rows)
        assert {(row.instrument_id, row.intent_id) for row in rows} == {
            (f"asset-{index}", f"intent-{index}") for index in range(12)
        }


def test_preopen_distinguishes_missing_from_corrupt_evidence(engine: Engine) -> None:
    with Session(engine) as session, session.begin():
        assert JobExecutor._verified_preopen_rows(session, "dep", "paper", OPEN.date(), OPEN) == []
        corrupt = _row(1)
        corrupt.signal_observation_ids_json = "[]"
        session.add_all([_row(0), corrupt])

    with Session(engine) as session:
        rows = JobExecutor._verified_preopen_rows(session, "dep", "paper", OPEN.date(), OPEN)
        assert rows is None


def test_preopen_snapshot_does_not_materialize_manifest_on_identity_lookup(engine: Engine) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            DatasetSnapshotRecord(
                snapshot_id="s",
                created_at=DECISION,
                as_of=DECISION,
                provider="test",
                calendar_identity="XNYS",
                universe_id="u",
                start_at=DECISION,
                end_at=DECISION,
                timeframe="1d",
                content_hash="0" * 64,
                status="VALID",
                coverage="full",
                manifest_json=EVIDENCE,
            )
        )

    with Session(engine) as session:
        header = JobExecutor._snapshot_header(session, "s")
        assert header is not None
        assert header.status == "VALID"
        assert header.start_at.date() == DECISION.date()
        assert session.get(DatasetSnapshotRecord, "s") is header
        assert "manifest_json" in inspect(header).unloaded
