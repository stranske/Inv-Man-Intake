"""Primary-regex provider tests living alongside other provider adapters."""

from __future__ import annotations

import pytest

from inv_man_intake.extraction.providers.primary import PrimaryRegexExtractionProvider


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("macro We trade global rates", "macro"),
        ("macro; We trade global rates", "macro"),
        ("Equity page 99", "Equity"),
    ],
)
def test_primary_provider_caps_strategy_asset_class_before_prose(raw: str, expected: str) -> None:
    provider = PrimaryRegexExtractionProvider()
    result = provider.extract(
        source_doc_id="doc_asset_class",
        content=f"Strategy asset class: {raw}\n".encode(),
    )
    fields = {field.key: field for field in result.fields}
    assert fields["strategy.asset_class"].value == expected
