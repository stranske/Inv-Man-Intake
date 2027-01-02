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
import contextlib
import errno
import json
import os
import stat
import sys
import threading
from collections.abc import Iterator, Sequence
from dataclasses import asdict
from pathlib import Path

from inv_man_intake.validation_queue_api import ValidationQueueQuery, list_validation_queue
from inv_man_intake.workflow_validation import (
    ValidationQueueItem,
    ValidationWorkflowError,
    claim_for_analyst_triage,
    decode_validation_queue_bytes,
    load_validation_queue,
    load_validation_queue_rows,
    transition_state,
    write_validation_queue,
)

if sys.platform == "win32":  # pragma: no cover
    import msvcrt
else:
    import fcntl


class _ProcessPathLock:
    """In-process per-path mutex with re-entrancy detection."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.owner_thread: int | None = None
        self.waiters = 0


_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[Path, _ProcessPathLock] = {}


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
    except OSError as exc:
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

    source_items, snapshot_bytes, items = _load_items_for_mutation(
        source_path=source_path,
        review_path=review_path,
    )
    original_item = _item_by_id(items, args.item_id)
    new_item = claim_for_analyst_triage(
        original_item,
        analyst_id=args.analyst_id,
        note=args.note,
    )
    _commit_item_mutation(
        source_path=source_path,
        review_path=review_path,
        source_items=source_items,
        snapshot_bytes=snapshot_bytes,
        snapshot_items=items,
        item_id=args.item_id,
        original_item=original_item,
        new_item=new_item,
    )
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
    snapshot_bytes, items = _read_review_snapshot(review_path)
    if snapshot_bytes is None or items is None:
        print(f"error: validation queue not found: {review_path}", file=sys.stderr)
        return 2
    _require_review_aligned_with_source(
        source_items=source_items,
        review_items=items,
    )
    original_item = _item_by_id(items, args.item_id)
    new_item = transition_state(
        original_item,
        actor_id=args.analyst_id,
        actor_role=args.actor_role,
        to_state=args.to_state,
        note=args.note,
    )
    _commit_item_mutation(
        source_path=source_path,
        review_path=review_path,
        source_items=source_items,
        snapshot_bytes=snapshot_bytes,
        snapshot_items=items,
        item_id=args.item_id,
        original_item=original_item,
        new_item=new_item,
    )
    return 0


def _read_review_snapshot(
    review_path: Path,
) -> tuple[bytes | None, tuple[ValidationQueueItem, ...] | None]:
    try:
        raw_bytes = review_path.read_bytes()
    except FileNotFoundError:
        return None, None
    return raw_bytes, decode_validation_queue_bytes(raw_bytes)


def _load_items_for_mutation(*, source_path: Path, review_path: Path) -> tuple[
    tuple[ValidationQueueItem, ...],
    bytes | None,
    tuple[ValidationQueueItem, ...],
]:
    source_items = load_validation_queue(source_path)
    snapshot_bytes, review_items = _read_review_snapshot(review_path)
    if snapshot_bytes is None or review_items is None:
        return source_items, None, source_items
    _require_review_aligned_with_source(
        source_items=source_items,
        review_items=review_items,
    )
    return source_items, snapshot_bytes, review_items


def _commit_item_mutation(
    *,
    source_path: Path,
    review_path: Path,
    source_items: tuple[ValidationQueueItem, ...],
    snapshot_bytes: bytes | None,
    snapshot_items: tuple[ValidationQueueItem, ...],
    item_id: str,
    original_item: ValidationQueueItem,
    new_item: ValidationQueueItem,
) -> None:
    with _review_queue_lock(source_path=source_path, review_path=review_path) as target_path:
        _reject_review_targets_source(source_path=source_path, review_path=target_path)
        current_bytes, current_items = _read_review_snapshot(target_path)
        if current_bytes == snapshot_bytes:
            base_items = snapshot_items
        else:
            if current_bytes is None or current_items is None:
                raise ValidationWorkflowError(
                    "Review queue was removed concurrently; retry the command"
                )
            _require_review_aligned_with_source(
                source_items=source_items,
                review_items=current_items,
            )
            current_target = _item_by_id(current_items, item_id)
            if current_target != original_item:
                raise ValidationWorkflowError(
                    f"Queue item '{item_id}' was modified concurrently; retry the command"
                )
            base_items = current_items
        updated = _replace_item(base_items, item_id=item_id, new_item=new_item)
        write_validation_queue(target_path, updated)


def _lock_path_for(resolved_review: Path) -> Path:
    return resolved_review.parent / f".{resolved_review.name}.lock"


@contextlib.contextmanager
def _review_queue_lock(*, source_path: Path, review_path: Path) -> Iterator[Path]:
    resolved = review_path.resolve()
    lock_path = _lock_path_for(resolved)
    _reject_path_targets_source(
        source_path=source_path,
        target_path=resolved,
        message="review path must not resolve to the source validation queue file",
    )
    _reject_path_targets_source(
        source_path=source_path,
        target_path=lock_path,
        message="review lock path must not resolve to the source validation queue file",
    )
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with _process_path_lock(resolved), _file_lock(lock_path, target_path=resolved):
        yield resolved


@contextlib.contextmanager
def _process_path_lock(lock_key: Path) -> Iterator[None]:
    thread_id = threading.get_ident()
    with _PROCESS_LOCKS_GUARD:
        entry = _PROCESS_LOCKS.get(lock_key)
        if entry is None:
            entry = _ProcessPathLock()
            _PROCESS_LOCKS[lock_key] = entry
        if entry.owner_thread == thread_id:
            raise ValidationWorkflowError(
                "Review queue is locked by an active write; retry the command"
            )
        entry.waiters += 1
    acquired = False
    try:
        entry.lock.acquire()
        acquired = True
        with _PROCESS_LOCKS_GUARD:
            entry.owner_thread = thread_id
        yield
    finally:
        with _PROCESS_LOCKS_GUARD:
            if acquired:
                entry.owner_thread = None
                entry.lock.release()
            entry.waiters -= 1
            if entry.waiters == 0:
                _PROCESS_LOCKS.pop(lock_key, None)


def _sync_lock_mode(fd: int, *, target_path: Path) -> None:
    """Keep a lock file we own at least as openable as the review file it coordinates."""
    if not hasattr(os, "fchmod"):  # pragma: no cover
        return
    try:
        target_rw = stat.S_IMODE(os.stat(target_path).st_mode) & 0o666
        fd_mode = stat.S_IMODE(os.fstat(fd).st_mode) & 0o777
    except OSError:
        return
    desired_mode = fd_mode | target_rw
    if desired_mode != fd_mode:
        with contextlib.suppress(OSError):
            os.fchmod(fd, desired_mode)


def _open_posix_lock_fd(lock_path: Path, *, target_path: Path) -> int | None:
    """Open or create a POSIX lock file without breaking multi-user contention."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | nofollow, 0o666)
    except PermissionError:
        try:
            return os.open(lock_path, os.O_RDONLY | nofollow)
        except FileNotFoundError:
            return None
    _sync_lock_mode(fd, target_path=target_path)
    return fd


