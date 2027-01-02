"""Tests for asset-class scoring weight configuration."""

from __future__ import annotations

import re
import shutil
import tomllib
from pathlib import Path

import pytest

from inv_man_intake.scoring import weights as weights_module
from inv_man_intake.scoring.contracts import ScoreComponent, ScoreSubmission
from inv_man_intake.scoring.engine import compute_score, default_weights_by_asset_class
from inv_man_intake.scoring.weights import (
    ASSET_CLASS_ALIASES,
    COMPONENT_NAMES,
    LAUNCH_ASSET_CLASSES,
    get_weight_set,
    load_weight_registry,
    normalize_asset_class,
    weights_by_asset_class_for,
    weights_for_registry,
)

EXPECTED_V1_LAUNCH_ASSET_CLASSES = (
    "equity_market_neutral",
    "quant",
    "multi_strat",
    "credit_long_short",
    "macro",
    "trend_following",
    "credit_relative_value",
    "activist",
)
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCORING_WEIGHTS_RUNBOOK = _REPO_ROOT / "docs" / "runbooks" / "scoring_weights.md"
_PLAN_V1_DOC = _REPO_ROOT / "docs" / "INV_MAN_INTAKE_PLAN_V1.md"
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_RATIONALE_TOKEN_RE = re.compile(r"`([a-z_]+)`|\((\d+\.\d+)(?: each)?\)")


def _write_weight_file(
    directory: Path,
    *,
    asset_class: str,
    weights_block: str,
    version: str = "v1",
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{asset_class}.toml").write_text(
        "\n".join(
            [
                f'asset_class = "{asset_class}"',
                f'version = "{version}"',
                "",
                "[weights]",
                weights_block,
                "",
            ]
        ),
        encoding="utf-8",
    )


def _valid_weights_block() -> str:
    return "\n".join(
        [
            "performance_consistency = 0.20",
            "risk_adjusted_returns = 0.20",
            "operational_quality = 0.20",
            "transparency = 0.20",
            "team_experience = 0.20",
        ]
    )


def test_load_weight_registry_returns_all_launch_asset_classes() -> None:
    registry = load_weight_registry()

    assert set(registry) == set(LAUNCH_ASSET_CLASSES)
    for asset_class in LAUNCH_ASSET_CLASSES:
        weight_set = registry[asset_class]
        assert weight_set.asset_class == asset_class
        assert weight_set.version == "v1"
        assert set(weight_set.weights) == set(COMPONENT_NAMES)
        assert sum(weight_set.weights.values()) == pytest.approx(1.0)


def test_default_weight_fallback_matches_toml_registry() -> None:
    registry = load_weight_registry()

    assert default_weights_by_asset_class() == {
        asset_class: dict(weight_set.weights) for asset_class, weight_set in registry.items()
    }


@pytest.mark.parametrize("asset_class", ["macro", " Macro "])
def test_default_compute_score_uses_changed_toml_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asset_class: str
) -> None:
    config_dir = tmp_path / "scoring_weights"
    shutil.copytree(weights_module.DEFAULT_CONFIG_DIR, config_dir)
    macro_path = config_dir / "macro.toml"
    payload = tomllib.loads(macro_path.read_text(encoding="utf-8"))
    weights = payload["weights"]
    # Shift weight while preserving a valid sum, independently of TOML formatting.
    shift = weights["team_experience"] / 2
    weights["team_experience"] -= shift
    weights["performance_consistency"] += shift
    _write_weight_file(
        config_dir,
        asset_class="macro",
        weights_block="\n".join(f"{name} = {value!r}" for name, value in weights.items()),
        version=payload["version"],
    )
    monkeypatch.setattr(weights_module, "DEFAULT_CONFIG_DIR", config_dir)
    submission = ScoreSubmission(
        manager_id="mgr_registry_defaults",
        asset_class=asset_class,
        components=tuple(
            ScoreComponent(name, 1.0 if name == "team_experience" else 0.0)
            for name in COMPONENT_NAMES
        ),
    )

    result = compute_score(submission)

    assert result.asset_class == "macro"
    assert result.contributions["team_experience"] == pytest.approx(weights["team_experience"])
    assert result.base_score == pytest.approx(weights["team_experience"])
    assert result.final_score == result.base_score
    assert default_weights_by_asset_class() == weights_for_registry(config_dir=config_dir)


