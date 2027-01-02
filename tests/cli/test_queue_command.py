"""End-to-end CLI tests for ``inv-man-queue`` (#1263)."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from tests.cli.test_ingest_entrypoint import (
    _SCORE_ROWS,
    _write_external_layout_bundle,
    _write_performance_workbook,
)

from inv_man_intake.cli.ingest import main as ingest_main
from inv_man_intake.workflow_validation import (
    ValidationQueueItem,
    create_queue_item,
    load_validation_queue,
    write_validation_queue,
)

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


def _write_two_item_source_queue(tmp_path: Path) -> tuple[Path, Path, str, str]:
    source_path = tmp_path / "validation-queue.json"
    review_path = tmp_path / "review-queue.json"
    item_1 = create_queue_item(
        item_id="validation:item-1",
        package_id="pkg-concurrent",
        escalation_reason="operator_confirmation_required",
    )
    item_2 = create_queue_item(
        item_id="validation:item-2",
        package_id="pkg-concurrent",
        escalation_reason="low_key_field_coverage",
    )
    write_validation_queue(source_path, [item_1, item_2])
    return source_path, review_path, item_1.item_id, item_2.item_id


def test_queue_cli_concurrent_claims_on_different_items_preserve_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic interleaved claims on distinct items must retain both owners and events."""
    from inv_man_intake.cli import queue as queue_cli

    source_path, review_path, item_1_id, item_2_id = _write_two_item_source_queue(tmp_path)
    orig_claim = queue_cli.claim_for_analyst_triage
    fired = False
    nested_rc: list[int] = []

    def interleaved_claim(
        item: ValidationQueueItem, *, analyst_id: str, note: str | None = None
    ) -> ValidationQueueItem:
        nonlocal fired
        claimed = orig_claim(item, analyst_id=analyst_id, note=note)
        if not fired and analyst_id == "analyst-1":
            fired = True
            nested_rc.append(
                queue_cli.main(
                    [
                        "claim",
                        "--queue",
                        str(source_path),
                        "--review",
                        str(review_path),
                        "--item-id",
                        item_2_id,
                        "--analyst-id",
                        "analyst-2",
                        "--note",
                        "claimed item 2",
                    ]
                )
            )
        return claimed

    monkeypatch.setattr(queue_cli, "claim_for_analyst_triage", interleaved_claim)
    rc_1 = queue_cli.main(
        [
            "claim",
            "--queue",
            str(source_path),
            "--review",
            str(review_path),
            "--item-id",
            item_1_id,
            "--analyst-id",
            "analyst-1",
            "--note",
            "claimed item 1",
        ]
    )

    assert rc_1 == 0
    assert nested_rc == [0]
    by_id = {item.item_id: item for item in load_validation_queue(review_path)}
    assert by_id[item_1_id].owner_id == "analyst-1"
    assert by_id[item_1_id].state == "in_validation"
    assert [event.action for event in by_id[item_1_id].events] == ["claim"]
    assert by_id[item_2_id].owner_id == "analyst-2"
    assert by_id[item_2_id].state == "in_validation"
    assert [event.action for event in by_id[item_2_id].events] == ["claim"]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "review-queue.json",
        "validation-queue.json",
    ]


