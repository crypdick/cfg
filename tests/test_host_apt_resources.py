from __future__ import annotations

from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from cfg.core.errors import CfgError
from cfg.host import apt_resources as apt


@pytest.fixture
def commands(monkeypatch):
    monkeypatch.setattr(apt.sys, "platform", "linux")
    run = Mock()
    monkeypatch.setattr(apt, "run_cmd", run)
    return run


def test_apt_shared_install_and_removal(commands):
    initial = "git\tamd64\tinstalled\njq\ti386\tinstalled\nlib1.0\tall\tconfig-files"
    final = initial + "\njq\tamd64\tinstalled\nlib1.0\tall\tinstalled"

    def invoke(argv):
        if argv[0] == "dpkg":
            return "amd64"
        if argv[0] == "dpkg-query":
            return final if any("install" in call.args[0] for call in commands.call_args_list) else initial
        if argv == ["apt-cache", "pkgnames"]:
            return "jq\nlib1.0"
        assert argv[0] == "sudo"
        return ""

    commands.side_effect = invoke
    plan = apt.plan_apt(["git", "git", "jq", "jq", "lib1.0"], [])
    assert plan.lines == (
        "refresh apt package indexes",
        "+ install apt package: jq",
        "+ install apt package: lib1.0",
    )
    apt.apply_apt(plan)
    evidence = apt.verify_apt(plan)
    assert evidence == [
        apt.AptState(name="git", installed_by_cfg=False),
        apt.AptState(name="jq", installed_by_cfg=True),
        apt.AptState(name="lib1.0", installed_by_cfg=True),
    ]
    still_shared = apt.plan_apt(["git", "jq", "lib1.0"], evidence)
    assert not still_shared.lines
    apt.apply_apt(still_shared)
    assert apt.verify_apt(still_shared) == evidence
    stale = apt.plan_apt([], evidence)
    assert stale.lines == (
        "retain apt package for manual review: jq",
        "retain apt package for manual review: lib1.0",
    )
    apt.apply_apt(stale)
    assert apt.verify_apt(stale) == []
    assert [c.args[0] for c in commands.call_args_list if c.args[0][0] == "sudo"] == [
        ["sudo", "apt-get", "update"],
        ["sudo", "apt-get", "-y", "--no-remove", "--no-upgrade", "install", "jq", "lib1.0"],
    ]


@pytest.mark.parametrize("name", ["-y", "git-", "git+", "a/b", "a b", "git=2", "git\njq", "git:*"])
def test_apt_rejects_names_with_install_modifiers(name, commands):
    with pytest.raises(ValidationError):
        apt.plan_apt([name], [])
    commands.assert_not_called()


def test_unknown_apt_name_does_not_fall_back_to_pattern(commands):
    commands.side_effect = ["amd64", "", "", "abc"]
    with pytest.raises(CfgError, match=r"Unknown apt packages: a\.c"):
        apt.apply_apt(apt.plan_apt(["a.c"], []))


def test_apt_rechecks_before_claim_and_capture(commands):
    commands.side_effect = ["amd64", "", "", "jq", "amd64", "jq\tamd64\tinstalled", "amd64", ""]
    plan = apt.plan_apt(["jq"], [])
    with pytest.raises(CfgError, match="changed after planning"):
        apt.apply_apt(plan)
    with pytest.raises(CfgError, match="Missing apt packages after apply: jq"):
        apt.verify_apt(plan)


def test_skip_empty_and_non_linux(commands, monkeypatch):
    assert not apt.plan_apt([], []).lines
    monkeypatch.setattr(apt.sys, "platform", "darwin")
    plan = apt.plan_apt(["git"], [])
    apt.apply_apt(plan)
    assert apt.verify_apt(plan) == []
    commands.assert_not_called()
