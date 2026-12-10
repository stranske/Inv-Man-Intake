#!/usr/bin/env bash
set -euo pipefail

out_dir="${1:?usage: scripts/emit_returns_reference_run.sh <output-dir>}"
mkdir -p "${out_dir}"

export PYTHONPATH="${PWD}/src${PYTHONPATH:+:${PYTHONPATH}}"

# Backplane conformance workflow is synced from stranske/Workflows and installs
# only `-e .`, while production PDF ingestion requires the Doc-Lineage extra.
if [ "${CI:-}" = "true" ] && ! python -c "import doc_lineage.extract" 2>/dev/null; then
  python -m pip install -e ".[extraction-doc-lineage]"
fi

staging_dir="$(mktemp -d)"
trap 'rm -rf "${staging_dir}"' EXIT

bundle_src="tests/fixtures/intake/returns_reference_bundle.json"
extraction_root="tests/fixtures/extraction"
cp "${extraction_root}/summit_arc_investment_update_conforming.pdf" \
  "${staging_dir}/summit_arc_investment_update.pdf"
cp "${extraction_root}/summit_arc_track_record_returns.xlsx" \
  "${staging_dir}/summit_arc_track_record_returns.xlsx"

python - "${bundle_src}" "${staging_dir}/returns_reference_bundle.json" <<'PY'
import json
import sys
from pathlib import Path

source = Path(sys.argv[1])
target = Path(sys.argv[2])
payload = json.loads(source.read_text(encoding="utf-8"))
allowed = {
    "summit_arc_investment_update.pdf",
    "summit_arc_track_record_returns.xlsx",
}
payload["files"] = [
    entry
    for entry in payload["files"]
    if isinstance(entry, dict) and entry.get("file_name") in allowed
]
target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PY

python -m inv_man_intake.cli.ingest \
  "${staging_dir}/returns_reference_bundle.json" \
  --out "${out_dir}"