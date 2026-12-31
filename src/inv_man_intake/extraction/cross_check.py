"""Cross-check key numeric extraction fields across provider/source outputs."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from inv_man_intake.extraction.providers.base import ExtractedDocumentResult, ExtractedField
from inv_man_intake.workflow_validation import ValidationQueueItem, create_queue_item

DEFAULT_KEY_NUMERIC_FIELDS = (
    "operations.aum",
    "terms.management_fee",
    "performance.net_return_1y",
)
_NUMERIC_VALUE_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_MAGNITUDE_MULTIPLIERS = {
    "k": 1_000.0,
    "thousand": 1_000.0,
    "m": 1_000_000.0,
    "mm": 1_000_000.0,
    "million": 1_000_000.0,
    "b": 1_000_000_000.0,
    "bn": 1_000_000_000.0,
    "billion": 1_000_000_000.0,
}


@dataclass(frozen=True)
class FieldObservation:
    """One observed value for a key field from a provider/source."""

    key: str
    value: str
    source: str
    confidence: float = 0.0
    step: int | None = None
    source_doc_id: str = ""


@dataclass(frozen=True)
class FieldCrossCheck:
    """Field-level cross-check decision and escalation reason."""

    key: str
    step: int | None
    observations: tuple[FieldObservation, ...]
    accepted_value: str | None
    accepted_source: str | None
    escalate: bool
    reason: str | None


@dataclass(frozen=True)
class CrossCheckReport:
    """Cross-check summary for the configured key numeric fields."""

    fields: tuple[FieldCrossCheck, ...]

    @property
    def escalate(self) -> bool:
        """Whether any checked field requires analyst escalation."""

        return any(field.escalate for field in self.fields)

    @property
    def escalation_reasons(self) -> tuple[str, ...]:
        """Stable field-level reasons suitable for queue/escalation payloads."""

        return tuple(field.reason for field in self.fields if field.reason)


def cross_check_extraction_results(
    results: Sequence[ExtractedDocumentResult],
    *,
    key_fields: Iterable[str] = DEFAULT_KEY_NUMERIC_FIELDS,
    tolerance_percent: float | None = None,
    disable_discrepancy_check: bool = False,
) -> CrossCheckReport:
    """Cross-check key numeric fields whenever multiple provider/source values exist."""

    observations: list[FieldObservation] = []
    for result in results:
        observations.extend(_observations_from_result(result))
    return cross_check_observations(
        observations,
        key_fields=key_fields,
        tolerance_percent=tolerance_percent,
        disable_discrepancy_check=disable_discrepancy_check,
    )


def create_cross_check_queue_item(
    *,
    package_id: str,
    report: CrossCheckReport,
    item_id: str | None = None,
) -> ValidationQueueItem | None:
    """Build a validation queue item when cross-checks require escalation."""

    if not report.escalate:
        return None
    resolved_item_id = item_id or f"{package_id}:validation:extraction_cross_check"
    return create_queue_item(
        item_id=resolved_item_id,
        package_id=package_id,
        escalation_reason=";".join(report.escalation_reasons),
    )


def cross_check_observations(
    observations: Iterable[FieldObservation],
    *,
    key_fields: Iterable[str] = DEFAULT_KEY_NUMERIC_FIELDS,
    tolerance_percent: float | None = None,
    disable_discrepancy_check: bool = False,
) -> CrossCheckReport:
    """Reconcile key field observations and escalate disagreements beyond tolerance."""

    from inv_man_intake.performance.conflict_resolver import validate_percentage_threshold

    resolved_tolerance_percent = (
        _shared_default_tolerance_percent() if tolerance_percent is None else tolerance_percent
    )
    validate_percentage_threshold(resolved_tolerance_percent, name="tolerance_percent")

    keyed_fields = frozenset(key_fields)
    fields_by_key_step: dict[tuple[str, int | None], list[FieldObservation]] = {}
    for observation in observations:
        if observation.key not in keyed_fields:
            continue
        bucket_key = (observation.key, observation.step)
        fields_by_key_step.setdefault(bucket_key, []).append(observation)

    decisions: list[FieldCrossCheck] = []
    for (key, step), field_observations in fields_by_key_step.items():
        if len(field_observations) < 2:
            continue
        # Stepped fees compare across primaries; same-document multi-provider uses distinct sources.
        if (
            step is not None
            and len({_observation_source_doc_id(observation) for observation in field_observations})
            < 2
            and len({observation.source for observation in field_observations}) < 2
        ):
            continue
        decisions.append(
            _cross_check_field(
                key=key,
                step=step,
                observations=tuple(field_observations),
                tolerance_percent=resolved_tolerance_percent,
                disable_discrepancy_check=disable_discrepancy_check,
            )
        )
    return CrossCheckReport(fields=tuple(decisions))


def _observations_from_result(result: ExtractedDocumentResult) -> list[FieldObservation]:
    from inv_man_intake.extraction.providers.primary import management_fee_schedule_step

    observations: list[FieldObservation] = []
    for field in result.fields:
        schedule_step = management_fee_schedule_step(field)
        observations.append(
            FieldObservation(
                key=field.key,
                value=field.value,
                source=_field_source(result=result, field=field, step=schedule_step),
                confidence=field.confidence,
                step=schedule_step[0] if schedule_step is not None else None,
                source_doc_id=field.source_doc_id,
            )
        )
    return observations


def _field_source(
    *,
    result: ExtractedDocumentResult,
    field: ExtractedField,
    step: tuple[int, str] | None,
) -> str:
    method = field.method.strip() or result.provider_name
    base = f"{result.provider_name}:{method}:{field.source_doc_id}:p{field.source_page}"
    if step is not None:
        return f"{base}:step{step[0]}"
    return base


def _observation_source_doc_id(observation: FieldObservation) -> str:
    if observation.source_doc_id:
        return observation.source_doc_id
    source = observation.source
    page_marker = source.rfind(":p")
    if page_marker <= 0:
        return source
    prefix = source[:page_marker]
    return prefix.rsplit(":", 1)[-1]


def _cross_check_field(
    *,
    key: str,
    step: int | None,
    observations: tuple[FieldObservation, ...],
    tolerance_percent: float,
    disable_discrepancy_check: bool,
) -> FieldCrossCheck:
    parsed: list[tuple[FieldObservation, float]] = []
    parse_failures: list[str] = []
    for observation in observations:
        value = _parse_numeric_value(observation.value)
        if value is None:
            parse_failures.append(observation.source)
            continue
        parsed.append((observation, value))

    accepted = _select_accepted_observation(observations)
    if parse_failures:
        accepted = _select_accepted_observation(tuple(observation for observation, _ in parsed))
        return FieldCrossCheck(
            key=key,
            step=step,
            observations=observations,
            accepted_value=accepted.value if accepted is not None else None,
            accepted_source=accepted.source if accepted is not None else None,
            escalate=True,
            reason=f"cross_check_unparseable:{key}:{','.join(sorted(parse_failures))}",
        )

    assert accepted is not None
    if disable_discrepancy_check:
        return FieldCrossCheck(
            key=key,
            step=step,
            observations=observations,
            accepted_value=accepted.value,
            accepted_source=accepted.source,
            escalate=False,
            reason=None,
        )

    disagreement = _first_disagreement(parsed, step=step, tolerance_percent=tolerance_percent)
    if disagreement is None:
        return FieldCrossCheck(
            key=key,
            step=step,
            observations=observations,
            accepted_value=accepted.value,
            accepted_source=accepted.source,
            escalate=False,
            reason=None,
        )

    left, right, percent_difference = disagreement
    return FieldCrossCheck(
        key=key,
        step=step,
        observations=observations,
        accepted_value=accepted.value,
        accepted_source=accepted.source,
        escalate=True,
        reason=(
            f"cross_check_disagreement:{key}:"
            f"{left.source}!={right.source}:"
            f"{percent_difference:.4f}%>{tolerance_percent:.4f}%"
        ),
    )


def _select_accepted_observation(
    observations: tuple[FieldObservation, ...],
) -> FieldObservation | None:
    if not observations:
        return None
    return max(
        observations,
        key=lambda observation: (observation.confidence, observation.source, observation.value),
    )


def _first_disagreement(
    parsed: list[tuple[FieldObservation, float]],
    *,
    step: int | None,
    tolerance_percent: float,
) -> tuple[FieldObservation, FieldObservation, float] | None:
    for left_index, (left_observation, left_value) in enumerate(parsed):
        for right_observation, right_value in parsed[left_index + 1 :]:
            if (
                step is not None
                and _observation_source_doc_id(left_observation)
                == _observation_source_doc_id(right_observation)
                and left_observation.source == right_observation.source
            ):
                continue
            exceeds_tolerance, percent_difference = _values_exceed_tolerance(
                left_value,
                right_value,
                tolerance_percent=tolerance_percent,
            )
            if exceeds_tolerance:
                return left_observation, right_observation, percent_difference
    return None


def _shared_default_tolerance_percent() -> float:
    from inv_man_intake.performance.conflict_resolver import DEFAULT_ESCALATION_THRESHOLD_PERCENT

    return DEFAULT_ESCALATION_THRESHOLD_PERCENT


def _values_exceed_tolerance(
    value_a: float, value_b: float, *, tolerance_percent: float
) -> tuple[bool, float]:
    from inv_man_intake.performance.conflict_resolver import values_exceed_tolerance

    return values_exceed_tolerance(value_a, value_b, tolerance_percent=tolerance_percent)


def _parse_numeric_value(raw_value: str) -> float | None:
    normalized = raw_value.strip().casefold()
    match = _NUMERIC_VALUE_RE.search(normalized)
    if match is None:
        return None

    value = float(match.group(0).replace(",", ""))
    if not math.isfinite(value):
        return None

    suffix = normalized[match.end() :].strip()
    if suffix.startswith("%"):
        return value

    for token, multiplier in _MAGNITUDE_MULTIPLIERS.items():
        if suffix.startswith(token):
            return value * multiplier
    return value
