from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from cfg.core.errors import CfgError
from cfg.core.models import HostStateManifest
from cfg.host.resources import Resources, plan_resources
from cfg.host.units import Unit, apply_units, plan_units, verify_units


@pytest.fixture
def systemd(tmp_path, monkeypatch):
    from cfg.host import units

    active = set()
    calls = []

    def command(args):
        calls.append(args)
        if args[0] == "systemctl":
            path = tmp_path / args[-1]
            if not path.exists():
                return ""
            status = (
                "UnitFileState=enabled\nActiveState=active"
                if args[-1] in active
                else "UnitFileState=static\nActiveState=inactive"
            )
            return f"FragmentPath={path}\n{status}\nDropInPaths="
        if args[:2] == ["sudo", "install"]:
            Path(args[-1]).write_bytes(Path(args[-2]).read_bytes())
        elif args[:2] == ["sudo", "rm"]:
            Path(args[-1]).unlink()
        elif "disable" in args:
            active.remove(args[-1])
        elif "enable" in args:
            active.add(args[-1])
        return ""

    monkeypatch.setattr(units, "UNIT_DIR", tmp_path)
    monkeypatch.setattr(units, "run_cmd", command)
    return active, calls


PAIR = {
    "daily.service": (Unit(name="daily.service"), "[Service]\nExecStart=/bin/true\n"),
    "daily.timer": (Unit(name="daily.timer", enabled=True), "[Timer]\nOnCalendar=daily\n"),
}


def test_unit_lifecycle(systemd, tmp_path):
    active, calls = systemd
    install = plan_units(PAIR, [])
    assert not list(tmp_path.iterdir())
    apply_units(install)
    assert active == {"daily.timer"}
    previous = verify_units(install)
    assert all(item.owned for item in previous)
    assert not plan_units(PAIR, previous).lines
    assert not plan_units(PAIR, []).lines
    removal = plan_units({}, previous)
    assert active == {"daily.timer"}
    apply_units(removal)
    assert not active
    assert not list(tmp_path.iterdir())
    assert verify_units(removal) == []
    assert calls.index(["sudo", "systemctl", "disable", "--now", "daily.timer"]) < next(
        i for i, call in enumerate(calls) if "rm" in call
    )


def test_unit_conflicts(systemd, tmp_path):
    install = plan_units(PAIR, [])
    apply_units(install)
    previous = verify_units(install)
    removal = plan_units({}, previous)
    (tmp_path / "daily.service").write_text("my changes")
    with pytest.raises(CfgError, match="changed since planning"):
        apply_units(removal)
    with pytest.raises(CfgError, match="changed outside"):
        plan_units({}, previous)
    with pytest.raises(CfgError, match="unmanaged"):
        plan_units(PAIR, [])
    assert systemd[0] == {"daily.timer"}


def test_existing_units_are_not_claimed(systemd, tmp_path):
    for name, (_, source) in PAIR.items():
        (tmp_path / name).write_text(source)
    with pytest.raises(CfgError, match="not enabled"):
        plan_units(PAIR, [])
    systemd[0].add("daily.timer")
    previous = verify_units(plan_units(PAIR, []))
    assert not any(item.owned for item in previous)
    assert not plan_units({}, previous).changes


def test_state_cannot_target_arbitrary_paths():
    with pytest.raises(ValidationError):
        Unit(name="../../etc/system.service")
    previous = HostStateManifest(host="first", apt=[{"name": "git", "installed_by_cfg": True}])
    with pytest.raises(CfgError, match="another host"):
        plan_resources(Resources([], [], {}), previous, "second")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux host resources")
def test_local_apply_tracks_then_removes_job(tmp_path, monkeypatch):
    root = tmp_path / "cfg"
    feature = root / "features/host/base"
    feature.mkdir(parents=True)
    (root / ".cfg-root").touch()
    machine = root / "hosts/demo"
    machine.mkdir(parents=True)
    (machine / "cfg.toml").write_text('name = "demo"\nfeatures = []\n')
    manifest = feature / "feature.toml"
    manifest.write_text('[[cron]]\nname = "daily"\nschedule = "10 1 * * *"\ncommand = "true"\n')
    table = tmp_path / "table"
    table.write_text("# unrelated\n")
    executable = tmp_path / "crontab"
    executable.write_text('#!/bin/sh\nif [ "$1" = "-l" ]; then cat "$TABLE"; else cat > "$TABLE"; fi\n')
    executable.chmod(0o755)
    monkeypatch.setenv("TABLE", str(table))
    monkeypatch.setenv("CFG_ROOT", str(root))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    state = tmp_path / "config/cfg/state.json"

    def apply(*args):
        result = subprocess.run(
            [sys.executable, "-m", "main", "host", "apply", "demo", "--local", "-y", *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    assert "install cron job" in apply("--dry-run")
    assert not state.exists()
    assert table.read_text() == "# unrelated\n"
    apply()
    assert json.loads(state.read_text())["cron"][0]["owned"]
    assert "10 1 * * * true" in table.read_text()
    manifest.write_text("schema_version = 1\n")
    assert "remove cron job" in apply()
    assert table.read_text() == "# unrelated\n"
    assert json.loads(state.read_text())["cron"] == []


def test_changed_unit_retries_after_failed_state_capture(systemd):
    install = plan_units(PAIR, [])
    apply_units(install)
    previous = verify_units(install)
    desired = {**PAIR, "daily.service": (Unit(name="daily.service"), "[Service]\nExecStart=/bin/date\n")}
    update = plan_units(desired, previous)
    apply_units(update)
    assert not plan_units(desired, previous).changes


def test_partial_legacy_pair_not_adopted(systemd, tmp_path):
    (tmp_path / "daily.service").write_text(PAIR["daily.service"][1])
    with pytest.raises(CfgError, match="Mixed ownership"):
        plan_units(PAIR, [])
