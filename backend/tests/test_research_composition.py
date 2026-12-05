"""Tests for the Stage-A strategy composition contract (issue #74)."""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quantlab import research_composition as module
from quantlab.domain import Bar
from quantlab.research_composition import (
    ComponentRef,
    ComponentRegistry,
    ComponentSpec,
    Composition,
    CompositionError,
    Hypothesis,
    LookAheadViolation,
    ParamSpec,
    ResearchBudget,
    ResearchLayer,
    assert_point_in_time,
    default_registry,
)

AS_OF = datetime(2026, 1, 10, tzinfo=UTC)
START = datetime(2026, 1, 1, tzinfo=UTC)
END = datetime(2026, 1, 10, tzinfo=UTC)
GIT_SHA = "a" * 40


def make_bar(day: int, *, timestamp: datetime | None = None) -> Bar:
    moment = timestamp or (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day))
    return Bar(
        symbol="TEST",
        timestamp=moment,
        open=Decimal("100"),
        high=Decimal("101"),
        low=Decimal("99"),
        close=Decimal("100"),
        volume=Decimal("1000"),
        adjusted_close=Decimal("100"),
    )


def signal_ref(fast: int = 5, slow: int = 20) -> ComponentRef:
    return ComponentRef(
        name="sma_signal",
        version="1.0.0",
        kind="signal",
        params={"fast_window": fast, "slow_window": slow},
    )


def volatility_ref(minimum: float = 1.0) -> ComponentRef:
    return ComponentRef(
        name="volatility_filter",
        version="1.0.0",
        kind="filter",
        params={"min_volatility_pct": minimum},
    )


def liquidity_ref(minimum: int = 1000) -> ComponentRef:
    return ComponentRef(
        name="liquidity_filter",
        version="1.0.0",
        kind="filter",
        params={"min_volume": minimum},
    )


@pytest.fixture()
def layer() -> ResearchLayer:
    return ResearchLayer()


@pytest.fixture()
def composition(layer: ResearchLayer) -> Composition:
    return compose_two(layer)


def compose_two(layer: ResearchLayer) -> Composition:
    return layer.compose([signal_ref(), volatility_ref(), liquidity_ref()])


def hypothesis(layer: ResearchLayer, composition: Composition, **kwargs: Any) -> Hypothesis:
    params = {
        "dataset_snapshot_id": "snap-2026-01",
        "window_start": START,
        "window_end": END,
        "git_sha": GIT_SHA,
        "parameter_runs": 8,
    }
    params.update(kwargs)
    return layer.hypothesize(composition, **params)  # type: ignore[arg-type]


def all_evidence() -> dict[str, bool]:
    return {
        check: True
        for check in (
            "pit_ok",
            "reproducible",
            "multiple_testing_adjusted",
            "cost_aware",
            "untouched_oos",
        )
    }