def test_queue_cli_concurrent_claims_on_same_item_rejects_stale_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two concurrent claims on the same item must not overwrite the winning owner."""
    from inv_man_intake.cli import queue as queue_cli

    source_path, review_path, item_1_id, _item_2_id = _write_two_item_source_queue(tmp_path)
    orig_claim = queue_cli.claim_for_analyst_triage
    fired = False
    nested_rc: list[int] = []

    def interleaved_same_item_claim(
        item: ValidationQueueItem, *, analyst_id: str, note: str | None = None
    ) -> ValidationQueueItem:
        nonlocal fired
        claimed = orig_claim(item, analyst_id=analyst_id, note=note)
        if not fired and analyst_id == "analyst-1":
            fired = True
            nested_rc.append(
                queue_cli.main(
                    [
                        "claim",
                        "--queue",
                        str(source_path),
                        "--review",
                        str(review_path),
                        "--item-id",
                        item_1_id,
                        "--analyst-id",
                        "analyst-2",
                    ]
                )
            )
        return claimed

    monkeypatch.setattr(queue_cli, "claim_for_analyst_triage", interleaved_same_item_claim)
    rc_1 = queue_cli.main(
        [
            "claim",
            "--queue",
            str(source_path),
            "--review",
            str(review_path),
            "--item-id",
            item_1_id,
            "--analyst-id",
            "analyst-1",
        ]
    )

    assert nested_rc == [0]
    assert rc_1 == 1
    assert "modified concurrently" in capsys.readouterr().err
    by_id = {item.item_id: item for item in load_validation_queue(review_path)}
    assert by_id[item_1_id].owner_id == "analyst-2"
    assert len(by_id[item_1_id].events) == 1


def test_queue_cli_concurrent_transitions_preserve_disjoint_and_reject_same_item_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Interleaved transitions preserve disjoint edits and reject stale edits to the same item."""
    from inv_man_intake.cli import queue as queue_cli

    source_path, review_path, item_1_id, item_2_id = _write_two_item_source_queue(tmp_path)
    assert (
        queue_cli.main(
            [
                "claim",
                "--queue",
                str(source_path),
                "--review",
                str(review_path),
                "--item-id",
                item_1_id,
                "--analyst-id",
                "analyst-1",
            ]
        )
        == 0
    )
    assert (
        queue_cli.main(
            [
                "claim",
                "--queue",
                str(source_path),
                "--review",
                str(review_path),
                "--item-id",
                item_2_id,
                "--analyst-id",
                "analyst-2",
            ]
        )
        == 0
    )

    orig_transition = queue_cli.transition_state
    fired_disjoint = False
    nested_disjoint_rc: list[int] = []

    def interleaved_disjoint_transition(
        item: ValidationQueueItem, **kwargs: object
    ) -> ValidationQueueItem:
        nonlocal fired_disjoint
        updated = orig_transition(item, **kwargs)  # type: ignore[arg-type]
        if not fired_disjoint and item.item_id == item_1_id:
            fired_disjoint = True
            nested_disjoint_rc.append(
                queue_cli.main(
                    [
                        "transition",
                        "--queue",
                        str(source_path),
                        "--review",
                        str(review_path),
                        "--item-id",
                        item_2_id,
                        "--analyst-id",
                        "analyst-2",
                        "--to-state",
                        "awaiting_manager_response",
                    ]
                )
            )
        return updated

    monkeypatch.setattr(queue_cli, "transition_state", interleaved_disjoint_transition)
    rc_disjoint = queue_cli.main(
        [
            "transition",
            "--queue",
            str(source_path),
            "--review",
            str(review_path),
            "--item-id",
            item_1_id,
            "--analyst-id",
            "analyst-1",
            "--to-state",
            "completed",
        ]
    )
    assert rc_disjoint == 0
    assert nested_disjoint_rc == [0]
    by_id = {item.item_id: item for item in load_validation_queue(review_path)}
    assert by_id[item_1_id].state == "completed"
    assert by_id[item_2_id].state == "awaiting_manager_response"

    fired_conflict = False
    nested_conflict_rc: list[int] = []

    def interleaved_conflict_transition(
        item: ValidationQueueItem, **kwargs: object
    ) -> ValidationQueueItem:
        nonlocal fired_conflict
        updated = orig_transition(item, **kwargs)  # type: ignore[arg-type]
        if not fired_conflict and kwargs.get("actor_role") == "analyst":
            fired_conflict = True
            nested_conflict_rc.append(
                queue_cli.main(
                    [
                        "transition",
                        "--queue",
                        str(source_path),
                        "--review",
                        str(review_path),
                        "--item-id",
                        item_2_id,
                        "--analyst-id",
                        "ops-1",
                        "--actor-role",
                        "ops",
                        "--to-state",
                        "ops_review",
                    ]
                )
            )
        return updated

    monkeypatch.setattr(queue_cli, "transition_state", interleaved_conflict_transition)
    rc_conflict = queue_cli.main(
        [
            "transition",
            "--queue",
            str(source_path),
            "--review",
            str(review_path),
            "--item-id",
            item_2_id,
            "--analyst-id",
            "analyst-2",
            "--to-state",
            "in_validation",
        ]
    )
    assert nested_conflict_rc == [0]
    assert rc_conflict == 1
    assert "modified concurrently" in capsys.readouterr().err
    by_id = {item.item_id: item for item in load_validation_queue(review_path)}
    assert by_id[item_2_id].state == "ops_review"


