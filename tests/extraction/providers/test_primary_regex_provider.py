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


def test_strategy_asset_class_deliberate_break_greedy_regex_without_cap_keeps_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance gate: end-of-line capture without capping would break canonical labels."""
    from inv_man_intake.extraction.providers import primary as primary_mod

    greedy_patterns = tuple(
        (
            key,
            (
                r"strategy asset class\s*[:\-]?\s*([^\n]+)"
                if key == "strategy.asset_class"
                else pattern
            ),
        )
        for key, pattern in PrimaryRegexExtractionProvider._PATTERNS
    )
    monkeypatch.setattr(PrimaryRegexExtractionProvider, "_PATTERNS", greedy_patterns)
    monkeypatch.setattr(primary_mod, "cap_categorical_field_value", lambda _key, value: value)

    provider = PrimaryRegexExtractionProvider()
    result = provider.extract(
        source_doc_id="doc_break",
        content=b"Strategy Asset Class: macro; We trade global rates across G10\n",
    )
    fields = {field.key: field for field in result.fields}
    assert fields["strategy.asset_class"].value != "macro"
    assert "We trade" in fields["strategy.asset_class"].value
