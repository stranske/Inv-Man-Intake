"""Headless ``inv-man-ingest`` console entry point.

Runs the deterministic intake-to-scoring pipeline for one intake bundle and
writes the run artifacts, evidence, and primary source copy to an output directory.

Invocation forms (both supported):

    inv-man-ingest <bundle.json> --out <output_dir>
    inv-man-ingest <bundle.json> --out <output_dir> --registry-db <reg.sqlite> --document-store <dir>
    python -m inv_man_intake.cli.ingest <bundle.json> --out <output_dir>
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

from inv_man_intake.run import RunResult, run_pipeline


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inv-man-ingest",
        description=(
            "Run the deterministic intake-to-scoring pipeline with zero data egress. "
            "Writes run.json, metadata.json, threshold-summary.json, explainability.json, "
            "validation-queue.json, facts.json, visual-artifacts.json, evidence-<sha256>.json files, "
            "source/<primary_file_name>, and manifest.json to the output directory."
        ),
    )
    parser.add_argument("bundle", help="Path to the intake bundle JSON file.")
    parser.add_argument(
        "--out",
        required=True,
        help="Output directory for run artifacts, evidence, and the primary source copy.",
    )
    parser.add_argument(
        "--threshold-config",
        default=None,
        metavar="PATH",
        help="Threshold YAML config path (default: repo-bundled config/extraction_thresholds.yaml).",
    )
    parser.add_argument(
        "--operator-confirmation",
        default=None,
        metavar="PATH",
        help=(
            "Operator confirmation JSON path to unlock scoring for a non-standard "
            "performance series."
        ),
    )
    parser.add_argument(
        "--registry-db",
        default=None,
        metavar="PATH",
        help=(
            "Durable mode: on-disk SQLite registry that keeps document versions and "
            "extracted-field provenance across runs. Requires --document-store."
        ),
    )
    parser.add_argument(
        "--document-store",
        default=None,
        metavar="DIR",
        help=(
            "Durable mode: filesystem document store root for submitted document bytes. "
            "Requires --registry-db."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ingest pipeline. Returns 0 on success, non-zero on failure."""

    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if (args.registry_db is None) != (args.document_store is None):
        missing = "--document-store" if args.document_store is None else "--registry-db"
        given = "--registry-db" if args.document_store is None else "--document-store"
        parser.error(f"{given} requires {missing}")

    bundle_path = Path(args.bundle)
    output_dir = Path(args.out)
    threshold_config_path = Path(args.threshold_config) if args.threshold_config else None
    operator_confirmation_path = (
        Path(args.operator_confirmation) if args.operator_confirmation else None
    )

    if not bundle_path.is_file():
        print(f"error: intake bundle not found: {bundle_path}", file=sys.stderr)
        return 2

    try:
        result = run_pipeline(
            bundle_path,
            output_dir=output_dir,
            threshold_config_path=threshold_config_path,
            operator_confirmation_path=operator_confirmation_path,
            registry_db=Path(args.registry_db) if args.registry_db else None,
            document_store_root=Path(args.document_store) if args.document_store else None,
        )
    except (ValueError, KeyError, json.JSONDecodeError, OSError, sqlite3.Error) as exc:
        print(f"error: intake run failed: {exc}", file=sys.stderr)
        return 1

    _print_summary(result=result, output_dir=output_dir)
    return 0


def _print_summary(*, result: RunResult, output_dir: Path) -> None:
    print(f"run_id: {result.run_id}")
    print(f"final_score: {result.final_score}")
    print(f"escalation: {result.escalation_state.get('reason')}")
    print(f"output_dir: {output_dir}")
    for ref in result.artifact_refs:
        print(f"artifact: {output_dir / ref}")


if __name__ == "__main__":  # pragma: no cover - module CLI shim
    raise SystemExit(main())