def test_queue_cli_concurrent_claims_across_threads_and_subprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Thread-synchronized and cross-process concurrent claims preserve both claims."""
    from inv_man_intake.cli import queue as queue_cli

    # 1. Two threads synchronized at a barrier between snapshot load and commit.
    source_path, review_path, item_1_id, item_2_id = _write_two_item_source_queue(
        tmp_path / "threads"
    )
    orig_claim = queue_cli.claim_for_analyst_triage
    barrier = threading.Barrier(2, timeout=5.0)

    def barrier_claim(
        item: ValidationQueueItem, *, analyst_id: str, note: str | None = None
    ) -> ValidationQueueItem:
        claimed = orig_claim(item, analyst_id=analyst_id, note=note)
        barrier.wait()
        return claimed

    monkeypatch.setattr(queue_cli, "claim_for_analyst_triage", barrier_claim)
    results: dict[str, int] = {}

    def _run_thread(name: str, item_id: str, analyst_id: str) -> None:
        results[name] = queue_cli.main(
            [
                "claim",
                "--queue",
                str(source_path),
                "--review",
                str(review_path),
                "--item-id",
                item_id,
                "--analyst-id",
                analyst_id,
            ]
        )

    t1 = threading.Thread(target=_run_thread, args=("t1", item_1_id, "analyst-1"))
    t2 = threading.Thread(target=_run_thread, args=("t2", item_2_id, "analyst-2"))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    monkeypatch.undo()

    assert results == {"t1": 0, "t2": 0}
    by_id = {item.item_id: item for item in load_validation_queue(review_path)}
    assert by_id[item_1_id].owner_id == "analyst-1"
    assert by_id[item_2_id].owner_id == "analyst-2"

    # 2. Two independent OS processes claiming different items concurrently.
    proc_source, proc_review, proc_item_1, proc_item_2 = _write_two_item_source_queue(
        tmp_path / "procs"
    )
    p1 = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "inv_man_intake.cli.queue",
            "claim",
            "--queue",
            str(proc_source),
            "--review",
            str(proc_review),
            "--item-id",
            proc_item_1,
            "--analyst-id",
            "proc-analyst-1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p2 = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "inv_man_intake.cli.queue",
            "claim",
            "--queue",
            str(proc_source),
            "--review",
            str(proc_review),
            "--item-id",
            proc_item_2,
            "--analyst-id",
            "proc-analyst-2",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _out1, err1 = p1.communicate(timeout=15)
    _out2, err2 = p2.communicate(timeout=15)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    proc_by_id = {item.item_id: item for item in load_validation_queue(proc_review)}
    assert proc_by_id[proc_item_1].owner_id == "proc-analyst-1"
    assert proc_by_id[proc_item_2].owner_id == "proc-analyst-2"


def test_queue_cli_rejects_concurrent_review_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the review file disappears before commit, mutation fails instead of recreating it."""
    from inv_man_intake.cli import queue as queue_cli

    source_path, review_path, item_1_id, item_2_id = _write_two_item_source_queue(tmp_path)
    assert (
        queue_cli.main(
            [
                "claim",
                "--queue",
                str(source_path),
                "--review",
                str(review_path),
                "--item-id",
                item_1_id,
                "--analyst-id",
                "analyst-1",
            ]
        )
        == 0
    )

    orig_claim = queue_cli.claim_for_analyst_triage

    def unlink_during_claim(
        item: ValidationQueueItem, *, analyst_id: str, note: str | None = None
    ) -> ValidationQueueItem:
        review_path.unlink()
        return orig_claim(item, analyst_id=analyst_id, note=note)

    monkeypatch.setattr(queue_cli, "claim_for_analyst_triage", unlink_during_claim)
    rc = queue_cli.main(
        [
            "claim",
            "--queue",
            str(source_path),
            "--review",
            str(review_path),
            "--item-id",
            item_2_id,
            "--analyst-id",
            "analyst-2",
        ]
    )
    assert rc == 1
    assert "removed concurrently" in capsys.readouterr().err
    assert not review_path.exists()


