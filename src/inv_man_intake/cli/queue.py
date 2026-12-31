"""Headless ``inv-man-queue`` console entry point.

Filter, claim, and transition validation-queue items from an ingest run while
writing workflow changes only to a separate review copy.

Invocation forms (both supported):

    inv-man-queue list --queue <run_dir>/validation-queue.json ...
    inv-man-queue claim --queue <source> --review <review_copy> --item-id ID --analyst-id ID
    inv-man-queue transition --queue <source> --review <review_copy> --item-id ID --analyst-id ID --to-state STATE
    python -m inv_man_intake.cli.queue ...
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from inv_man_intake.validation_queue_api import ValidationQueueQuery, list_validation_queue
from inv_man_intake.workflow_validation import (
    ValidationQueueItem,
    ValidationWorkflowError,
    claim_for_analyst_triage,
    load_validation_queue,
    load_validation_queue_rows,
    transition_state,
    write_validation_queue,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inv-man-queue",
        description=(
            "List, claim, and transition validation-queue items from a local ingest run. "
            "Mutations are written only to a separate review queue file; the run's "
            "validation-queue.json and manifest stay unchanged."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser(
        "list",
        help="Filter and paginate queue rows using ValidationQueueQuery.",
    )
    list_parser.add_argument(
        "--queue",
        required=True,
        metavar="PATH",
        help="Path to the run's validation-queue.json (read-only).",
    )
    list_parser.add_argument(
        "--review",
        default=None,
        metavar="PATH",
        help="Review copy to list; must exist when set (no fallback to --queue).",
    )
    _add_query_arguments(list_parser)

    claim_parser = subparsers.add_parser(
        "claim",
        help="Claim a pending_triage item and save the full queue to the review copy.",
    )
    claim_parser.add_argument("--queue", required=True, metavar="PATH", help="Source queue file.")
    claim_parser.add_argument(
        "--review",
        required=True,
        metavar="PATH",
        help="Separate review queue file (must not resolve to the source queue path).",
    )
    claim_parser.add_argument("--item-id", required=True, help="Queue item id to claim.")
    claim_parser.add_argument("--analyst-id", required=True, help="Analyst id recorded as owner.")
    claim_parser.add_argument("--note", default=None, help="Optional claim note.")

    transition_parser = subparsers.add_parser(
        "transition",
        help="Apply a workflow state transition on the review copy.",
    )
    transition_parser.add_argument(
        "--queue",
        required=True,
        metavar="PATH",
        help="Source run queue (read-only; guards the review path).",
    )
    transition_parser.add_argument(
        "--review",
        required=True,
        metavar="PATH",
        help="Review queue file (must not resolve to the source queue path).",
    )
    transition_parser.add_argument("--item-id", required=True, help="Queue item id to transition.")
    transition_parser.add_argument(
        "--analyst-id",
        required=True,
        help="Current owner analyst id (or ops actor when --actor-role ops).",
    )
    transition_parser.add_argument(
        "--actor-role",
        default="analyst",
        choices=("analyst", "ops"),
        help="Actor role applying the transition (default: analyst).",
    )
    transition_parser.add_argument(
        "--to-state",
        required=True,
        metavar="STATE",
        help="Target validation state.",
    )
    transition_parser.add_argument("--note", default=None, help="Optional transition note.")
    return parser


def _add_query_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state",
        action="append",
        default=[],
        metavar="STATE",
        help="Filter to state(s); repeat for multiple states.",
    )
    parser.add_argument("--owner-role", action="append", default=[], metavar="ROLE")
    parser.add_argument("--owner-id", default=None)
    parser.add_argument("--package-id", default=None)
    parser.add_argument("--escalation-contains", default=None)
    parser.add_argument("--updated-after", default=None)
    parser.add_argument("--updated-before", default=None)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument(
        "--sort-by",
        default="updated_at",
        choices=("updated_at", "state", "owner_id"),
    )
    parser.add_argument(
        "--sort-direction",
        default="desc",
        choices=("asc", "desc"),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "list":
            return _cmd_list(args)
        if args.command == "claim":
            return _cmd_claim(args)
        return _cmd_transition(args)
    except ValidationWorkflowError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _cmd_list(args: argparse.Namespace) -> int:
    queue_path = Path(args.queue)
    review_path = Path(args.review) if args.review is not None else None
    if review_path is not None:
        if not review_path.is_file():
            print(f"error: review queue not found: {review_path}", file=sys.stderr)
            return 2
        read_path = review_path
    else:
        read_path = queue_path
        if not read_path.is_file():
            print(f"error: validation queue not found: {read_path}", file=sys.stderr)
            return 2

    query = ValidationQueueQuery(
        states=tuple(args.state),
        owner_roles=tuple(args.owner_role),
        owner_id=args.owner_id,
        package_id=args.package_id,
        escalation_reason_contains=args.escalation_contains,
        updated_after=args.updated_after,
        updated_before=args.updated_before,
        limit=args.limit,
        offset=args.offset,
        sort_by=args.sort_by,
        sort_direction=args.sort_direction,
    )
    page = list_validation_queue(load_validation_queue_rows(read_path), query=query)
    payload = {
        "items": [asdict(row) for row in page.items],
        "total": page.total,
        "limit": page.limit,
        "offset": page.offset,
    }
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _cmd_claim(args: argparse.Namespace) -> int:
    source_path = Path(args.queue)
    review_path = Path(args.review)
    _reject_review_targets_source(source_path=source_path, review_path=review_path)
    if not source_path.is_file():
        print(f"error: validation queue not found: {source_path}", file=sys.stderr)
        return 2

    items = _load_items_for_mutation(source_path=source_path, review_path=review_path)
    updated = _replace_item(
        items,
        item_id=args.item_id,
        new_item=claim_for_analyst_triage(
            _item_by_id(items, args.item_id),
            analyst_id=args.analyst_id,
            note=args.note,
        ),
    )
    write_validation_queue(review_path, updated)
    return 0


def _cmd_transition(args: argparse.Namespace) -> int:
    source_path = Path(args.queue)
    review_path = Path(args.review)
    _reject_review_targets_source(source_path=source_path, review_path=review_path)
    if not source_path.is_file():
        print(f"error: validation queue not found: {source_path}", file=sys.stderr)
        return 2
    if not review_path.is_file():
        print(f"error: validation queue not found: {review_path}", file=sys.stderr)
        return 2

    source_items = load_validation_queue(source_path)
    items = load_validation_queue(review_path)
    _require_review_aligned_with_source(
        source_items=source_items,
        review_items=items,
    )
    updated = _replace_item(
        items,
        item_id=args.item_id,
        new_item=transition_state(
            _item_by_id(items, args.item_id),
            actor_id=args.analyst_id,
            actor_role=args.actor_role,
            to_state=args.to_state,
            note=args.note,
        ),
    )
    write_validation_queue(review_path, updated)
    return 0


def _load_items_for_mutation(
    *, source_path: Path, review_path: Path
) -> tuple[ValidationQueueItem, ...]:
    source_items = load_validation_queue(source_path)
    if not review_path.is_file():
        return source_items
    review_items = load_validation_queue(review_path)
    _require_review_aligned_with_source(
        source_items=source_items,
        review_items=review_items,
    )
    return review_items


def _queue_item_baseline(item: ValidationQueueItem) -> tuple[object, ...]:
    return (
        item.item_id,
        item.package_id,
        item.escalation_reason,
        item.created_at,
        item.details,
        item.document_id,
    )


def _require_review_aligned_with_source(
    *,
    source_items: Sequence[ValidationQueueItem],
    review_items: Sequence[ValidationQueueItem],
) -> None:
    source_by_id = {item.item_id: item for item in source_items}
    review_by_id = {item.item_id: item for item in review_items}
    if source_by_id.keys() != review_by_id.keys():
        raise ValueError("review file does not match the source validation queue")
    for item_id, source_item in source_by_id.items():
        if _queue_item_baseline(source_item) != _queue_item_baseline(review_by_id[item_id]):
            raise ValueError("review file does not match the source validation queue")


def _reject_review_targets_source(*, source_path: Path, review_path: Path) -> None:
    try:
        same_path = source_path.resolve() == review_path.resolve()
    except OSError as exc:
        raise ValueError(f"cannot resolve queue paths: {exc}") from exc
    if same_path:
        raise ValueError("review path must not resolve to the source validation queue file")
    if source_path.is_file() and review_path.is_file() and source_path.samefile(review_path):
        raise ValueError("review path must not resolve to the source validation queue file")


def _item_by_id(items: Sequence[ValidationQueueItem], item_id: str) -> ValidationQueueItem:
    for item in items:
        if item.item_id == item_id:
            return item
    raise ValueError(f"queue item not found: {item_id}")


def _replace_item(
    items: Sequence[ValidationQueueItem],
    *,
    item_id: str,
    new_item: ValidationQueueItem,
) -> tuple[ValidationQueueItem, ...]:
    replaced = False
    updated: list[ValidationQueueItem] = []
    for item in items:
        if item.item_id == item_id:
            updated.append(new_item)
            replaced = True
        else:
            updated.append(item)
    if not replaced:
        raise ValueError(f"queue item not found: {item_id}")
    return tuple(updated)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
