"""End-to-end CLI tests for ``inv-man-queue`` (#1263)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from tests.cli.test_ingest_entrypoint import (
    _SCORE_ROWS,
    _write_external_layout_bundle,
    _write_performance_workbook,
)

from inv_man_intake.cli.ingest import main as ingest_main
from inv_man_intake.workflow_validation import load_validation_queue

_SCORE_ROWS_EUR = [(as_of, value, "net", "EUR") for as_of, value in _SCORE_ROWS]


def _write_eur_escalating_bundle(tmp_path: Path) -> Path:
    bundle_path = _write_external_layout_bundle(tmp_path / "bundle-eur-escalation")
    _write_performance_workbook(
        bundle_path.parent / "summit_arc_track_record.xlsx",
        _SCORE_ROWS_EUR,
        include_return_basis=True,
        include_currency=True,
    )
    pdf_path = bundle_path.parent / "summit_arc_investment_update.pdf"
    pdf_path.write_bytes(pdf_path.read_bytes().replace(b"$1.2bn", b"\x801.2bn"))
    return bundle_path


def _run_queue(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "inv_man_intake.cli.queue", *argv],
        capture_output=True,
        text=True,
        check=False,
    )


def _ingest_escalating_run(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, object]]:
    from tests.conftest import ensure_extraction_doc_lineage

    ensure_extraction_doc_lineage()
    bundle = _write_eur_escalating_bundle(tmp_path)
    output_dir = tmp_path / "run-out"
    assert ingest_main([str(bundle), "--out", str(output_dir)]) == 0
    run = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    queue_file = output_dir / "validation-queue.json"
    manifest_file = output_dir / "manifest.json"
    assert len(load_validation_queue(queue_file)) >= 2
    return output_dir, queue_file, manifest_file, run


def test_queue_cli_lists_claims_and_completes_without_touching_run_queue(tmp_path: Path) -> None:
    output_dir, queue_file, manifest_file, run = _ingest_escalating_run(tmp_path)
    source_queue_bytes = queue_file.read_bytes()
    source_manifest_bytes = manifest_file.read_bytes()
    queue_entry = next(
        row
        for row in json.loads(manifest_file.read_text(encoding="utf-8"))["artifacts"]
        if row["name"] == "validation-queue.json"
    )
    review_path = tmp_path / "review-queue.json"
    package_id = str(run["inputs"]["package_id"])

    list_result = _run_queue(
        [
            "list",
            "--queue",
            str(queue_file),
            "--package-id",
            package_id,
            "--state",
            "pending_triage",
        ]
    )
    assert list_result.returncode == 0, list_result.stderr
    listed = json.loads(list_result.stdout)
    assert listed["total"] >= 2
    target_reason = "operator_confirmation_required"
    target_item = next(
        item
        for item in load_validation_queue(queue_file)
        if item.escalation_reason == target_reason
    )
    other_item = next(
        item
        for item in load_validation_queue(queue_file)
        if item.escalation_reason != target_reason
    )

    claim_result = _run_queue(
        [
            "claim",
            "--queue",
            str(queue_file),
            "--review",
            str(review_path),
            "--item-id",
            target_item.item_id,
            "--analyst-id",
            "explicit-owner",
            "--note",
            "Review started",
        ]
    )
    assert claim_result.returncode == 0, claim_result.stderr
    assert queue_file.read_bytes() == source_queue_bytes
    assert manifest_file.read_bytes() == source_manifest_bytes

    claimed = next(
        item for item in load_validation_queue(review_path) if item.item_id == target_item.item_id
    )
    assert claimed.owner_id == "explicit-owner"
    assert claimed.state == "in_validation"
    assert len(claimed.events) == 1 and claimed.events[0].action == "claim"

    transition_result = _run_queue(
        [
            "transition",
            "--queue",
            str(queue_file),
            "--review",
            str(review_path),
            "--item-id",
            target_item.item_id,
            "--analyst-id",
            "explicit-owner",
            "--to-state",
            "completed",
            "--note",
            "Evidence verified",
        ]
    )
    assert transition_result.returncode == 0, transition_result.stderr
    assert queue_file.read_bytes() == source_queue_bytes
    assert manifest_file.read_bytes() == source_manifest_bytes

    completed = next(
        item for item in load_validation_queue(review_path) if item.item_id == target_item.item_id
    )
    assert completed.owner_id == "explicit-owner"
    assert completed.state == "completed"
    assert [event.action for event in completed.events] == ["claim", "state_transition"]
    assert [event.note for event in completed.events] == ["Review started", "Evidence verified"]

    unchanged_other = next(
        item for item in load_validation_queue(review_path) if item.item_id == other_item.item_id
    )
    assert unchanged_other == other_item

    completed_list = _run_queue(
        [
            "list",
            "--queue",
            str(queue_file),
            "--review",
            str(review_path),
            "--package-id",
            package_id,
            "--state",
            "completed",
        ]
    )
    assert completed_list.returncode == 0, completed_list.stderr
    assert json.loads(completed_list.stdout)["total"] == 1

    assert queue_entry["sha256"] == hashlib.sha256(source_queue_bytes).hexdigest()
    assert queue_entry["bytes"] == len(source_queue_bytes)


def test_queue_cli_rejects_invalid_claim_transition_and_source_overwrite(tmp_path: Path) -> None:
    _output_dir, queue_file, manifest_file, _run = _ingest_escalating_run(tmp_path)
    source_queue_bytes = queue_file.read_bytes()
    source_manifest_bytes = manifest_file.read_bytes()
    target_item = next(
        item
        for item in load_validation_queue(queue_file)
        if item.escalation_reason == "operator_confirmation_required"
    )
    review_path = tmp_path / "review-queue.json"

    overwrite = _run_queue(
        [
            "claim",
            "--queue",
            str(queue_file),
            "--review",
            str(queue_file),
            "--item-id",
            target_item.item_id,
            "--analyst-id",
            "explicit-owner",
        ]
    )
    assert overwrite.returncode != 0
    assert queue_file.read_bytes() == source_queue_bytes
    assert manifest_file.read_bytes() == source_manifest_bytes

    assert (
        _run_queue(
            [
                "claim",
                "--queue",
                str(queue_file),
                "--review",
                str(review_path),
                "--item-id",
                target_item.item_id,
                "--analyst-id",
                "explicit-owner",
            ]
        ).returncode
        == 0
    )

    second_claim = _run_queue(
        [
            "claim",
            "--queue",
            str(queue_file),
            "--review",
            str(review_path),
            "--item-id",
            target_item.item_id,
            "--analyst-id",
            "other-analyst",
        ]
    )
    assert second_claim.returncode != 0
    assert queue_file.read_bytes() == source_queue_bytes
    assert manifest_file.read_bytes() == source_manifest_bytes

    invalid_transition = _run_queue(
        [
            "transition",
            "--queue",
            str(queue_file),
            "--review",
            str(review_path),
            "--item-id",
            target_item.item_id,
            "--analyst-id",
            "explicit-owner",
            "--to-state",
            "pending_triage",
        ]
    )
    assert invalid_transition.returncode != 0
    claimed_only = next(
        item for item in load_validation_queue(review_path) if item.item_id == target_item.item_id
    )
    assert claimed_only.state == "in_validation"
    assert queue_file.read_bytes() == source_queue_bytes
    assert manifest_file.read_bytes() == source_manifest_bytes


def test_queue_cli_rejects_hardlink_review_on_claim_and_transition(tmp_path: Path) -> None:
    _output_dir, queue_file, manifest_file, _run = _ingest_escalating_run(tmp_path)
    source_queue_bytes = queue_file.read_bytes()
    source_manifest_bytes = manifest_file.read_bytes()
    target_item = next(
        item
        for item in load_validation_queue(queue_file)
        if item.escalation_reason == "operator_confirmation_required"
    )
    hardlink_review = tmp_path / "hardlink-review-queue.json"
    os.link(queue_file, hardlink_review)

    hardlink_claim = _run_queue(
        [
            "claim",
            "--queue",
            str(queue_file),
            "--review",
            str(hardlink_review),
            "--item-id",
            target_item.item_id,
            "--analyst-id",
            "explicit-owner",
        ]
    )
    assert hardlink_claim.returncode != 0
    assert queue_file.read_bytes() == source_queue_bytes
    assert manifest_file.read_bytes() == source_manifest_bytes

    review_path = tmp_path / "review-queue.json"
    assert (
        _run_queue(
            [
                "claim",
                "--queue",
                str(queue_file),
                "--review",
                str(review_path),
                "--item-id",
                target_item.item_id,
                "--analyst-id",
                "explicit-owner",
            ]
        ).returncode
        == 0
    )

    hardlink_transition = _run_queue(
        [
            "transition",
            "--queue",
            str(queue_file),
            "--review",
            str(hardlink_review),
            "--item-id",
            target_item.item_id,
            "--analyst-id",
            "explicit-owner",
            "--to-state",
            "completed",
        ]
    )
    assert hardlink_transition.returncode != 0
    assert queue_file.read_bytes() == source_queue_bytes
    assert manifest_file.read_bytes() == source_manifest_bytes


def test_queue_cli_rejects_mismatched_review_and_source_overwrite_via_transition(
    tmp_path: Path,
) -> None:
    _run_dir_a, queue_a, _manifest_a, _run_a = _ingest_escalating_run(tmp_path / "run-a")
    run_b_dir, queue_b, manifest_b, _run_b = _ingest_escalating_run(tmp_path / "run-b")
    source_b_bytes = queue_b.read_bytes()
    source_manifest_b = manifest_b.read_bytes()
    item_b = next(item for item in load_validation_queue(queue_b))

    stale_review = tmp_path / "stale-review.json"
    assert (
        _run_queue(
            [
                "claim",
                "--queue",
                str(queue_a),
                "--review",
                str(stale_review),
                "--item-id",
                next(item for item in load_validation_queue(queue_a)).item_id,
                "--analyst-id",
                "explicit-owner",
            ]
        ).returncode
        == 0
    )

    stale_claim = _run_queue(
        [
            "claim",
            "--queue",
            str(queue_b),
            "--review",
            str(stale_review),
            "--item-id",
            item_b.item_id,
            "--analyst-id",
            "explicit-owner",
        ]
    )
    assert stale_claim.returncode != 0
    assert queue_b.read_bytes() == source_b_bytes
    assert manifest_b.read_bytes() == source_manifest_b

    review_b = tmp_path / "review-b.json"
    assert (
        _run_queue(
            [
                "claim",
                "--queue",
                str(queue_b),
                "--review",
                str(review_b),
                "--item-id",
                item_b.item_id,
                "--analyst-id",
                "explicit-owner",
            ]
        ).returncode
        == 0
    )

    transition_on_run_queue = _run_queue(
        [
            "transition",
            "--queue",
            str(queue_b),
            "--review",
            str(queue_b),
            "--item-id",
            item_b.item_id,
            "--analyst-id",
            "explicit-owner",
            "--to-state",
            "completed",
        ]
    )
    assert transition_on_run_queue.returncode != 0
    assert queue_b.read_bytes() == source_b_bytes
    assert manifest_b.read_bytes() == source_manifest_b

    missing_review_list = _run_queue(
        [
            "list",
            "--queue",
            str(queue_b),
            "--review",
            str(run_b_dir / "no-such-review.json"),
        ]
    )
    assert missing_review_list.returncode != 0


def test_queue_cli_deliberate_break_without_claim_persists_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deliberate-break guard: claim must update the review copy, not only list."""
    from inv_man_intake.cli import queue as queue_cli

    _output_dir, queue_file, _manifest_file, _run = _ingest_escalating_run(tmp_path)
    target_item = next(item for item in load_validation_queue(queue_file))
    review_path = tmp_path / "review-queue.json"

    def reject_claim(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("claim must run before review is written")

    monkeypatch.setattr(queue_cli, "claim_for_analyst_triage", reject_claim)
    with pytest.raises(AssertionError):
        queue_cli.main(
            [
                "claim",
                "--queue",
                str(queue_file),
                "--review",
                str(review_path),
                "--item-id",
                target_item.item_id,
                "--analyst-id",
                "explicit-owner",
            ]
        )
    assert not review_path.exists()
