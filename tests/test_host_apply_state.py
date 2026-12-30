from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from cfg.core.state import read_host_state

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _setup_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    import cfg.host.logic.apply as host_apply_logic

    monkeypatch.setattr(host_apply_logic, "check_cfg_version", lambda **_kwargs: "cfg version current")
    monkeypatch.setattr(host_apply_logic, "sync_apply_root", lambda *_args, **_kwargs: "up-to-date")
    cfg_root = tmp_path / "cfg"
    _write(cfg_root / ".cfg-root", "")
    _write(
        cfg_root / "features/host/base/feature.toml",
        "schema_version = 1\nrequires = []\nconflicts = []\ngenerated = []\n",
    )
    _write(cfg_root / "hosts/h1/cfg.toml", 'name = "h1"\nfeatures = []\n')
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CFG_ROOT", str(cfg_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return cfg_root, home


def test_host_apply_threads_runner_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_host(tmp_path, monkeypatch)

    import cfg.host.logic.apply as host_apply_logic
    import main

    called: dict[str, Any] = {}
    monkeypatch.setattr(host_apply_logic, "run_pyinfra", lambda **kwargs: called.update(kwargs))
    result = CliRunner().invoke(main.app, ["host", "apply", "h1", "-y"])

    assert result.exit_code == 0, (result.output, result.exception)
    assert "home applied." in result.output
    assert called["current_host_for_local"] == "h1"
    assert called["dry_run"] is False
    assert called["auto_approve"] is True


def test_host_apply_dry_run_passes_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_host(tmp_path, monkeypatch)

    import cfg.host.logic.apply as host_apply_logic
    import main

    called: dict[str, Any] = {}
    monkeypatch.setattr(host_apply_logic, "run_pyinfra", lambda **kwargs: called.update(kwargs))
    result = CliRunner().invoke(main.app, ["host", "apply", "h1", "--dry-run"])

    assert result.exit_code == 0, (result.output, result.exception)
    assert called["dry_run"] is True


def test_host_apply_stops_before_deploy_when_sync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_host(tmp_path, monkeypatch)

    import cfg.host.logic.apply as host_apply_logic
    import main
    from cfg.core.errors import CfgError

    def fail_sync(*_args: Any, **_kwargs: Any) -> str:
        raise CfgError("Personalization repo is dirty")

    monkeypatch.setattr(host_apply_logic, "sync_apply_root", fail_sync)
    monkeypatch.setattr(
        host_apply_logic,
        "run_pyinfra",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("pyinfra should not run")),
    )
    result = CliRunner().invoke(main.app, ["host", "apply", "h1"])
    assert isinstance(result.exception, CfgError)
    assert "dirty" in str(result.exception)


def test_host_apply_stops_before_sync_when_cfg_version_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_host(tmp_path, monkeypatch)

    import cfg.host.logic.apply as host_apply_logic
    import main
    from cfg.core.errors import CfgError

    def fail_version(**_kwargs: Any) -> str:
        raise CfgError("cfg version is stale")

    monkeypatch.setattr(host_apply_logic, "check_cfg_version", fail_version)
    monkeypatch.setattr(
        host_apply_logic,
        "sync_apply_root",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("sync should not run")),
    )
    result = CliRunner().invoke(main.app, ["host", "apply", "h1"])
    assert isinstance(result.exception, CfgError)
    assert "stale" in str(result.exception)


def test_interactive_host_apply_refreshes_sudo_before_pyinfra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_host(tmp_path, monkeypatch)

    import subprocess
    import sys

    import cfg.host.logic.apply as host_apply_logic

    sudo_calls: list[list[str]] = []
    runner_called = False

    class _Result:
        returncode = 0

    def fake_subprocess_run(command: list[str], **_kwargs: Any) -> _Result:
        sudo_calls.append(command)
        return _Result()

    def fake_pyinfra(**_kwargs: Any) -> None:
        nonlocal runner_called
        runner_called = True

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(host_apply_logic.shutil, "which", lambda _command: "/usr/bin/sudo")
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(host_apply_logic, "run_pyinfra", fake_pyinfra)
    result = host_apply_logic.apply(host="h1", dry_run=False)

    assert result[-1] == "home applied."
    assert sudo_calls == [["sudo", "true"]]
    assert runner_called