def test_explicit_weights_do_not_load_default_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit_weights = weights_for_registry()
    monkeypatch.setattr(weights_module, "DEFAULT_CONFIG_DIR", tmp_path / "missing")
    submission = ScoreSubmission(
        manager_id="mgr_explicit_weights",
        asset_class="macro",
        components=tuple(ScoreComponent(name, 1.0) for name in COMPONENT_NAMES),
    )

    assert compute_score(submission, weights_by_asset_class=explicit_weights).final_score == 1.0


def test_weight_registry_adapter_changes_compute_score_when_toml_changes(tmp_path: Path) -> None:
    config_dir = tmp_path / "scoring_weights"
    for asset_class in LAUNCH_ASSET_CLASSES:
        weights_block = _valid_weights_block()
        if asset_class == "credit_long_short":
            weights_block = "\n".join(
                [
                    "performance_consistency = 1.00",
                    "risk_adjusted_returns = 0.00",
                    "operational_quality = 0.00",
                    "transparency = 0.00",
                    "team_experience = 0.00",
                ]
            )
        _write_weight_file(config_dir, asset_class=asset_class, weights_block=weights_block)

    result = compute_score(
        ScoreSubmission(
            manager_id="mgr_001",
            asset_class="credit",
            components=(
                ScoreComponent("performance_consistency", 0.80),
                ScoreComponent("risk_adjusted_returns", 0.60),
                ScoreComponent("operational_quality", 0.90),
                ScoreComponent("transparency", 0.70),
                ScoreComponent("team_experience", 0.50),
            ),
        ),
        weights_by_asset_class=weights_by_asset_class_for("credit", config_dir=config_dir),
    )

    assert result.asset_class == "credit_long_short"
    assert result.final_score == pytest.approx(0.80)
    assert result.contributions["performance_consistency"] == pytest.approx(0.80)
    assert result.contributions["risk_adjusted_returns"] == pytest.approx(0.00)


def test_launch_asset_class_catalog_matches_v1_approved_classes() -> None:
    assert LAUNCH_ASSET_CLASSES == EXPECTED_V1_LAUNCH_ASSET_CLASSES

    registry = load_weight_registry()
    for asset_class in EXPECTED_V1_LAUNCH_ASSET_CLASSES:
        assert asset_class in registry


def test_get_weight_set_returns_requested_asset_class() -> None:
    weight_set = get_weight_set("equity_market_neutral")
    assert weight_set.asset_class == "equity_market_neutral"
    assert len(weight_set.ordered_weights()) == len(COMPONENT_NAMES)
    with pytest.raises(TypeError):
        weight_set.weights["performance_consistency"] = 0.9


def test_asset_class_aliases_resolve_to_launch_classes() -> None:
    assert normalize_asset_class("equity") == "equity_market_neutral"
    assert normalize_asset_class("long-short-equity") == "equity_market_neutral"
    assert normalize_asset_class("multi_strategy") == "multi_strat"
    assert normalize_asset_class("credit") == "credit_long_short"
    assert set(ASSET_CLASS_ALIASES.values()).issubset(set(LAUNCH_ASSET_CLASSES))
    assert get_weight_set("multi_asset").asset_class == "multi_strat"


def test_unknown_asset_class_rejected_with_launch_class_hint() -> None:
    with pytest.raises(
        ValueError,
        match=(
            "unknown asset class: real_assets; expected canonical one of: .*; accepted aliases: .*"
        ),
    ):
        normalize_asset_class("real_assets")


