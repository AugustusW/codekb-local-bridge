"""Every setting a user can change must be documented in docs/configuration.md."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DOC = ROOT / "docs" / "configuration.md"


def _bridge_settings() -> set[str]:
    # Every env var name the bridge reads (config.py passes names as string literals).
    names = set(
        re.findall(r'"(BRIDGE_[A-Z0-9_]+|ANTHROPIC_API_KEY)"', (ROOT / "bridge" / "config.py").read_text())
    )
    assert len(names) > 20, names  # the regex found the settings, not nothing
    return names


def _compose_variables() -> set[str]:
    # Variables interpolated by compose (${NAME} / ${NAME:-default}).
    return set(re.findall(r"\$\{([A-Z0-9_]+)", (ROOT / "compose.yaml").read_text()))


def _codekb_keys() -> set[str]:
    lines = (ROOT / "examples" / "codekb.env.example").read_text().splitlines()
    keys = {line.split("=", 1)[0] for line in lines if re.match(r"^[A-Z][A-Z0-9_]*=", line)}
    assert len(keys) > 15, keys
    return keys


def _undocumented(names: set[str]) -> list[str]:
    doc = CONFIG_DOC.read_text()
    return sorted(n for n in names if f"`{n}`" not in doc)


def test_every_bridge_setting_is_documented():
    assert _undocumented(_bridge_settings()) == []


def test_every_compose_variable_is_documented():
    assert _undocumented(_compose_variables()) == []


def test_every_codekb_setting_is_documented():
    assert _undocumented(_codekb_keys()) == []


def test_readme_states_the_tested_platform_and_lifecycle():
    readme = (ROOT / "README.md").read_text()
    for phrase in ("macOS", "docker compose down -v", "preflight", "not tested"):
        assert phrase in readme, phrase
