#!/usr/bin/env bash
set -euo pipefail

out_dir="${1:?usage: scripts/emit_real_document_run.sh <output-dir>}"
mkdir -p "${out_dir}"

export PYTHONPATH="${PWD}/src${PYTHONPATH:+:${PYTHONPATH}}"

# Backplane conformance workflow is synced from stranske/Workflows and installs
# only `-e .`, while production PDF ingestion requires the Doc-Lineage extra.
if [ "${CI:-}" = "true" ] && ! python -c "import doc_lineage.extract" 2>/dev/null; then
  python -m pip install -e ".[extraction-doc-lineage]"
fi

staging_dir="$(mktemp -d)"
trap 'rm -rf "${staging_dir}"' EXIT

fixture_root="tests/fixtures/real_documents"
cp "${fixture_root}/nj_bpea_ix_bundle.json" \
  "${fixture_root}/nj-doi-2025-01-23-bpea-ix.pdf" \
  "${staging_dir}/"

python -m inv_man_intake.cli.ingest \
  "${staging_dir}/nj_bpea_ix_bundle.json" \
  --out "${out_dir}"