@contextlib.contextmanager
def _file_lock(lock_path: Path, *, target_path: Path) -> Iterator[None]:
    if sys.platform == "win32":  # pragma: no cover
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
            with contextlib.suppress(OSError):
                lock_path.unlink()
        return

    missing_after_eperm = 0
    while True:
        fd = _open_posix_lock_fd(lock_path, target_path=target_path)
        if fd is None:
            missing_after_eperm += 1
            if missing_after_eperm > 3 or not os.access(lock_path.parent, os.W_OK):
                raise PermissionError(errno.EACCES, "Permission denied", str(lock_path))
            continue
        missing_after_eperm = 0
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                path_stat = os.lstat(lock_path)
            except FileNotFoundError:
                os.close(fd)
                continue
            fd_stat = os.fstat(fd)
            if path_stat.st_ino != fd_stat.st_ino or path_stat.st_dev != fd_stat.st_dev:
                os.close(fd)
                continue
        except BaseException:
            os.close(fd)
            raise
        break
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            lock_path.unlink()
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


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


def _reject_path_targets_source(
    *,
    source_path: Path,
    target_path: Path,
    message: str,
) -> None:
    try:
        same_path = source_path.resolve() == target_path.resolve()
    except OSError as exc:
        raise ValueError(f"cannot resolve queue paths: {exc}") from exc
    if same_path:
        raise ValueError(message)
    if source_path.exists() and target_path.exists() and source_path.samefile(target_path):
        raise ValueError(message)


def _reject_review_targets_source(*, source_path: Path, review_path: Path) -> None:
    _reject_path_targets_source(
        source_path=source_path,
        target_path=review_path,
        message="review path must not resolve to the source validation queue file",
    )
    try:
        lock_path = _lock_path_for(review_path.resolve())
    except OSError as exc:
        raise ValueError(f"cannot resolve queue paths: {exc}") from exc
    _reject_path_targets_source(
        source_path=source_path,
        target_path=lock_path,
        message="review lock path must not resolve to the source validation queue file",
    )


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
