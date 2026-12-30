"""
Host deploys: apply feature-contributed home files.

Behavior:
- For `@local`, create symlinks into this cfg repo (edit-in-place workflow).
- For non-local targets, upload files into the host home directory (`files.put`).

Safety:
- Regular files matching apart from trailing LF bytes become symlinks; other differences fail safely.
- Pass ``--force`` to ``cfg host apply`` to overwrite non-link files with symlinks
  (sets ``CFG_FORCE_LINKS=1`` in the pyinfra subprocess).
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

from pyinfra.api.deploy import deploy
from pyinfra.context import host
from pyinfra.facts.files import Link
from pyinfra.facts.server import Home
from pyinfra.operations import files, python, server

from cfg.core.errors import CfgError
from cfg.core.ids import parse_host_name
from cfg.core.owners import load_owner_manifest_index
from cfg.core.state import read_host_state
from cfg.deploys.host_data import CFG_HOST_NAME, cfg_root_from_host_data, owner_ids_from_host_data
from cfg.host.apt_resources import apply_apt
from cfg.host.cron import apply_cron
from cfg.host.deploys.feature_deploys import deploy_features
from cfg.host.managed_home import (
    PREVIEW_SOURCE_ROOT_ENV,
    HomePlan,
    rebase_home_plan,
    resolve_host_home_plan,
)
from cfg.host.resources import PLAN_ENV, plan_resources, resolve_resources
from cfg.host.units import apply_units
from cfg.owners.fs import OwnerFile


def _ensure_parent_dirs_for_desired(*, home: str, desired: dict[Path, OwnerFile]) -> None:
    """
    Ensure parent directories exist for desired paths.

    Notes:
    - pyinfra's link op doesn't always create intermediate dirs reliably under local exec.
    - broken symlink "directories" may exist at paths such as ~/.config/git.
    """
    parent_dirs: set[Path] = set()
    for rel in desired:
        parent = rel.parent
        if str(parent) and parent != Path():
            parent_dirs.add(parent)

    for parent in sorted(parent_dirs, key=lambda p: p.as_posix()):
        parent_dest = f"{home}/{parent.as_posix()}"
        info = host.get_fact(Link, path=parent_dest)
        if info:
            link_target = str(info.get("link_target") or "")
            if link_target and not Path(link_target).exists():
                files.link(
                    name=f"Remove broken symlink directory: ~/{parent.as_posix()}",
                    path=parent_dest,
                    present=False,
                )
        files.directory(
            name=f"Ensure directory exists: ~/{parent.as_posix()}",
            path=parent_dest,
            present=True,
        )


def _apply_symlinks(*, home: str, desired: dict[Path, OwnerFile]) -> None:
    force = os.environ.get("CFG_FORCE_LINKS") == "1"
    for rel, tf in sorted(desired.items(), key=lambda kv: kv[0].as_posix()):
        dest = f"{home}/{rel.as_posix()}"
        if not force and Path(dest).is_file() and not Path(dest).is_symlink():
            destination = shlex.quote(dest)
            source = shlex.quote(str(tf.src))
            conflict = shlex.quote(
                f"Files differ: {dest} and {tf.src}. Compare the two and consolidate their differences."
            )
            failure = shlex.quote(f"Could not safely compare {dest} and {tf.src}.")
            compare = shlex.quote(
                "import sys\n"
                "from pathlib import Path\n"
                "try:\n"
                "    a, b = (Path(p).read_bytes().rstrip(b'\\n') for p in sys.argv[1:])\n"
                "except OSError:\n"
                "    sys.exit(2)\n"
                "sys.exit(a != b)\n"
            )
            server.shell(
                name=f"Replace identical file with link: ~/{rel.as_posix()}",
                commands=[
                    (
                        f"if [ ! -L {destination} ] && [ -f {destination} ]; then "
                        f"{shlex.quote(sys.executable)} -c {compare} {destination} {source}; result=$?; "
                        f"if [ \"$result\" -eq 1 ]; then printf '%s\\n' {conflict} >&2; exit 1; "
                        f"elif [ \"$result\" -ne 0 ]; then printf '%s\\n' {failure} >&2; exit 1; fi; "
                        f"rm {destination} && ln -s {source} {destination}; "
                        f"else printf '%s\\n' {failure} >&2; exit 1; fi"
                    )
                ],
            )
            continue
        files.link(
            name=f"Link ~/{rel.as_posix()} -> cfg inventory owner payload",
            path=dest,
            target=str(tf.src),
            symbolic=True,
            create_remote_dir=True,
            force=force,
        )


@deploy("host: apply home files from features")
def deploy_apply_home() -> None:
    cfg_root = cfg_root_from_host_data()

    owner_ids = owner_ids_from_host_data()

    home = host.get_fact(Home)
    if not home:
        raise CfgError("Cannot determine home directory for host.")

    # Host identity for host-specific managed home files.
    host_name_raw = str(host.data.get(CFG_HOST_NAME) or "").strip()
    if not host_name_raw:
        raise CfgError("Missing host identity (host.data._cfg_host_name).")
    try:
        host_name = parse_host_name(host_name_raw)
    except ValueError as e:
        raise CfgError(f"Invalid host identity: {e}") from e

    plan: HomePlan = resolve_host_home_plan(cfg_root=cfg_root, host=host_name, enabled_owner_ids=owner_ids)
    preview_root = os.environ.get(PREVIEW_SOURCE_ROOT_ENV)
    if preview_root:
        # Dry-run of a linked worktree: compare links against the primary checkout.
        plan = rebase_home_plan(plan, source_root=cfg_root, target_root=Path(preview_root))
    # Apply home files BEFORE running feature deploys.
    #
    # Why first: some feature deploys invoke binaries that auto-create config
    # files at overlay paths on first run (e.g. `claude plugin install` in the
    # obsidian feature triggers `claude` to write ~/.claude/settings.json). If
    # symlinks aren't already in place, those auto-creates land as real files
    # at overlay paths, and the later symlink phase refuses to clobber them
    # (collision -> apply fails, recreate-loop on every retry).
    # With symlinks first, the path resolves to the cfg-managed file before
    # any deploy touches it.
    if host.name == "@local":
        _ensure_parent_dirs_for_desired(home=home, desired=plan.desired)
        _apply_symlinks(home=home, desired=plan.desired)
    else:
        # Non-local targets: upload files into the home directory.
        # Note: we intentionally do not attempt to "cleanup stale" here (no
        # persisted ownership model yet).
        for rel, tf in sorted(plan.desired.items(), key=lambda kv: kv[0].as_posix()):
            dest = f"{home}/{rel.as_posix()}"
            files.put(
                name=f"Upload ~/{rel.as_posix()}",
                src=str(tf.src),
                dest=dest,
                mode=True,
            )

    if host.name != "@local" or PLAN_ENV not in os.environ:
        deploy_features()
        return

    desired = resolve_resources(cfg_root, owner_ids, load_owner_manifest_index(cfg_root))
    resources = plan_resources(desired, read_host_state(), host_name)
    if resources.digest() != os.environ[PLAN_ENV]:
        raise CfgError("Host resources changed after planning; retry apply")
    # Schedule within pyinfra so --dry-run and the approval prompt cover all changes.
    if resources.apt.missing:
        python.call(
            name="Install apt: " + ", ".join(resources.apt.missing), function=apply_apt, plan=resources.apt
        )
    deploy_features()
    if resources.units.changes:
        python.call(name="; ".join(resources.units.lines), function=apply_units, plan=resources.units)
    if resources.cron.lines:
        python.call(name="; ".join(resources.cron.lines), function=apply_cron, plan=resources.cron)