def test_load_weight_registry_rejects_missing_launch_asset_class(tmp_path: Path) -> None:
    config_dir = tmp_path / "scoring_weights"
    for asset_class in LAUNCH_ASSET_CLASSES[:-1]:
        _write_weight_file(
            config_dir, asset_class=asset_class, weights_block=_valid_weights_block()
        )

    with pytest.raises(ValueError, match="missing launch asset class config"):
        load_weight_registry(config_dir)


def test_load_weight_registry_rejects_path_that_is_not_directory(tmp_path: Path) -> None:
    not_a_directory = tmp_path / "weights.toml"
    not_a_directory.write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="is not a directory"):
        load_weight_registry(not_a_directory)


def test_load_weight_registry_rejects_missing_component_weights(tmp_path: Path) -> None:
    config_dir = tmp_path / "scoring_weights"
    weights_block = "\n".join(
        [
            "performance_consistency = 0.40",
            "risk_adjusted_returns = 0.40",
            "operational_quality = 0.20",
            "transparency = 0.00",
        ]
    )
    for asset_class in LAUNCH_ASSET_CLASSES:
        _write_weight_file(config_dir, asset_class=asset_class, weights_block=weights_block)

    with pytest.raises(ValueError, match="missing weight"):
        load_weight_registry(config_dir)


@pytest.mark.parametrize("component", COMPONENT_NAMES)
@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_load_weight_registry_rejects_non_finite_weight(
    tmp_path: Path, component: str, value: str
) -> None:
    config_dir = tmp_path / "scoring_weights"
    for asset_class in LAUNCH_ASSET_CLASSES:
        weights_block = _valid_weights_block()
        if asset_class == "macro":
            weights_block = weights_block.replace(f"{component} = 0.20", f"{component} = {value}")
        _write_weight_file(config_dir, asset_class=asset_class, weights_block=weights_block)

    with pytest.raises(ValueError, match=f"macro.toml: weight '{component}' must be finite"):
        load_weight_registry(config_dir)


def test_load_weight_registry_rejects_sum_not_equal_to_one(tmp_path: Path) -> None:
    config_dir = tmp_path / "scoring_weights"
    bad_total = "\n".join(
        [
            "performance_consistency = 0.25",
            "risk_adjusted_returns = 0.25",
            "operational_quality = 0.25",
            "transparency = 0.25",
            "team_experience = 0.10",
        ]
    )
    for asset_class in LAUNCH_ASSET_CLASSES:
        _write_weight_file(config_dir, asset_class=asset_class, weights_block=bad_total)

    with pytest.raises(ValueError, match="weights must sum to 1.0"):
        load_weight_registry(config_dir)


def test_load_weight_registry_rejects_unknown_component_key(tmp_path: Path) -> None:
    config_dir = tmp_path / "scoring_weights"
    unknown_component = "\n".join(
        [
            "performance_consistency = 0.25",
            "risk_adjusted_returns = 0.20",
            "operational_quality = 0.20",
            "transparency = 0.15",
            "team_experience = 0.10",
            "non_core_bonus = 0.10",
        ]
    )
    for asset_class in LAUNCH_ASSET_CLASSES:
        _write_weight_file(config_dir, asset_class=asset_class, weights_block=unknown_component)

    with pytest.raises(ValueError, match="unknown weight"):
        load_weight_registry(config_dir)


