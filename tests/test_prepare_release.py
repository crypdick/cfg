"""Check release version selection without touching Git."""

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "prepare_release", Path(__file__).resolve().parents[1] / "scripts/prepare_release.py"
)
assert _SPEC is not None
assert _SPEC.loader is not None
prepare_release = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(prepare_release)


@pytest.mark.parametrize(
    ("current", "released", "expected"),
    [
        ("0.2.3", [], "0.2.4"),
        ("0.2.4", ["0.2.4", "0.2.3"], "0.2.5"),
        ("0.2.4", ["0.2.10", "junk"], "0.2.11"),
        ("0.3.0", ["0.2.9"], "0.3.0"),
    ],
)
def test_next_version(current: str, released: list[str], expected: str) -> None:
    assert prepare_release.next_version(current, released) == expected


def test_next_version_rejects_malformed_version() -> None:
    with pytest.raises(ValueError, match=r"major\.minor\.patch"):
        prepare_release.next_version("0.2", [])


def test_write_version_changes_only_project_version(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname = "cfg"\nversion = "0.2.3"\n\n[tool.x]\nversion = "1"\n')
    prepare_release.write_version(tmp_path, "0.2.4")
    assert project.read_text() == '[project]\nname = "cfg"\nversion = "0.2.4"\n\n[tool.x]\nversion = "1"\n'
