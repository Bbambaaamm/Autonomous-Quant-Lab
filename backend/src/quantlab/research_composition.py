"""Stage A: strategy composition for the research layer.

This module implements the smallest missing Stage-A increment of #74: typed,
versioned composition of strategy building blocks into an immutable hypothesis
with deterministic identity, point-in-time protection, a bounded research budget
and explicit ACCEPT / REJECT decisions carrying concrete reasons.

Hard invariant: this is a research-only contract. It never creates orders, never
touches a broker or execution engine, and never grants execution authority.
Promotion to paper execution is a separate, human-gated path (issue #74 rules).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Literal

from quantlab.domain import Bar

POLICY_VERSION = "stage-a-1"
ComponentKind = Literal["signal", "filter", "regime", "ranking", "weighting", "risk_overlay"]
ComponentKinds = ("signal", "filter", "regime", "ranking", "weighting", "risk_overlay")
EvidenceStatus = Literal["ACCEPT", "REJECT"]

EVIDENCE_CHECKS = (
    "pit_ok",
    "reproducible",
    "multiple_testing_adjusted",
    "cost_aware",
    "untouched_oos",
)


class CompositionError(ValueError):
    """Malformed configuration or invariant violation in the research layer."""

    def __init__(self, code: str, message: str, path: str = "") -> None:
        self.code = code
        self.message = message
        self.path = path
        suffix = f" ({path})" if path else ""
        super().__init__(f"{code}{suffix}: {message}")


class LookAheadViolation(CompositionError):
    """A bar or its information became available after the decision time."""


class DuplicateExperimentError(CompositionError):
    """An immutable experiment with the same inputs was already recorded."""


@dataclass(frozen=True)
class ParamSpec:
    """Declared type and bounds for a single component parameter."""

    kind: Literal["int", "float", "bool", "str"]
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[object, ...] | None = None

    def validate(self, value: object, path: str) -> object:
        if self.kind == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise CompositionError("PARAM_TYPE", f"{path} must be an integer", path)
            resolved: object = value
        elif self.kind == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise CompositionError("PARAM_TYPE", f"{path} must be a number", path)
            resolved = float(value)
            if not math.isfinite(float(resolved)):
                raise CompositionError("PARAM_FINITE", f"{path} must be finite", path)
        elif self.kind == "bool":
            if not isinstance(value, bool):
                raise CompositionError("PARAM_TYPE", f"{path} must be a boolean", path)
            resolved = value
        elif self.kind == "str":
            if not isinstance(value, str):
                raise CompositionError("PARAM_TYPE", f"{path} must be a string", path)
            resolved = value
        else:
            raise CompositionError("PARAM_SPEC", f"unsupported parameter kind: {self.kind}", path)

        if self.choices is not None:
            if self.kind == "bool":
                allowed = any(resolved is choice for choice in self.choices)
            else:
                allowed = resolved in self.choices
            if not allowed:
                choices_text = ", ".join(map(str, self.choices))
                raise CompositionError(
                    "PARAM_CHOICE", f"{path} must be one of: {choices_text}", path
                )
        return resolved


@dataclass(frozen=True)
class ComponentSpec:
    """Typed, versioned definition of one strategy building block."""

    name: str
    version: str
    kind: ComponentKind
    params: Mapping[str, ParamSpec]
    validate: Callable[[Mapping[str, object]], None] | None = None

    def __post_init__(self) -> None:
        if not self.name or not self.version:
            raise CompositionError("COMPONENT_ID", "component name and version are required")
        if self.kind not in ComponentKinds:
            raise CompositionError("COMPONENT_KIND", f"unknown kind: {self.kind}", self.name)
        if not self.params:
            raise CompositionError(
                "COMPONENT_PARAMS_EMPTY", "component declares no parameters", self.name
            )
        object.__setattr__(self, "params", MappingProxyType(dict(self.params)))

    def bind(self, params: Mapping[str, object], path: str) -> dict[str, object]:
        """Validate and type a parameter mapping against this spec."""

        if not isinstance(params, Mapping):
            raise CompositionError("PARAMS_NOT_MAPPING", "params must be a mapping", path)
        unknown = sorted(set(params) - set(self.params))
        if unknown:
            raise CompositionError("UNKNOWN_PARAM", f"unknown parameters: {unknown}", path)
        missing = sorted(set(self.params) - set(params))
        if missing:
            raise CompositionError("MISSING_PARAM", f"missing parameters: {missing}", path)
        resolved: dict[str, object] = {}
        for name, spec in self.params.items():
            resolved[name] = spec.validate(params[name], f"{path}.{name}")
        self._bounds(resolved, path)
        if self.validate is not None:
            self.validate(resolved)
        return resolved

    def _bounds(self, params: Mapping[str, object], path: str) -> None:
        for name, value in params.items():
            spec = self.params[name]
            if spec.kind in {"int", "float"}:
                number = float(value)  # type: ignore[arg-type]
                if spec.minimum is not None and number < spec.minimum:
                    raise CompositionError(
                        "PARAM_RANGE", f"{path}.{name} must be >= {spec.minimum}", path
                    )
                if spec.maximum is not None and number > spec.maximum:
                    raise CompositionError(
                        "PARAM_RANGE", f"{path}.{name} must be <= {spec.maximum}", path
                    )


@dataclass(frozen=True)
class ComponentRef:
    """A single instantiated component: name, version, kind and typed params."""

    name: str
    version: str
    kind: ComponentKind
    params: Mapping[str, object]

    def __post_init__(self) -> None:
        if not self.name or not self.version:
            raise CompositionError("COMPONENT_ID", "component name and version are required")
        object.__setattr__(self, "params", MappingProxyType(dict(self.params)))


@dataclass(frozen=True)
class ComponentRegistry:
    """Index of available component versions by name and version."""

    specs: Mapping[str, Mapping[str, ComponentSpec]]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "specs",
            MappingProxyType(
                {name: MappingProxyType(dict(versions)) for name, versions in self.specs.items()}
            ),
        )

    @classmethod
    def from_specs(cls, specs: Iterable[ComponentSpec]) -> ComponentRegistry:
        index: dict[str, dict[str, ComponentSpec]] = {}
        for spec in specs:
            versions = index.setdefault(spec.name, {})
            if spec.version in versions:
                raise CompositionError(
                    "DUPLICATE_VERSION", f"duplicate version: {spec.name}@{spec.version}"
                )
            versions[spec.version] = spec
        return cls(index)

    def get(self, name: str, version: str) -> ComponentSpec | None:
        return self.specs.get(name, {}).get(version)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.specs))


def _identity_payload(composition: Composition) -> dict[str, object]:
    return {
        "policy_version": composition.policy_version,
        "components": [
            {
                "name": component.name,
                "version": component.version,
                "kind": component.kind,
                "params": dict(sorted(component.params.items())),
            }
            for component in composition.components
        ],
    }


def _canonical_json(payload: Mapping[str, object]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _evidence_fingerprint(evidence: Mapping[str, object]) -> str:
    """Identity includes every supplied value, not just recorded booleans.

    Non-boolean values and unknown keys must not silently collapse into an
    earlier experiment id, otherwise a rejected attempt could block a later
    complete decision (duplicate-identity class).
    """
    items = sorted(
        (key, json.dumps(value, sort_keys=True, default=str)) for key, value in evidence.items()
    )
    return _canonical_json({"items": items})


@dataclass(frozen=True)
class Composition:
    """Immutable, ordered composition of building blocks."""

    components: tuple[ComponentRef, ...]
    policy_version: str = POLICY_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "components", tuple(self.components))
        if not self.components:
            raise CompositionError(
                "COMPOSITION_EMPTY", "a composition needs at least one component"
            )
        seen: set[tuple[str, str]] = set()
        for component in self.components:
            key = (component.name, component.version)
            if key in seen:
                raise CompositionError(
                    "DUPLICATE_COMPONENT",
                    f"duplicate component: {component.name}@{component.version}",
                    component.name,
                )
            seen.add(key)
        signal_indexes = [
            index for index, component in enumerate(self.components) if component.kind == "signal"
        ]
        if len(signal_indexes) != 1:
            raise CompositionError(
                "SIGNAL_COUNT",
                f"a composition needs exactly one signal component, found {len(signal_indexes)}",
            )
        if signal_indexes[0] != 0:
            raise CompositionError(
                "ORDER",
                "the signal component must be first; filters, regime, ranking, "
                "weighting and risk overlays follow it",
            )
        if self.policy_version != POLICY_VERSION:
            raise CompositionError(
                "POLICY_VERSION",
                f"unsupported policy version: {self.policy_version}",
            )

    @property
    def composition_id(self) -> str:
        return _sha256(_canonical_json(_identity_payload(self)))


@dataclass(frozen=True)
class Hypothesis:
    """Immutable Stage-A hypothesis: composition plus immutable provenance."""

    composition: Composition
    dataset_snapshot_id: str
    window_start: datetime
    window_end: datetime
    git_sha: str
    parameter_runs: int

    def __post_init__(self) -> None:
        if not self.dataset_snapshot_id:
            raise CompositionError("DATASET_ID", "dataset snapshot id is required")
        if not self.git_sha:
            raise CompositionError("GIT_SHA", "git sha is required")
        self._ensure_utc(self.window_start, "window_start")
        self._ensure_utc(self.window_end, "window_end")
        object.__setattr__(self, "window_start", self.window_start.astimezone(UTC))
        object.__setattr__(self, "window_end", self.window_end.astimezone(UTC))
        if self.window_start >= self.window_end:
            raise CompositionError("WINDOW_INVALID", "window_start must be before window_end")
        if isinstance(self.parameter_runs, bool) or not isinstance(self.parameter_runs, int):
            raise CompositionError("PARAMETER_RUNS", "parameter_runs must be an integer")
        if self.parameter_runs <= 0:
            raise CompositionError("PARAMETER_RUNS", "parameter_runs must be positive")

    @staticmethod
    def _ensure_utc(value: datetime, field_name: str) -> None:
        if value.tzinfo is None or value.utcoffset() is None:
            raise CompositionError("TIME_AWARE", f"{field_name} must be timezone-aware")

    @property
    def composition_id(self) -> str:
        return self.composition.composition_id

    @property
    def lineage_digest(self) -> str:
        payload = {
            "composition_id": self.composition_id,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
            "git_sha": self.git_sha,
            "parameter_runs": self.parameter_runs,
        }
        return _sha256(_canonical_json(payload))


@dataclass(frozen=True)
class Reason:
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


@dataclass(frozen=True)
class Decision:
    """Outcome of one research evaluation: ACCEPT / REJECT with reasons."""

    status: EvidenceStatus
    reasons: tuple[Reason, ...]
    experiment_id: str

    @property
    def accepted(self) -> bool:
        return self.status == "ACCEPT"

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "experiment_id": self.experiment_id,
            "reasons": [{"code": r.code, "message": r.message} for r in self.reasons],
        }


@dataclass(frozen=True)
class ExperimentRecord:
    """Append-only evidence for one experiment, successful or rejected."""

    experiment_id: str
    hypothesis: Hypothesis
    decision: Decision
    created_at: datetime
    evidence: Mapping[str, bool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", MappingProxyType(dict(self.evidence)))

    @property
    def lineage(self) -> dict[str, object]:
        return {
            "experiment_id": self.experiment_id,
            "composition_id": self.hypothesis.composition_id,
            "lineage_digest": self.hypothesis.lineage_digest,
            "dataset_snapshot_id": self.hypothesis.dataset_snapshot_id,
            "parameter_runs": self.hypothesis.parameter_runs,
            "status": self.decision.status,
            "reason_codes": [reason.code for reason in self.decision.reasons],
            "evidence": dict(sorted(self.evidence.items())),
        }


class ExperimentRegistry:
    """Append-only, duplicate-safe registry of experiment evidence."""

    def __init__(self, max_experiments: int = 100) -> None:
        if max_experiments <= 0:
            raise CompositionError("BUDGET", "max_experiments must be positive")
        self._max = max_experiments
        self._records: dict[str, ExperimentRecord] = {}

    def register(self, record: ExperimentRecord) -> ExperimentRecord:
        if record.experiment_id in self._records:
            raise DuplicateExperimentError(
                "DUPLICATE_EXPERIMENT",
                f"experiment already recorded: {record.experiment_id}",
            )
        if len(self._records) >= self._max:
            raise CompositionError("BUDGET_EXCEEDED", "experiment budget exhausted")
        self._records[record.experiment_id] = record
        return record

    def get(self, experiment_id: str) -> ExperimentRecord | None:
        return self._records.get(experiment_id)

    def __len__(self) -> int:
        return len(self._records)


@dataclass(frozen=True)
class ResearchBudget:
    """Computational and token budget for one research session."""

    max_components: int = 8
    max_parameter_runs: int = 256
    max_experiments: int = 100

    def __post_init__(self) -> None:
        for field_name in ("max_components", "max_parameter_runs", "max_experiments"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise CompositionError("BUDGET", f"{field_name} must be a positive integer")


def default_registry() -> ComponentRegistry:
    """Built-in Stage-A building blocks (parameters only, no execution)."""

    def _sma_signal(params: Mapping[str, object]) -> None:
        fast = params["fast_window"]
        slow = params["slow_window"]
        if not isinstance(fast, int) or not isinstance(slow, int):
            raise CompositionError("PARAM_TYPE", "windows must be integers", "sma_signal")
        if fast >= slow:
            raise CompositionError(
                "PARAM_CONFLICT",
                "fast_window must be smaller than slow_window",
                "sma_signal",
            )

    return ComponentRegistry.from_specs(
        [
            ComponentSpec(
                name="sma_signal",
                version="1.0.0",
                kind="signal",
                params={
                    "fast_window": ParamSpec("int", 1, 5000),
                    "slow_window": ParamSpec("int", 2, 5000),
                },
                validate=_sma_signal,
            ),
            ComponentSpec(
                name="volatility_filter",
                version="1.0.0",
                kind="filter",
                params={"min_volatility_pct": ParamSpec("float", 0.0, 100.0)},
            ),
            ComponentSpec(
                name="liquidity_filter",
                version="1.0.0",
                kind="filter",
                params={"min_volume": ParamSpec("int", 0, 10**12)},
            ),
            ComponentSpec(
                name="trend_regime_filter",
                version="1.0.0",
                kind="regime",
                params={
                    "lookback": ParamSpec("int", 2, 1000),
                    "score_threshold": ParamSpec("float", 0.0, 1.0),
                },
            ),
            ComponentSpec(
                name="rank_by_momentum",
                version="1.0.0",
                kind="ranking",
                params={"lookback": ParamSpec("int", 2, 5000)},
            ),
            ComponentSpec(
                name="position_cap",
                version="1.0.0",
                kind="risk_overlay",
                params={"max_position": ParamSpec("float", 0.01, 1.0)},
            ),
        ]
    )


class ResearchLayer:
    """Research-only composition and gating. Deliberately has no order API."""

    def __init__(
        self,
        registry: ComponentRegistry | None = None,
        budget: ResearchBudget | None = None,
        policy_version: str = POLICY_VERSION,
    ) -> None:
        if policy_version != POLICY_VERSION:
            raise CompositionError(
                "POLICY_VERSION", f"unsupported policy version: {policy_version}"
            )
        self.registry = registry or default_registry()
        self.budget = budget or ResearchBudget()
        self.policy_version = policy_version
        self.experiments = ExperimentRegistry(self.budget.max_experiments)

    def compose(self, components: Sequence[ComponentRef]) -> Composition:
        if len(components) > self.budget.max_components:
            raise CompositionError(
                "BUDGET_EXCEEDED",
                f"composition has {len(components)} components, "
                f"budget is {self.budget.max_components}",
            )
        resolved: list[ComponentRef] = []
        for ref in components:
            spec = self.registry.get(ref.name, ref.version)
            if spec is None:
                raise CompositionError(
                    "UNKNOWN_COMPONENT",
                    f"unknown component: {ref.name}@{ref.version}",
                    ref.name,
                )
            if ref.kind != spec.kind:
                raise CompositionError(
                    "COMPONENT_KIND",
                    f"kind mismatch for {ref.name}@{ref.version}: {ref.kind} != {spec.kind}",
                    ref.name,
                )
            params = spec.bind(ref.params, f"{ref.name}@{ref.version}")
            resolved.append(
                ComponentRef(
                    name=ref.name,
                    version=ref.version,
                    kind=spec.kind,
                    params=params,
                )
            )
        return Composition(tuple(resolved), self.policy_version)

    def hypothesize(
        self,
        composition: Composition,
        *,
        dataset_snapshot_id: str,
        window_start: datetime,
        window_end: datetime,
        git_sha: str,
        parameter_runs: int,
    ) -> Hypothesis:
        if len(composition.components) > self.budget.max_components:
            raise CompositionError(
                "BUDGET_EXCEEDED",
                f"composition has {len(composition.components)} components, "
                f"budget is {self.budget.max_components}",
            )
        if parameter_runs > self.budget.max_parameter_runs:
            raise CompositionError(
                "BUDGET_EXCEEDED",
                f"parameter_runs={parameter_runs} exceeds budget {self.budget.max_parameter_runs}",
            )
        return Hypothesis(
            composition=composition,
            dataset_snapshot_id=dataset_snapshot_id,
            window_start=window_start,
            window_end=window_end,
            git_sha=git_sha,
            parameter_runs=parameter_runs,
        )

    def decide(
        self,
        hypothesis: Hypothesis,
        *,
        evidence: Mapping[str, bool],
        created_at: datetime | None = None,
    ) -> Decision:
        """Attest caller-supplied evidence and record the decision.

        This layer does not compute PIT, reproducibility, cost or OOS properties:
        the booleans are caller attestations. ``ACCEPT`` therefore means all five
        checks were supplied as booleans and are true -- not an independent
        eligibility verdict.
        """

        reasons: list[Reason] = []
        recorded: dict[str, bool] = {}
        if hypothesis.parameter_runs > self.budget.max_parameter_runs:
            reasons.append(
                Reason(
                    "BUDGET_EXCEEDED",
                    f"parameter_runs={hypothesis.parameter_runs} exceeds budget "
                    f"{self.budget.max_parameter_runs}",
                )
            )
        if len(hypothesis.composition.components) > self.budget.max_components:
            reasons.append(
                Reason(
                    "BUDGET_EXCEEDED",
                    f"composition has {len(hypothesis.composition.components)} components, "
                    f"budget is {self.budget.max_components}",
                )
            )
        for check in EVIDENCE_CHECKS:
            if check not in evidence:
                reasons.append(Reason("EVIDENCE_MISSING", f"required check not provided: {check}"))
                continue
            value = evidence[check]
            if not isinstance(value, bool):
                reasons.append(Reason("EVIDENCE_TYPE", f"{check} must be a boolean"))
                continue
            recorded[check] = value
            if not value:
                reasons.append(Reason("EVIDENCE_FAILED", f"required check failed: {check}"))
        for check in sorted(set(evidence) - set(EVIDENCE_CHECKS)):
            reasons.append(Reason("EVIDENCE_UNKNOWN", f"unknown evidence check: {check}"))

        experiment_id = _sha256(
            _canonical_json(
                {
                    "lineage_digest": hypothesis.lineage_digest,
                    "evidence_fingerprint": _evidence_fingerprint(evidence),
                    "recorded": dict(sorted(recorded.items())),
                }
            )
        )
        decision = Decision(
            status="ACCEPT" if not reasons else "REJECT",
            reasons=tuple(reasons),
            experiment_id=experiment_id,
        )
        record = ExperimentRecord(
            experiment_id=experiment_id,
            hypothesis=hypothesis,
            decision=decision,
            created_at=created_at or datetime.now(UTC),
            evidence=recorded,
        )
        try:
            self.experiments.register(record)
        except DuplicateExperimentError:
            return Decision(
                status="REJECT",
                reasons=(
                    Reason("DUPLICATE_EXPERIMENT", f"experiment already recorded: {experiment_id}"),
                ),
                experiment_id=experiment_id,
            )
        return decision


def assert_point_in_time(
    bars: Sequence[Bar],
    as_of: datetime,
    known_at: Callable[[Bar], datetime] | None = None,
) -> tuple[datetime, ...]:
    """Reject any bar whose timestamp or information is newer than ``as_of``.

    Raises :class:`LookAheadViolation` instead of silently dropping bars: silently
    truncating a series hides look-ahead defects instead of reporting them.
    """

    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise CompositionError("TIME_AWARE", "as_of must be timezone-aware")
    known = known_at or (lambda bar: bar.timestamp)
    timestamps: list[datetime] = []
    known_times: list[datetime] = []
    for index, bar in enumerate(bars):
        if index and bar.timestamp <= timestamps[-1]:
            raise LookAheadViolation(
                "BAR_ORDER",
                f"bars must be strictly increasing; bar {index} is not later than bar {index - 1}",
                f"bars[{index}]",
            )
        if bar.timestamp > as_of:
            raise LookAheadViolation(
                "FUTURE_BAR",
                f"bar {index} timestamp {bar.timestamp.isoformat()} is after "
                f"as_of {as_of.isoformat()}",
                f"bars[{index}].timestamp",
            )
        info_time = known(bar)
        if info_time.tzinfo is None or info_time.utcoffset() is None:
            raise LookAheadViolation(
                "KNOWN_AWARE",
                f"bar {index} known_at must be timezone-aware",
                f"bars[{index}].known_at",
            )
        if info_time > as_of:
            raise LookAheadViolation(
                "FUTURE_INFORMATION",
                f"bar {index} information is known at {info_time.isoformat()} "
                f"which is after as_of {as_of.isoformat()}",
                f"bars[{index}].known_at",
            )
        timestamps.append(bar.timestamp)
        known_times.append(info_time)
    return tuple(known_times)
