"""Verify the extraction-doc-lineage extra installs a Doc-Lineage build with reference-run."""

from __future__ import annotations

import pytest


def test_extra_installs_doc_lineage_with_reference_run(
    production_extraction_extra: None,
) -> None:
    import doc_lineage.emit.reference_run as reference_run
    from doc_lineage import cli

    assert callable(reference_run.emit_reference_run)

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["reference-run", "--help"])
    assert exc_info.value.code == 0