def test_queue_cli_concurrent_claim_and_transition_via_symlink_preserve_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent mutations through a symlink and its target share locking and preserve the link."""
    from inv_man_intake.cli import queue as queue_cli

    source_path, review_path, item_1_id, item_2_id = _write_two_item_source_queue(tmp_path)
    symlink_review = tmp_path / "review-alias.json"
    symlink_review.symlink_to(review_path)

    assert (
        queue_cli.main(
            [
                "claim",
                "--queue",
                str(source_path),
                "--review",
                str(review_path),
                "--item-id",
                item_1_id,
                "--analyst-id",
                "analyst-1",
            ]
        )
        == 0
    )

    orig_transition = queue_cli.transition_state
    fired = False
    nested_rc: list[int] = []

    def interleaved_claim_during_transition(
        item: ValidationQueueItem, **kwargs: object
    ) -> ValidationQueueItem:
        nonlocal fired
        updated = orig_transition(item, **kwargs)  # type: ignore[arg-type]
        if not fired:
            fired = True
            nested_rc.append(
                queue_cli.main(
                    [
                        "claim",
                        "--queue",
                        str(source_path),
                        "--review",
                        str(symlink_review),
                        "--item-id",
                        item_2_id,
                        "--analyst-id",
                        "analyst-2",
                    ]
                )
            )
        return updated

    monkeypatch.setattr(queue_cli, "transition_state", interleaved_claim_during_transition)
    rc = queue_cli.main(
        [
            "transition",
            "--queue",
            str(source_path),
            "--review",
            str(review_path),
            "--item-id",
            item_1_id,
            "--analyst-id",
            "analyst-1",
            "--to-state",
            "completed",
        ]
    )

    assert rc == 0
    assert nested_rc == [0]
    assert symlink_review.is_symlink()
    assert symlink_review.resolve() == review_path.resolve()
    by_id = {item.item_id: item for item in load_validation_queue(review_path)}
    assert by_id[item_1_id].state == "completed"
    assert by_id[item_2_id].owner_id == "analyst-2"
    assert by_id[item_2_id].state == "in_validation"


def test_queue_cli_transition_enospc_returns_error_and_preserves_prior_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An ENOSPC short write during CLI save returns exit 1 and keeps prior history intact."""
    from inv_man_intake.cli import queue as queue_cli

    source_path, review_path, item_1_id, _item_2_id = _write_two_item_source_queue(tmp_path)
    assert (
        queue_cli.main(
            [
                "claim",
                "--queue",
                str(source_path),
                "--review",
                str(review_path),
                "--item-id",
                item_1_id,
                "--analyst-id",
                "analyst-1",
                "--note",
                "initial claim",
            ]
        )
        == 0
    )
    prior_bytes = review_path.read_bytes()
    orig_io_open = io.open

    class _ShortWriteENOSPC:
        def __init__(self, wrapped: Any) -> None:
            self._wrapped = wrapped

        def write(self, data: str) -> int:
            self._wrapped.write(data[:16])
            self._wrapped.flush()
            raise OSError(errno.ENOSPC, "No space left on device")

        def __getattr__(self, name: str) -> Any:
            return getattr(self._wrapped, name)

        def __enter__(self) -> _ShortWriteENOSPC:
            self._wrapped.__enter__()
            return self

        def __exit__(self, *exc: object) -> object:
            return self._wrapped.__exit__(*exc)

    def failing_open(target: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = orig_io_open(target, mode, *args, **kwargs)
        if "w" in mode:
            return _ShortWriteENOSPC(handle)
        return handle

    monkeypatch.setattr(io, "open", failing_open)
    rc = queue_cli.main(
        [
            "transition",
            "--queue",
            str(source_path),
            "--review",
            str(review_path),
            "--item-id",
            item_1_id,
            "--analyst-id",
            "analyst-1",
            "--to-state",
            "completed",
        ]
    )
    monkeypatch.undo()

    assert rc == 1
    assert "No space left on device" in capsys.readouterr().err
    assert review_path.read_bytes() == prior_bytes
    by_id = {item.item_id: item for item in load_validation_queue(review_path)}
    assert by_id[item_1_id].state == "in_validation"
    assert [event.action for event in by_id[item_1_id].events] == ["claim"]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "review-queue.json",
        "validation-queue.json",
    ]