def test_compose_accepts_signal_plus_filters(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    assert composition.composition_id
    assert len(composition.components) == 3
    assert composition.components[0].kind == "signal"


def test_compose_rejects_unknown_component(layer: ResearchLayer) -> None:
    with pytest.raises(CompositionError) as exc:
        layer.compose([ComponentRef("nope", "1.0.0", "signal", {"x": 1})])
    assert exc.value.code == "UNKNOWN_COMPONENT"


def test_compose_rejects_unknown_param(layer: ResearchLayer) -> None:
    with pytest.raises(CompositionError) as exc:
        layer.compose(
            [
                ComponentRef(
                    "sma_signal",
                    "1.0.0",
                    "signal",
                    {"fast_window": 5, "slow_window": 20, "extra": 1},
                )
            ]
        )
    assert exc.value.code == "UNKNOWN_PARAM"


def test_compose_rejects_missing_param(layer: ResearchLayer) -> None:
    with pytest.raises(CompositionError) as exc:
        layer.compose([ComponentRef("sma_signal", "1.0.0", "signal", {"slow_window": 20})])
    assert exc.value.code == "MISSING_PARAM"


def test_compose_rejects_bool_for_integer_param(layer: ResearchLayer) -> None:
    with pytest.raises(CompositionError) as exc:
        layer.compose([signal_ref(fast=True)])  # type: ignore[arg-type]
    assert exc.value.code == "PARAM_TYPE"


def test_compose_rejects_non_finite_float(layer: ResearchLayer) -> None:
    with pytest.raises(CompositionError) as exc:
        layer.compose([volatility_ref(float("inf"))])  # type: ignore[arg-type]
    assert exc.value.code == "PARAM_FINITE"


def test_compose_rejects_out_of_range_param(layer: ResearchLayer) -> None:
    with pytest.raises(CompositionError) as exc:
        layer.compose([volatility_ref(101.0)])
    assert exc.value.code == "PARAM_RANGE"


def test_compose_rejects_conflicting_windows(layer: ResearchLayer) -> None:
    with pytest.raises(CompositionError) as exc:
        layer.compose([signal_ref(fast=20, slow=20)])
    assert exc.value.code == "PARAM_CONFLICT"


def test_compose_rejects_two_signals() -> None:
    momentum = ComponentSpec(
        name="momentum_signal",
        version="1.0.0",
        kind="signal",
        params={"lookback": ParamSpec("int", 2, 5000)},
    )
    base = default_registry()
    registry = ComponentRegistry.from_specs(
        [spec for versions in base.specs.values() for spec in versions.values()] + [momentum]
    )
    layer = ResearchLayer(registry)
    with pytest.raises(CompositionError) as exc:
        layer.compose(
            [
                ComponentRef(
                    "sma_signal", "1.0.0", "signal", {"fast_window": 5, "slow_window": 20}
                ),
                ComponentRef("momentum_signal", "1.0.0", "signal", {"lookback": 10}),
            ]
        )
    assert exc.value.code == "SIGNAL_COUNT"


def test_compose_rejects_filter_before_signal(layer: ResearchLayer) -> None:
    with pytest.raises(CompositionError) as exc:
        layer.compose([volatility_ref(), signal_ref()])
    assert exc.value.code == "ORDER"


def test_composition_id_is_stable_and_order_sensitive(layer: ResearchLayer) -> None:
    first = compose_two(layer)
    second = layer.compose([signal_ref(), volatility_ref(), liquidity_ref()])
    assert first.composition_id == second.composition_id
    reordered = layer.compose([signal_ref(), liquidity_ref(), volatility_ref()])
    assert reordered.composition_id != first.composition_id


def test_composition_id_changes_with_params(layer: ResearchLayer) -> None:
    a = layer.compose([signal_ref(fast=5), volatility_ref(1.0)])
    b = layer.compose([signal_ref(fast=10), volatility_ref(1.0)])
    assert a.composition_id != b.composition_id


def test_hypothesize_rejects_window_inverted(
    layer: ResearchLayer, composition: Composition
) -> None:
    with pytest.raises(CompositionError) as exc:
        hypothesis(
            layer,
            composition,
            window_start=END,
            window_end=START,
        )
    assert exc.value.code == "WINDOW_INVALID"


def test_hypothesize_rejects_naive_datetime(layer: ResearchLayer, composition: Composition) -> None:
    with pytest.raises(CompositionError) as exc:
        hypothesis(
            layer,
            composition,
            window_start=datetime(2026, 1, 1),
            window_end=END,
        )
    assert exc.value.code == "TIME_AWARE"


def test_hypothesize_rejects_over_budget(layer: ResearchLayer, composition: Composition) -> None:
    with pytest.raises(CompositionError) as exc:
        hypothesis(layer, composition, parameter_runs=10**6)
    assert exc.value.code == "BUDGET_EXCEEDED"


def test_point_in_time_accepts_complete_history(layer: ResearchLayer) -> None:
    bars = [make_bar(day) for day in range(5)]
    known = assert_point_in_time(bars, AS_OF)
    assert len(known) == 5
    assert known == tuple(b.timestamp for b in bars)


def test_point_in_time_rejects_future_bar(layer: ResearchLayer) -> None:
    bars = [make_bar(day) for day in range(5)]
    bars.append(make_bar(20))
    with pytest.raises(LookAheadViolation) as exc:
        assert_point_in_time(bars, AS_OF)
    assert exc.value.code == "FUTURE_BAR"


def test_point_in_time_rejects_future_information(layer: ResearchLayer) -> None:
    bars = [make_bar(day) for day in range(4)]
    early_as_of = datetime(2026, 1, 4, 12, tzinfo=UTC)
    revision = lambda bar: (  # noqa: E731
        bar.timestamp + timedelta(days=1) if bar.timestamp.day == 4 else bar.timestamp
    )
    with pytest.raises(LookAheadViolation) as exc:
        assert_point_in_time(bars, early_as_of, known_at=revision)
    assert exc.value.code == "FUTURE_INFORMATION"


def test_point_in_time_rejects_unsorted_bars(layer: ResearchLayer) -> None:
    bars = [make_bar(day) for day in (3, 1, 2)]
    with pytest.raises(LookAheadViolation) as exc:
        assert_point_in_time(bars, AS_OF)
    assert exc.value.code == "BAR_ORDER"


def test_decide_rejects_missing_evidence_with_all_reasons(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    result = layer.decide(hypothesis(layer, composition), evidence={})
    assert result.status == "REJECT"
    codes = {reason.code for reason in result.reasons}
    assert {"EVIDENCE_MISSING"} <= codes
    assert len(result.reasons) == 5
    assert all(reason.message for reason in result.reasons)


def test_decide_collects_failed_and_unknown_checks(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    evidence = {
        check: True
        for check in (
            "pit_ok",
            "reproducible",
            "multiple_testing_adjusted",
            "cost_aware",
            "untouched_oos",
        )
    }
    evidence["reproducible"] = False
    evidence["surprise"] = True
    result = layer.decide(hypothesis(layer, composition), evidence=evidence)
    assert result.status == "REJECT"
    codes = {reason.code for reason in result.reasons}
    assert "EVIDENCE_FAILED" in codes
    assert "EVIDENCE_UNKNOWN" in codes


def test_decide_accepts_complete_evidence(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    result = layer.decide(hypothesis(layer, composition), evidence=all_evidence())
    assert result.status == "ACCEPT"
    assert result.reasons == ()


def test_decide_records_success_and_failure(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    accepted = layer.decide(hypothesis(layer, composition), evidence=all_evidence())
    assert accepted.status == "ACCEPT"
    failed = layer.decide(
        hypothesis(layer, composition, git_sha="b" * 40),
        evidence={},
    )
    assert failed.status == "REJECT"
    assert len(layer.experiments) == 2
    assert layer.experiments.get(failed.experiment_id) is not None


def test_decide_rejects_duplicate_experiment_without_overwrite(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    first = layer.decide(hypothesis(layer, composition), evidence=all_evidence())
    second = layer.decide(hypothesis(layer, composition), evidence=all_evidence())
    assert first.status == "ACCEPT"
    assert second.status == "REJECT"
    assert second.reasons[0].code == "DUPLICATE_EXPERIMENT"
    assert len(layer.experiments) == 1


def test_lineage_digest_is_stable_and_inputs_sensitive(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    first = hypothesis(layer, composition)
    second = hypothesis(layer, composition)
    assert first.lineage_digest == second.lineage_digest
    assert first.composition_id == second.composition_id
    other = hypothesis(layer, composition, git_sha="c" * 40)
    assert other.lineage_digest != first.lineage_digest


def test_decide_rejects_over_budget_hypothesis(
    layer: ResearchLayer, composition: Composition
) -> None:
    layer.budget = ResearchBudget(max_components=8, max_parameter_runs=8, max_experiments=100)
    over = Hypothesis(
        composition=composition,  # type: ignore[arg-type]
        dataset_snapshot_id="snap-2026-01",
        window_start=START,
        window_end=END,
        git_sha=GIT_SHA,
        parameter_runs=99,
    )
    result = layer.decide(over, evidence=all_evidence())
    assert result.status == "REJECT"
    assert any(r.code == "BUDGET_EXCEEDED" for r in result.reasons)


def test_composition_rejects_empty_and_duplicate_components(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    with pytest.raises(CompositionError) as exc:
        Composition(components=(), policy_version=composition.policy_version)
    assert exc.value.code == "COMPOSITION_EMPTY"
    duplicate = replace(
        composition.components[0],
        params={"fast_window": 3, "slow_window": 20},
    )
    with pytest.raises(CompositionError) as exc:
        Composition(
            components=(composition.components[0], duplicate),
            policy_version=composition.policy_version,
        )
    assert exc.value.code == "DUPLICATE_COMPONENT"


def test_layer_has_no_execution_authority() -> None:
    tree = ast.parse(Path(module.__file__).read_text())
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0])
    assert imports <= {
        "__future__",
        "hashlib",
        "json",
        "math",
        "collections",
        "dataclasses",
        "datetime",
        "types",
        "typing",
        "quantlab",
    }
    layer = ResearchLayer()
    for forbidden in ("submit_order", "place_order", "send_order", "broker", "account"):
        assert not hasattr(layer, forbidden)
    assert not hasattr(layer, "execute")


@pytest.mark.parametrize("bad_value", ["false", "0", "no", 1, None])
def test_decide_rejects_non_bool_evidence(layer: ResearchLayer, bad_value: object) -> None:
    composition = compose_two(layer)
    evidence = all_evidence()
    evidence["pit_ok"] = bad_value  # type: ignore[assignment]
    result = layer.decide(hypothesis(layer, composition), evidence=evidence)
    assert result.status == "REJECT"
    assert any(r.code == "EVIDENCE_TYPE" for r in result.reasons)

    accepted = layer.decide(hypothesis(layer, composition), evidence=all_evidence())
    assert accepted.status == "ACCEPT"


def test_reject_then_complete_is_allowed(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    incomplete = layer.decide(hypothesis(layer, composition), evidence={})
    assert incomplete.status == "REJECT"
    assert any(r.code == "EVIDENCE_MISSING" for r in incomplete.reasons)

    complete = layer.decide(hypothesis(layer, composition), evidence=all_evidence())
    assert complete.status == "ACCEPT"
    assert complete.experiment_id != incomplete.experiment_id
    assert len(layer.experiments) == 2


def test_decide_records_evidence_for_audit(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    result = layer.decide(hypothesis(layer, composition), evidence=all_evidence())
    record = layer.experiments.get(result.experiment_id)
    assert record is not None
    assert dict(record.evidence) == all_evidence()
    assert record.lineage["evidence"] == all_evidence()


def test_hypothesize_rejects_over_budget_components(
    layer: ResearchLayer, composition: Composition
) -> None:
    layer.budget = ResearchBudget(max_components=2, max_parameter_runs=8, max_experiments=100)
    with pytest.raises(CompositionError) as exc:
        hypothesis(layer, composition, parameter_runs=8)
    assert exc.value.code == "BUDGET_EXCEEDED"


def test_decide_rejects_over_budget_components(
    layer: ResearchLayer, composition: Composition
) -> None:
    layer.budget = ResearchBudget(max_components=2, max_parameter_runs=8, max_experiments=100)
    over = Hypothesis(
        composition=composition,
        dataset_snapshot_id="snap-2026-01",
        window_start=START,
        window_end=END,
        git_sha=GIT_SHA,
        parameter_runs=8,
    )
    result = layer.decide(over, evidence=all_evidence())
    assert result.status == "REJECT"
    assert any(r.code == "BUDGET_EXCEEDED" for r in result.reasons)


def test_param_choices_apply_to_all_kinds() -> None:
    assert ParamSpec("int", choices=(10, 20, 30)).validate(20, "p") == 20
    with pytest.raises(CompositionError) as exc:
        ParamSpec("int", choices=(10, 20, 30)).validate(99, "p")
    assert exc.value.code == "PARAM_CHOICE"

    assert ParamSpec("float", choices=(1.5, 2.5)).validate(2.5, "p") == 2.5
    with pytest.raises(CompositionError) as exc:
        ParamSpec("float", choices=(1.5, 2.5)).validate(9.5, "p")
    assert exc.value.code == "PARAM_CHOICE"

    assert ParamSpec("bool", choices=(True, False)).validate(True, "p") is True
    with pytest.raises(CompositionError) as exc:
        ParamSpec("bool", choices=(True,)).validate(False, "p")
    assert exc.value.code == "PARAM_CHOICE"


def test_lineage_digest_ignores_equivalent_instant_representation(
    layer: ResearchLayer, composition: Composition
) -> None:
    plus_two = timezone(timedelta(hours=2))
    first = hypothesis(
        layer,
        composition,
        window_start=datetime(2026, 1, 1, tzinfo=UTC),
        window_end=datetime(2026, 1, 10, tzinfo=UTC),
    )
    second = hypothesis(
        layer,
        composition,
        window_start=datetime(2026, 1, 1, 2, tzinfo=plus_two),
        window_end=datetime(2026, 1, 10, 2, tzinfo=plus_two),
    )
    assert first.lineage_digest == second.lineage_digest


def test_composition_accepts_list_and_freezes_components(layer: ResearchLayer) -> None:
    refs = [signal_ref(), volatility_ref(), liquidity_ref()]
    composition = Composition(refs)  # type: ignore[arg-type]
    assert isinstance(composition.components, tuple)
    refs.append(liquidity_ref())
    assert len(composition.components) == 3
    assert composition.composition_id == Composition(tuple(composition.components)).composition_id


def test_decide_unknown_key_then_clean_is_allowed(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    hyp = hypothesis(layer, composition)
    first = layer.decide(hyp, evidence=dict(all_evidence(), surprise=True))
    assert first.status == "REJECT"
    assert any(r.code == "EVIDENCE_UNKNOWN" for r in first.reasons)

    second = layer.decide(hyp, evidence=all_evidence())
    assert second.status == "ACCEPT"
    assert second.experiment_id != first.experiment_id
    assert len(layer.experiments) == 2


def test_decide_non_bool_then_clean_is_allowed(layer: ResearchLayer) -> None:
    composition = compose_two(layer)
    hyp = hypothesis(layer, composition)
    first = layer.decide(hyp, evidence=dict(all_evidence(), pit_ok="false"))  # type: ignore[arg-type]
    assert first.status == "REJECT"
    assert any(r.code == "EVIDENCE_TYPE" for r in first.reasons)

    second = layer.decide(hyp, evidence=all_evidence())
    assert second.status == "ACCEPT"
    assert second.experiment_id != first.experiment_id