def test_load_weight_registry_rejects_asset_class_filename_mismatch(tmp_path: Path) -> None:
    config_dir = tmp_path / "scoring_weights"
    for asset_class in LAUNCH_ASSET_CLASSES:
        _write_weight_file(
            config_dir, asset_class=asset_class, weights_block=_valid_weights_block()
        )
    (config_dir / "equity.toml").write_text(
        "\n".join(
            [
                'asset_class = "credit"',
                'version = "v1"',
                "",
                "[weights]",
                _valid_weights_block(),
                "",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="does not match filename stem"):
        load_weight_registry(config_dir)


def test_load_weight_registry_rejects_non_launch_asset_class_file(tmp_path: Path) -> None:
    config_dir = tmp_path / "scoring_weights"
    for asset_class in LAUNCH_ASSET_CLASSES:
        _write_weight_file(
            config_dir, asset_class=asset_class, weights_block=_valid_weights_block()
        )
    _write_weight_file(config_dir, asset_class="real_assets", weights_block=_valid_weights_block())

    with pytest.raises(ValueError, match="unsupported launch asset_class 'real_assets'"):
        load_weight_registry(config_dir)


_DISTINCT_COMPONENTS = (
    ScoreComponent("performance_consistency", 0.9),
    ScoreComponent("risk_adjusted_returns", 0.1),
    ScoreComponent("operational_quality", 0.5),
    ScoreComponent("transparency", 0.5),
    ScoreComponent("team_experience", 0.5),
)


def test_compute_score_works_for_all_launch_classes() -> None:
    """Every launch asset class must be scorable through the registry weights — not just credit.
    Regression for #693, where a single-class weight map made non-credit submissions raise."""
    registry_weights = weights_for_registry()
    for asset_class in LAUNCH_ASSET_CLASSES:
        submission = ScoreSubmission(
            manager_id="mgr_all",
            asset_class=asset_class,
            components=_DISTINCT_COMPONENTS,
        )
        result = compute_score(submission, weights_by_asset_class=registry_weights)
        assert 0.0 <= result.base_score <= 1.0


def test_each_class_uses_its_own_toml_weights() -> None:
    """A non-credit class scores by its OWN weight table, distinct from credit. Editing
    config/scoring_weights/macro.toml must move the macro score (deliberate-break target)."""
    registry_weights = weights_for_registry()

    def base_for(asset_class: str) -> float:
        submission = ScoreSubmission(
            manager_id="mgr",
            asset_class=asset_class,
            components=_DISTINCT_COMPONENTS,
        )
        return compute_score(submission, weights_by_asset_class=registry_weights).base_score

    # macro.toml: 0.28/0.27/0.15/0.10/0.20 → 0.9*.28+0.1*.27+0.5*(.15+.10+.20)=0.504
    assert base_for("macro") == pytest.approx(0.504)
    # credit_long_short.toml: 0.25/0.30/0.20/0.15/0.10 → 0.480 (distinct from macro)
    assert base_for("credit_long_short") == pytest.approx(0.480)
    assert base_for("macro") != base_for("credit_long_short")


@pytest.mark.parametrize("component", COMPONENT_NAMES)
@pytest.mark.parametrize("value", [True, False])
def test_load_weight_registry_rejects_boolean_weight(
    tmp_path: Path, component: str, value: bool
) -> None:
    """TOML booleans must not masquerade as numeric zero/one weights."""
    config_dir = tmp_path / "scoring_weights"
    other_weight = 0.0 if value else 0.25
    weights_block = "\n".join(
        f"{name} = {str(value).lower() if name == component else other_weight}"
        for name in COMPONENT_NAMES
    )
    for asset_class in LAUNCH_ASSET_CLASSES:
        _write_weight_file(config_dir, asset_class=asset_class, weights_block=weights_block)

    with pytest.raises(ValueError, match=f"weight '{component}' must be numeric"):
        load_weight_registry(config_dir)


def test_resolve_default_config_dir_handles_shallow_pyodide_path(tmp_path: Path) -> None:
    """Config dir resolution must not raise IndexError on shallow virtual FS paths."""
    pyodide_path = Path("/inv_man_intake/scoring/weights.py")
    expected_fallback = pyodide_path.resolve().parents[-1] / "config" / "scoring_weights"
    assert weights_module._resolve_default_config_dir(pyodide_path) == expected_fallback

    bundled_root = tmp_path / "bundle"
    bundled_config = bundled_root / "config" / "scoring_weights"
    bundled_config.mkdir(parents=True)
    bundled_module = bundled_root / "inv_man_intake" / "scoring" / "weights.py"
    assert weights_module._resolve_default_config_dir(bundled_module) == bundled_config.resolve()

    deep_missing_module = tmp_path / "a" / "b" / "c" / "d" / "weights.py"
    assert (
        weights_module._resolve_default_config_dir(deep_missing_module)
        == deep_missing_module.resolve().parents[3] / "config" / "scoring_weights"
    )


def _extract_markdown_section(text: str, heading: str) -> str:
    pattern = re.compile(rf"^{re.escape(heading)}\s*$", re.MULTILINE)
    match = pattern.search(text)
    assert match is not None, f"Section '{heading}' not found in {_SCORING_WEIGHTS_RUNBOOK}"
    start = match.end()
    next_heading = text.find("\n## ", start)
    return text[start:next_heading] if next_heading != -1 else text[start:]


def _parse_runbook_launch_classes(text: str) -> tuple[str, ...]:
    prefix = "- All launch classes must have files:"
    for line in text.splitlines():
        if line.startswith(prefix):
            return tuple(_BACKTICK_RE.findall(line[len(prefix) :]))
    raise AssertionError(f"Line starting with {prefix!r} not found in {_SCORING_WEIGHTS_RUNBOOK}")


def _parse_runbook_rationale_entries(text: str) -> dict[str, str]:
    section = _extract_markdown_section(text, "## Default rationale (v1)")
    entries: dict[str, str] = {}
    for line in section.splitlines():
        match = re.match(r"^- `([a-z0-9_]+)`:\s*(.+)$", line)
        if match:
            asset_class, body = match.groups()
            assert asset_class not in entries, f"Duplicate rationale entry for {asset_class}"
            entries[asset_class] = body
    return entries


def _parse_runbook_rationale_classes(text: str) -> tuple[str, ...]:
    return tuple(_parse_runbook_rationale_entries(text))


def _parse_alias_entries(entries: list[str]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for entry in entries:
        if "->" not in entry:
            continue
        lhs, rhs = entry.split("->", maxsplit=1)
        targets = _BACKTICK_RE.findall(rhs)
        assert len(targets) == 1, f"Expected one canonical target on alias line: {entry!r}"
        canonical = targets[0]
        for alias in _BACKTICK_RE.findall(lhs):
            assert alias not in aliases, f"Duplicate alias entry for {alias!r}"
            aliases[alias] = canonical
    return aliases


def _parse_runbook_aliases(text: str) -> dict[str, str]:
    section = _extract_markdown_section(text, "## Accepted inbound aliases")
    entries = [line[2:] for line in section.splitlines() if line.startswith("- ")]
    return _parse_alias_entries(entries)


def _parse_indented_bullets(text: str, header_prefix: str) -> list[str]:
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip().startswith(header_prefix):
            items: list[str] = []
            for child in lines[idx + 1 :]:
                if child.startswith("  - "):
                    items.append(child[4:])
                elif child.strip():
                    break
            return items
    raise AssertionError(f"Header starting with {header_prefix!r} not found")


def _parse_rationale_component_weights(body: str) -> tuple[tuple[str, ...], dict[str, float]]:
    ordered_components: list[str] = []
    pending_components: list[str] = []
    weights: dict[str, float] = {}
    for component, weight_text in _RATIONALE_TOKEN_RE.findall(body):
        if component:
            assert component in COMPONENT_NAMES, f"Unexpected component {component!r} in rationale"
            ordered_components.append(component)
            pending_components.append(component)
        else:
            assert pending_components, f"Weight ({weight_text}) without preceding component"
            weight_value = float(weight_text)
            for name in pending_components:
                weights[name] = weight_value
            pending_components.clear()
    assert not pending_components, f"Components missing numeric weights: {pending_components}"
    return tuple(ordered_components), weights


def test_scoring_weights_runbook_lists_all_launch_asset_classes() -> None:
    """The scoring weights runbook must stay aligned with LAUNCH_ASSET_CLASSES."""
    runbook_text = _SCORING_WEIGHTS_RUNBOOK.read_text(encoding="utf-8")

    documented_files = _parse_runbook_launch_classes(runbook_text)
    documented_rationales = _parse_runbook_rationale_classes(runbook_text)

    assert documented_files == LAUNCH_ASSET_CLASSES
    assert documented_rationales == LAUNCH_ASSET_CLASSES


def test_scoring_weights_runbook_aliases_match_registry() -> None:
    """Inbound aliases in the runbook must match ASSET_CLASS_ALIASES (e.g. multi_strategy -> multi_strat)."""
    runbook_text = _SCORING_WEIGHTS_RUNBOOK.read_text(encoding="utf-8")

    documented_aliases = _parse_runbook_aliases(runbook_text)

    assert documented_aliases == dict(ASSET_CLASS_ALIASES)
    assert documented_aliases["multi_strategy"] == "multi_strat"
    assert "multi_strategy" not in _parse_runbook_launch_classes(runbook_text)
    assert "multi_strategy" not in _parse_runbook_rationale_classes(runbook_text)


def test_scoring_weights_runbook_rationales_agree_with_toml_weights() -> None:
    """Each launch class rationale in the runbook must match its TOML weights and ordering."""
    runbook_text = _SCORING_WEIGHTS_RUNBOOK.read_text(encoding="utf-8")
    rationale_entries = _parse_runbook_rationale_entries(runbook_text)
    registry = load_weight_registry()

    assert tuple(rationale_entries) == LAUNCH_ASSET_CLASSES
    for asset_class, body in rationale_entries.items():
        ordered_components, documented_weights = _parse_rationale_component_weights(body)
        toml_weights = registry[asset_class].weights

        assert len(ordered_components) == len(COMPONENT_NAMES)
        assert set(documented_weights) == set(COMPONENT_NAMES)
        for component in COMPONENT_NAMES:
            assert documented_weights[component] == pytest.approx(toml_weights[component])

        ordered_values = [toml_weights[component] for component in ordered_components]
        assert ordered_values == sorted(ordered_values, reverse=True), (
            f"{asset_class} rationale component order {ordered_components} does not match "
            f"descending TOML weights {dict(toml_weights)}"
        )


def test_scoring_weights_runbook_matches_v1_plan_keys_and_aliases() -> None:
    """Runbook keys and aliases must match docs/INV_MAN_INTAKE_PLAN_V1.md, with multi_strategy only as an alias."""
    runbook_text = _SCORING_WEIGHTS_RUNBOOK.read_text(encoding="utf-8")
    plan_text = _PLAN_V1_DOC.read_text(encoding="utf-8")

    plan_keys = tuple(
        _BACKTICK_RE.findall(item)[0]
        for item in _parse_indented_bullets(
            plan_text, "- Canonical launch asset-class keys for v1 scoring:"
        )
    )
    plan_aliases = _parse_alias_entries(
        _parse_indented_bullets(
            plan_text, "- Accepted inbound aliases (normalized before scoring):"
        )
    )

    assert _parse_runbook_launch_classes(runbook_text) == plan_keys == LAUNCH_ASSET_CLASSES
    assert _parse_runbook_aliases(runbook_text) == plan_aliases == dict(ASSET_CLASS_ALIASES)

    alias_section = _extract_markdown_section(runbook_text, "## Accepted inbound aliases")
    non_alias_text = runbook_text.replace(alias_section, "")
    assert "multi_strategy" not in non_alias_text
    assert "real_assets" not in runbook_text