def test_interactive_host_apply_accepts_passwordless_commands_without_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_host(tmp_path, monkeypatch)

    import sys

    import cfg.host.logic.apply as host_apply_logic

    # Model dcloud: command execution is NOPASSWD, but sudo -v requires auth.
    sudo = tmp_path / "bin/sudo"
    _write(sudo, '#!/bin/sh\ncase "$*" in true) exit 0;; *) exit 1;; esac\n')
    sudo.chmod(0o755)
    monkeypatch.setenv("PATH", str(sudo.parent))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(host_apply_logic, "ensure_gnu_stat_for_pyinfra", list)
    monkeypatch.setattr(host_apply_logic, "run_pyinfra", lambda **_kwargs: None)

    result = host_apply_logic.apply(host="h1", dry_run=False)

    assert result[-1] == "home applied."


def test_failed_sudo_refresh_aborts_before_pyinfra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_host(tmp_path, monkeypatch)

    import subprocess
    import sys

    import cfg.host.logic.apply as host_apply_logic
    from cfg.core.errors import CfgError

    class _Result:
        returncode = 1

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(host_apply_logic.shutil, "which", lambda _command: "/usr/bin/sudo")
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: _Result())
    monkeypatch.setattr(
        host_apply_logic,
        "run_pyinfra",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("pyinfra should not run")),
    )
    with pytest.raises(CfgError, match="sudo authentication failed"):
        host_apply_logic.apply(host="h1", dry_run=False)


def test_host_apply_records_state_only_after_successful_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_root, home = _setup_host(tmp_path, monkeypatch)
    _write(
        cfg_root / "features/host/base/feature.toml",
        'schema_version = 1\nrequires = []\nconflicts = []\ngenerated = ["generated"]\n',
    )
    _write(cfg_root / "features/host/base/deploy.py", "def main():\n    pass\n")
    import cfg.host.logic.apply as host_apply_logic
    import main

    def fail_deploy(**_kwargs: Any) -> None:
        raise RuntimeError("deploy failed")

    runner = CliRunner()
    monkeypatch.setattr(host_apply_logic, "run_pyinfra", fail_deploy)
    failed = runner.invoke(main.app, ["host", "apply", "h1"])
    assert failed.exit_code != 0
    assert read_host_state().managed == {}

    def successful_deploy(**_kwargs: Any) -> None:
        _write(home / "generated", "deployed\n")

    monkeypatch.setattr(host_apply_logic, "run_pyinfra", successful_deploy)
    succeeded = runner.invoke(main.app, ["host", "apply", "h1"])
    assert succeeded.exit_code == 0, (succeeded.output, succeeded.exception)
    assert read_host_state().managed["generated"].kind == "generated"


