from __future__ import annotations

import subprocess

import pytest
from pydantic import ValidationError

from cfg.core.errors import CfgError
from cfg.host.cron import CronJob, apply_cron, plan_cron, verify_cron

JOB = CronJob(name="upgrade", schedule="35 * * * *", command="{home}/bin/upgrade")
EXISTING = b"MAILTO=user@example.com\n# outside cfg\n0 0 1 * * monthly\n"


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("HOME", "/home/demo")
    rows = [EXISTING]

    def crontab(args, **kwargs):
        if args == ["crontab", "-l"]:
            if not rows:
                return subprocess.CompletedProcess(args, 1, b"", b"no crontab for demo\n")
            return subprocess.CompletedProcess(args, 0, rows[-1], b"")
        assert args == ["crontab", "-"]
        rows.append(kwargs["input"])
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", crontab)
    return rows


def test_install_update_and_cleanup_preserve_other_entries(table):
    plan = plan_cron([JOB], [])
    assert plan.lines == ("+ install cron job: upgrade",)
    assert table == [EXISTING]
    apply_cron(plan)
    assert table[-1] == EXISTING + b"# cfg:cron upgrade\n35 * * * * /home/demo/bin/upgrade\n"
    previous = verify_cron(plan)
    assert previous[0].owned
    assert not plan_cron([JOB], previous).lines
    assert not plan_cron([JOB], []).lines
    changed = JOB.model_copy(update={"schedule": "30 * * * *"})
    update = plan_cron([changed], previous)
    apply_cron(update)
    assert table[-1].endswith(b"30 * * * * /home/demo/bin/upgrade\n")
    assert not plan_cron([changed], previous).lines
    previous = verify_cron(update)
    remove = plan_cron([], previous)
    apply_cron(remove)
    assert not verify_cron(remove)
    assert table[-1] == EXISTING
    assert not plan_cron([], previous).lines


def test_unmarked_existing_cron_never_deleted_or_replaced(table):
    table[-1] += b"35 * * * * /home/demo/bin/upgrade\n"
    plan = plan_cron([JOB], [])
    apply_cron(plan)
    previous = verify_cron(plan)
    assert not previous[0].owned
    with pytest.raises(CfgError, match="pre-existing"):
        plan_cron([JOB.model_copy(update={"schedule": "30 * * * *"})], previous)
    apply_cron(plan_cron([], previous))
    assert len(table) == 1


@pytest.mark.parametrize("change", [b"edited command", b""])
def test_protect_drift(table, change):
    plan = plan_cron([JOB], [])
    apply_cron(plan)
    previous = verify_cron(plan)
    if change:
        table[-1] = table[-1].replace(b"/home/demo/bin/upgrade", change)
    else:
        table[-1] = table[-1].replace(b"# cfg:cron upgrade\n", b"")
    with pytest.raises(CfgError, match=r"Modified|Missing"):
        plan_cron([], previous)


def test_changed_table_blocks_apply_and_verification(table):
    plan = plan_cron([JOB], [])
    table[-1] += b"# concurrent edit\n"
    with pytest.raises(CfgError, match="changed"):
        apply_cron(plan)
    with pytest.raises(CfgError, match="differs"):
        verify_cron(plan)
    assert len(table) == 1


def test_new_table_and_rename(table):
    table.clear()
    plan = plan_cron([JOB], [])
    apply_cron(plan)
    renamed = plan_cron([JOB.model_copy(update={"name": "another"})], verify_cron(plan))
    apply_cron(renamed)
    assert table[-1] == b"# cfg:cron another\n35 * * * * /home/demo/bin/upgrade\n"
    assert verify_cron(renamed)[0].owned


def test_no_crontab_call_for_empty_plan_and_fail_closed_on_read_error(monkeypatch):
    def denied(*args, **kwargs):
        return subprocess.CompletedProcess(args, 1, b"", b"permission denied")

    monkeypatch.setattr(subprocess, "run", denied)
    empty = plan_cron([], [])
    apply_cron(empty)
    assert not verify_cron(empty)
    with pytest.raises(CfgError, match="permission denied"):
        plan_cron([JOB], [])
    with pytest.raises(CfgError, match="Duplicate"):
        plan_cron([JOB, JOB], [])


@pytest.mark.parametrize(
    ("field", "value"), [("name", "bad\n"), ("schedule", "60 * * * *"), ("command", "bad\njob")]
)
def test_reject_malformed_job(field, value):
    with pytest.raises(ValidationError):
        CronJob.model_validate({**JOB.model_dump(), field: value})