def test_queue_cli_rejects_lock_path_colliding_with_source_queue(tmp_path: Path) -> None:
    """A derived review lock path that identifies the source queue must be rejected."""
    item_1 = create_queue_item(
        item_id="validation:lock-1",
        package_id="pkg-lock",
        escalation_reason="operator_confirmation_required",
    )

    # 1. Source queue named after the review file's lock path.
    direct_dir = tmp_path / "direct"
    direct_source = direct_dir / ".review.json.lock"
    direct_review = direct_dir / "review.json"
    write_validation_queue(direct_source, [item_1])
    direct_source_bytes = direct_source.read_bytes()

    direct_claim = _run_queue(
        [
            "claim",
            "--queue",
            str(direct_source),
            "--review",
            str(direct_review),
            "--item-id",
            item_1.item_id,
            "--analyst-id",
            "analyst-1",
        ]
    )
    assert direct_claim.returncode == 1
    assert "lock path" in direct_claim.stderr
    assert direct_source.exists()
    assert direct_source.read_bytes() == direct_source_bytes
    assert not direct_review.exists()

    # 2. Hardlink at the derived lock path pointing to the source queue.
    hl_dir = tmp_path / "hardlink"
    hl_source = hl_dir / "validation-queue.json"
    hl_review = hl_dir / "review.json"
    write_validation_queue(hl_source, [item_1])
    hl_source_bytes = hl_source.read_bytes()
    os.link(hl_source, hl_dir / ".review.json.lock")

    hl_claim = _run_queue(
        [
            "claim",
            "--queue",
            str(hl_source),
            "--review",
            str(hl_review),
            "--item-id",
            item_1.item_id,
            "--analyst-id",
            "analyst-1",
        ]
    )
    assert hl_claim.returncode == 1
    assert "lock path" in hl_claim.stderr
    assert hl_source.read_bytes() == hl_source_bytes
    assert not hl_review.exists()

    # 3. Symlink at the derived lock path pointing to the source queue during transition.
    sym_dir = tmp_path / "symlink"
    sym_source = sym_dir / "validation-queue.json"
    sym_review = sym_dir / "review.json"
    write_validation_queue(sym_source, [item_1])
    sym_source_bytes = sym_source.read_bytes()
    assert (
        _run_queue(
            [
                "claim",
                "--queue",
                str(sym_source),
                "--review",
                str(sym_review),
                "--item-id",
                item_1.item_id,
                "--analyst-id",
                "analyst-1",
            ]
        ).returncode
        == 0
    )
    (sym_dir / ".review.json.lock").symlink_to(sym_source)
    sym_transition = _run_queue(
        [
            "transition",
            "--queue",
            str(sym_source),
            "--review",
            str(sym_review),
            "--item-id",
            item_1.item_id,
            "--analyst-id",
            "analyst-1",
            "--to-state",
            "completed",
        ]
    )
    assert sym_transition.returncode == 1
    assert "lock path" in sym_transition.stderr
    assert sym_source.read_bytes() == sym_source_bytes


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and flock")
def test_queue_cli_lock_and_review_support_shared_permissions_and_readonly_stale_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock files respect shared permissions and fall back to O_RDONLY on read-only stale locks."""
    from inv_man_intake.cli import queue as queue_cli

    source_path, review_path, item_1_id, item_2_id = _write_two_item_source_queue(tmp_path)
    lock_path = review_path.parent / f".{review_path.name}.lock"
    observed_lock_modes: list[int] = []
    orig_write = queue_cli.write_validation_queue

    def record_lock_mode(path: Path, items: Any) -> None:
        observed_lock_modes.append(stat.S_IMODE(lock_path.stat().st_mode))
        orig_write(path, items)

    monkeypatch.setattr(queue_cli, "write_validation_queue", record_lock_mode)

    old_umask = os.umask(0o002)
    try:
        assert (
            queue_cli.main(
                [
                    "claim",
                    "--queue",
                    str(source_path),
                    "--review",
                    str(review_path),
                    "--item-id",
                    item_1_id,
                    "--analyst-id",
                    "analyst-1",
                ]
            )
            == 0
        )
        assert observed_lock_modes[-1] == 0o664
        assert stat.S_IMODE(review_path.stat().st_mode) == 0o664

        # Under a stricter umask, updating a group-writable review preserves 0664 on both lock and review.
        os.umask(0o022)
        assert (
            queue_cli.main(
                [
                    "transition",
                    "--queue",
                    str(source_path),
                    "--review",
                    str(review_path),
                    "--item-id",
                    item_1_id,
                    "--analyst-id",
                    "analyst-1",
                    "--to-state",
                    "completed",
                ]
            )
            == 0
        )
        assert observed_lock_modes[-1] == 0o664
        assert stat.S_IMODE(review_path.stat().st_mode) == 0o664
    finally:
        os.umask(old_umask)
        monkeypatch.undo()

    # A stale read-only lock file (cannot be opened O_RDWR) must not block a subsequent claim.
    lock_path.write_bytes(b"")
    os.chmod(lock_path, 0o444)
    assert (
        queue_cli.main(
            [
                "claim",
                "--queue",
                str(source_path),
                "--review",
                str(review_path),
                "--item-id",
                item_2_id,
                "--analyst-id",
                "analyst-2",
            ]
        )
        == 0
    )
    assert not lock_path.exists()
    by_id = {item.item_id: item for item in load_validation_queue(review_path)}
    assert by_id[item_2_id].owner_id == "analyst-2"
