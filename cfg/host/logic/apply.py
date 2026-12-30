from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from cfg.core.errors import CfgError
from cfg.core.owners import resolve_host_owner_ids_for_host
from cfg.core.root import require_cfg_root
from cfg.core.state import read_host_state
from cfg.core.system_checks import ensure_gnu_stat_for_pyinfra
from cfg.host.apply_git_sync import sync_apply_root
from cfg.host.apply_version import check_cfg_version
from cfg.host.cli_common import builtin_workflow_path, host_ctx, require_registered_host
from cfg.host.managed_home import PREVIEW_SOURCE_ROOT_ENV, rebase_home_plan, resolve_host_home_plan
from cfg.host.plan import (
    apply_host_cleanup,
    build_host_apply_plan,
    capture_host_state,
    format_host_cleanup,
)
from cfg.host.resources import PLAN_ENV, plan_resources, resolve_resources
from cfg.host.runner import run_pyinfra
from cfg.host.worktree_root import primary_checkout


def _refresh_interactive_sudo() -> None:
    """Check sudo command access and prime credentials when policy requires them."""
    if not sys.stdin.isatty() or shutil.which("sudo") is None:
        return
    try:
        # NOTE: README.md, Use: -v can require auth even under NOPASSWD policy.
        result = subprocess.run(["sudo", "true"], check=False)
    except OSError as error:
        raise CfgError(f"Could not run sudo authentication preflight: {error}") from error
    if result.returncode != 0:
        raise CfgError("sudo authentication failed; host apply made no changes")


def sync(*, dry_run: bool) -> list[str]:
    """Sync only the primary personalization checkout."""
    root = require_cfg_root()
    if primary_checkout(root):
        raise CfgError("Run `cfg host sync` from the primary personalization checkout.")
    return [f"personalization repo: {sync_apply_root(root, dry_run=dry_run)}"]


def apply(
    *,
    host: str | None,
    dry_run: bool,
    yes: bool = False,
    quiet: bool = False,
    force: bool = False,
    allow_dirty: bool = False,
    local: bool = False,
) -> list[str]:
    """Business logic for `cfg host apply` (returns lines to print)."""
    root = require_cfg_root()
    primary = primary_checkout(root)
    if primary and not dry_run:
        raise CfgError(
            f"Personalization root {root} is a linked Git worktree; a live apply would point "
            f"home at it. Merge it, then apply from {primary}. Use --dry-run to preview."
        )
    # NOTE: README.md, Use. A preview always describes the checkout on disk.
    if local:
        preflight = ["local checkout: skipped version check, sync and routine tool refresh"]
    elif dry_run:
        preflight = ["dry-run: live apply would check cfg version and sync before deployment"]
    else:
        version_result = check_cfg_version()
        sync_result = sync_apply_root(root, dry_run=False, allow_dirty=allow_dirty)
        preflight = [version_result, f"personalization repo: {sync_result}"]
    # Pre-flight check: ensure GNU stat is configured for pyinfra
    # Print these immediately before any pyinfra output
    stat_messages = ensure_gnu_stat_for_pyinfra()
    for msg in stat_messages:
        print(  # noqa: T201 -- must flush before pyinfra subprocess writes to stdout
            msg,
            flush=True,
        )  # allow: print-statements

    ctx, host = host_ctx(host)
    settings = require_registered_host(ctx, host)

    snapshot = ctx.snapshot
    owner_ids = resolve_host_owner_ids_for_host(
        cfg_root=ctx.root,
        cfg_inventory=snapshot.inventory,
        host_settings=settings,
        manifest_index=snapshot.manifest_index,
    )
    outputs = resolve_host_home_plan(
        cfg_root=ctx.root,
        host=settings.name,
        enabled_owner_ids=owner_ids,
        manifest_index=snapshot.manifest_index,
        host_vars=settings.vars,
    )
    # Preview a linked worktree as if merged into the primary checkout, which is where
    # recorded ownership and existing links point.
    if primary:
        outputs = rebase_home_plan(outputs, source_root=ctx.root, target_root=primary)
    previous = read_host_state()
    resources = plan_resources(
        resolve_resources(ctx.root, owner_ids, snapshot.manifest_index), previous, host
    )
    plan = build_host_apply_plan(
        cfg_root=primary or ctx.root,
        home=Path.home(),
        host=settings.name,
        outputs=outputs,
        previous_state=previous,
    )

    deploy = builtin_workflow_path("apply_home")
    if not dry_run:
        _refresh_interactive_sudo()
        apply_host_cleanup(plan)
    run_pyinfra(
        cfg_root=ctx.root,
        cfg_inventory=ctx.store.inventory,
        limit=["@local"],
        deploy_file=deploy,
        current_host_for_local=host,
        extra_env={
            PLAN_ENV: resources.digest(),
            "CFG_REFRESH_TOOLS": "0" if local else "1",
            **({"CFG_FORCE_LINKS": "1"} if force else {}),
            **({PREVIEW_SOURCE_ROOT_ENV: str(primary)} if primary else {}),
        },
        dry_run=dry_run,
        auto_approve=yes,
        quiet=quiet,
    )
    preflight.extend(resources.lines)
    if dry_run:
        return [
            *preflight,
            *([f"previewing worktree {ctx.root} as if merged into {primary}"] if primary else []),
            *format_host_cleanup(plan),
            "home apply planned.",
        ]
    state_path = capture_host_state(plan, resources.verified_state())
    return [
        *preflight,
        *format_host_cleanup(plan),
        f"state: {state_path}",
        "home applied.",
    ]