def test_host_apply_allow_dirty_passes_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_host(tmp_path, monkeypatch)
    import cfg.host.logic.apply as host_apply_logic
    import main

    called: dict[str, Any] = {}
    monkeypatch.setattr(
        host_apply_logic,
        "sync_apply_root",
        lambda *_args, **kwargs: called.update(kwargs) or "dirty; skipped sync",
    )
    monkeypatch.setattr(host_apply_logic, "run_pyinfra", lambda **_kwargs: None)
    result = CliRunner().invoke(main.app, ["host", "apply", "h1", "--allow-dirty"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert called["allow_dirty"] is True
    assert "dirty; skipped sync" in result.output


def _linked_worktree_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """Primary checkout with a recorded overlay link, plus a linked worktree set as CFG_ROOT."""
    import subprocess

    from cfg.core.models import HostStateManifest, ManagedPathState
    from cfg.core.state import write_host_state

    primary, home = _setup_host(tmp_path, monkeypatch)
    source = primary / "features/host/base/overlay/.demo"
    _write(source, "demo\n")
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
    ):
        subprocess.run(["git", *args], cwd=primary, check=True, capture_output=True)
    worktree = tmp_path / "wt"
    subprocess.run(["git", "worktree", "add", "-q", str(worktree)], cwd=primary, check=True)
    (home / ".demo").parent.mkdir(parents=True)
    (home / ".demo").symlink_to(source)
    write_host_state(
        HostStateManifest(
            host="h1",
            managed={
                ".demo": ManagedPathState(
                    kind="overlay", owner="host/feature/base", digest="a" * 64, source=str(source)
                )
            },
        )
    )
    monkeypatch.setenv("CFG_ROOT", str(worktree))
    return primary.resolve(), worktree.resolve(), home


def test_host_dry_run_from_linked_worktree_previews_against_primary_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cfg.host.logic.apply as host_apply_logic
    import main
    from cfg.host.managed_home import PREVIEW_SOURCE_ROOT_ENV

    primary, worktree, _home = _linked_worktree_root(tmp_path, monkeypatch)
    called: dict[str, Any] = {}
    monkeypatch.setattr(host_apply_logic, "run_pyinfra", lambda **kwargs: called.update(kwargs))
    result = CliRunner().invoke(main.app, ["host", "apply", "h1", "--dry-run"])

    assert result.exit_code == 0, (result.output, result.exception)
    assert "remove stale" not in result.output
    assert f"previewing worktree {worktree} as if merged into {primary}" in result.output
    assert called["extra_env"][PREVIEW_SOURCE_ROOT_ENV] == str(primary)


def test_live_host_apply_refuses_linked_worktree_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cfg.host.logic.apply as host_apply_logic
    import main
    from cfg.core.errors import CfgError

    _linked_worktree_root(tmp_path, monkeypatch)
    monkeypatch.setattr(
        host_apply_logic,
        "run_pyinfra",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("pyinfra should not run")),
    )
    result = CliRunner().invoke(main.app, ["host", "apply", "h1", "-y"])

    assert isinstance(result.exception, CfgError)
    assert "linked Git worktree" in str(result.exception)


@pytest.mark.parametrize("option", ["--local", "--dry-run"])
def test_apply_without_remote_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str) -> None:
    _setup_host(tmp_path, monkeypatch)
    import cfg.host.logic.apply as deployment
    import main

    def unexpected(*_args: Any, **_kwargs: Any) -> str:
        pytest.fail("remote preflight should not run")

    monkeypatch.setattr(deployment, "check_cfg_version", unexpected)
    monkeypatch.setattr(deployment, "sync_apply_root", unexpected)
    called: dict[str, Any] = {}
    monkeypatch.setattr(deployment, "run_pyinfra", lambda **kw: called.update(kw))
    result = CliRunner().invoke(main.app, ["host", "apply", "h1", option])
    assert result.exit_code == 0, result.exception
    assert called["extra_env"]["CFG_REFRESH_TOOLS"] == ("0" if option == "--local" else "1")
    assert called["dry_run"] == (option == "--dry-run")


def test_sync_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = _setup_host(tmp_path, monkeypatch)
    import cfg.host.logic.apply as deployment
    import main

    calls = []
    monkeypatch.setattr(
        deployment, "sync_apply_root", lambda path, dry_run: calls.append((path, dry_run)) or "ok"
    )
    monkeypatch.setattr(deployment, "run_pyinfra", lambda **kw: pytest.fail("unexpected deploy"))
    result = CliRunner().invoke(main.app, ["host", "sync", "--dry-run"])
    assert result.exit_code == 0, result.exception
    assert calls == [(root, True)]


def test_apply_then_upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_host(tmp_path, monkeypatch)
    import cfg.host.logic.apply as deployment
    import cfg.host.logic.upgrade as packages
    import main

    steps: list[str] = []

    def record(**kwargs: Any) -> None:
        assert kwargs["dry_run"]
        assert kwargs["auto_approve"]
        assert kwargs["quiet"]
        steps.append(kwargs["deploy_file"].stem)

    monkeypatch.setattr(deployment, "run_pyinfra", record)
    monkeypatch.setattr(packages, "run_pyinfra", record)
    result = CliRunner().invoke(main.app, ["host", "apply", "h1", "--dry-run", "--upgrade", "-y", "-q"])
    assert result.exit_code == 0, result.exception
    assert steps == ["apply_home", "upgrade_packages"]


def test_sync_refuses_linked_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _linked_worktree_root(tmp_path, monkeypatch)
    import main
    from cfg.core.errors import CfgError

    result = CliRunner().invoke(main.app, ["host", "sync"])
    assert isinstance(result.exception, CfgError)
    assert "primary personalization checkout" in str(result.exception)
