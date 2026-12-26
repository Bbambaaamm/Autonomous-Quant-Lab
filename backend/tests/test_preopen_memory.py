from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import create_engine, event, func, inspect, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import ORMExecuteState, Session

from quantlab.automation import JobExecutor, PermanentJobError, PreOpenExecutionIntentRecord
from quantlab.market_data import CorporateAction, CorporateActionKind, causal_adjusted_close
from quantlab.market_data_service import PersistentMarketDataService
from quantlab.persistence import (
    Base,
    DatasetSnapshotRecord,
    InstrumentRecord,
    StrategyDeploymentRecord,
)
from quantlab.phase4 import PositionRecord
from quantlab.phase6_runtime import Phase6PaperExecutionService
from quantlab.phase7 import PaperMonitoringRunRecord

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


def _executor(engine: Engine) -> JobExecutor:
    reader = JobExecutor.__new__(JobExecutor)
    reader.trading = SimpleNamespace(repository=SimpleNamespace(engine=engine))
    reader.clock = lambda: OPEN
    reader.provider_factory = lambda _: object()
    reader.provider_metadata = None
    return reader


@pytest.mark.parametrize("clocks", [(OPEN,), (DECISION, OPEN)])
def test_prepare_refuses_late_start_or_flush(engine: Engine, clocks: tuple[datetime, ...]) -> None:
    reader = _executor(engine)
    reader.clock = Mock(side_effect=clocks)
    inserted = []

    @event.listens_for(engine, "before_cursor_execute")
    def observe_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT"):
            inserted.append(statement)

    with pytest.raises(PermanentJobError, match="PREOPEN_EXECUTION_INTENT_CREATED_TOO_LATE"):
        reader._commit_preopen_rows([_row(0), _row(1)], OPEN)
    assert len(inserted) == (2 if len(clocks) == 2 else 0)
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(PreOpenExecutionIntentRecord)) == 0


def test_prepare_adjusts_once_per_instrument_preserving_order_and_cutoff() -> None:
    history = {}
    for key in ("a", "b"):
        history[key] = tuple(
            SimpleNamespace(
                instrument_id=key,
                timestamp=DECISION - timedelta(days=days),
                session_date=(DECISION - timedelta(days=days)).date(),
                close=Decimal(days * 10),
            )
            for days in (3, 2, 1)
        )
    split = CorporateActionKind.SPLIT
    effective = DECISION - timedelta(days=2)
    actions = (
        CorporateAction("known", "a", split, effective, DECISION, Decimal(2)),
        CorporateAction("future", "b", split, effective, OPEN, Decimal(2)),
    )
    with patch("quantlab.market_data.causal_adjusted_close", wraps=causal_adjusted_close) as adjust:
        prices = JobExecutor._preopen_prices(history, actions, DECISION)
    assert adjust.call_count == len(history)
    assert prices == {"a": (15, 20, 10), "b": (30, 20, 10)}


def test_open_keeps_intent_symbol_even_with_a_third_held_instrument(engine: Engine) -> None:
    models = (StrategyDeploymentRecord, PaperMonitoringRunRecord, PositionRecord, InstrumentRecord)
    Base.metadata.create_all(engine, tables=[model.__table__ for model in models])
    with Session(engine) as session, session.begin():
        session.add(
            StrategyDeploymentRecord(
                deployment_id="dep",
                created_at=DECISION,
                status="APPROVED",
                strategy_name="test",
                strategy_version="1",
                parameters_json="{}",
                universe_id="u",
                paper_account_id="paper",
                experiment_id="e",
                snapshot_id="s",
                currency="USD",
                timeframe="1d",
            )
        )
        session.add(
            PaperMonitoringRunRecord(
                monitoring_id="m",
                deployment_id="dep",
                paper_account_id="paper",
                policy_id="p",
                baseline_id="b",
                starting_equity=Decimal(100),
                started_at=DECISION,
                state="ACTIVE",
                state_reason="test",
                state_changed_at=DECISION,
                created_at=DECISION,
            )
        )
        session.add(
            PositionRecord(
                account_id="paper",
                instrument_id="asset-2",
                quantity=Decimal(1),
                average_cost=Decimal(1),
                realized_pnl=Decimal(0),
                updated_at=DECISION,
            )
        )
        for i in range(3):
            session.add(
                InstrumentRecord(
                    instrument_id=f"asset-{i}",
                    symbol=f"T{i}",
                    exchange="XNYS",
                    calendar="XNYS",
                    currency="USD",
                    asset_type="EQUITY",
                    active_from=DECISION,
                    created_at=DECISION,
                )
            )
        session.add_all([_row(1, quantity=2), _row(0)])
    run = SimpleNamespace(occurrence_key=f"xnys:{OPEN.date()}", scheduled_for=OPEN)
    with (
        patch.object(
            PersistentMarketDataService,
            "ingest_open",
            return_value=SimpleNamespace(status="SUCCEEDED"),
        ) as ingest,
        patch.object(Phase6PaperExecutionService, "run", side_effect=StopIteration) as execute,
        pytest.raises(StopIteration),
    ):
        _executor(engine)._run_paper_deployment("paper", {"deployment_id": "dep"}, run)
    assert {call.args[1].instrument_id for call in ingest.call_args_list} == {
        "asset-0",
        "asset-1",
        "asset-2",
    }
    execute.assert_called_once()
    intents = execute.call_args.kwargs["persisted_intents"]
    assert [(item.id, item.symbol, item.quantity) for item in intents] == [
        ("intent-0", "asset-0", 1),
        ("intent-1", "asset-1", 2),
    ]
