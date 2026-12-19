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
    files = sorted(ROOT.glob("compose*.yaml"))
    assert len(files) >= 4, files
    return {n for f in files for n in re.findall(r"(?<!\$)\$\{([A-Z0-9_]+)", f.read_text())}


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


def test_every_place_names_the_same_version():
    version = re.search(r'^version = "(.+)"$', (ROOT / "pyproject.toml").read_text(), re.M)[1]
    assert f'__version__ = "{version}"' in (ROOT / "bridge/__init__.py").read_text()
    released = re.search(r"^## (\d\S*)", (ROOT / "CHANGELOG.md").read_text(), re.M)[1]
    assert released == version
    minor = version.rsplit(".", 1)[0]
    assert f"| {minor}.x (latest release)" in (ROOT / "SECURITY.md").read_text()


def _prose(path):
    return re.sub(r"```.*?```", "", path.read_text(), flags=re.S)


def _anchors(path):
    """The anchors GitHub gives a file's headings."""
    found = set()
    for heading in re.findall(r"^#+ (.*)$", _prose(path), flags=re.M):
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).lower()
        found.add(re.sub(r"[^\w\- ]", "", text).replace(" ", "-"))
    return found


def test_links_between_documents_resolve():
    checked = 0
    for source in [
        ROOT / "README.md",
        ROOT / "SECURITY.md",
        ROOT / "CHANGELOG.md",
        *(ROOT / "docs").glob("*.md"),
    ]:
        for link in re.findall(r"\]\(([^)\s]+)\)", _prose(source)):
            if re.match(r"https?:|mailto:", link):
                continue
            name, _, anchor = link.partition("#")
            target = source.parent / name if name else source
            assert target.exists(), (source.name, link)
            assert not anchor or anchor in _anchors(target), (source.name, link)
            checked += 1
    assert checked > 20
