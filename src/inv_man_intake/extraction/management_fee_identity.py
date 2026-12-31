"""Shared management-fee schedule step identity helpers (non-provider consumers)."""

from __future__ import annotations

import json

from inv_man_intake.extraction.providers.base import ExtractedField

MANAGEMENT_FEE_STEP_KIND_PREFIX = "management-fee-schedule-step:"


def management_fee_schedule_step(field: ExtractedField) -> tuple[int, str] | None:
    """Return ``(step_index, step_label)`` when ``field`` carries schedule metadata."""

    metadata = field.snippet_metadata
    if metadata is None or not metadata.kind.startswith(MANAGEMENT_FEE_STEP_KIND_PREFIX):
        return None
    payload = json.loads(metadata.kind.removeprefix(MANAGEMENT_FEE_STEP_KIND_PREFIX))
    step = payload.get("step")
    label = payload.get("label")
    if not isinstance(step, int) or step < 0 or not isinstance(label, str) or not label.strip():
        return None
    return step, label.strip()


def management_fee_dedup_key(field: ExtractedField) -> str:
    """Stable deduplication key that keeps each schedule step distinct."""

    step = management_fee_schedule_step(field)
    if step is not None:
        return f"{field.key}:{step[0]}"
    return str(field.key)
