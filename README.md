# cfg

`cfg` applies host and repository configuration from a separate personalization
repository.

The tool owns configuration loading, validation, dependency resolution, planning,
safe filesystem changes, and host orchestration. Personal inventory, payloads, and
trusted deploy files stay outside this repository.

## Install

Until a package is published, install directly from a Git checkout:

```bash
uv tool install /path/to/cfg
```

For tool development:

```bash
uv sync --group test
uv run pytest
uv tool install --editable .
```

## Personalization repository

By convention, personal configuration lives at `~/.cfg`:

```text
~/.cfg/
  .cfg-root
  hosts/
  repos/
  features/
    host/
    repo/
```

See [`examples/personalization`](examples/personalization) for a minimal synthetic
configuration.

`cfg` resolves the personalization root in this order:

1. `CFG_ROOT`;
2. the path stored in `$XDG_CONFIG_HOME/cfg/root`;
3. the nearest parent containing `.cfg-root`;
4. `~/.cfg`.

## Use

```bash
cfg host current
cfg host settings
cfg host managed
cfg host apply --dry-run
cfg host apply -y
cfg host apply --local
cfg host sync
cfg host apply --upgrade
cfg host upgrade --dry-run

cfg repo settings
cfg repo apply --dry-run

cfg validate
```

Host operations use pyinfra. Repo operations build and execute a deterministic local
filesystem plan. Private `deploy.py` files are trusted Python extensions and run with
the user's privileges. `cfg host apply` applies managed home files and feature deploys;
`cfg host upgrade` separately refreshes package metadata and upgrades installed packages.
Use `cfg host apply --upgrade` to run that same upgrade after successful apply.
It shares `--dry-run`, `--quiet` and `--yes` across both steps. Plain apply does
not perform a system-wide upgrade.

Use `cfg host sync` to synchronize just the personalization checkout (not
`sync-repos`, which operates on registered projects). Use `cfg host apply --local`
to deploy the current checkout, including dirty files, without Git sync or the
remote version check. This sets `CFG_REFRESH_TOOLS=0` for deploys instead of
the default `1`. Deploys should still install missing requirements, but skip
routine tool upgrades. This is not an offline sandbox: deploys can use the network.
Both local and normal previews skip the remote version check and Git sync.

Normal live apply compares the installed version with main on GitHub.
If versions differ or the check cannot run, it stops before changing the host.
Run `uv tool upgrade cfg`, then retry. For local installs, update the source checkout.
The Release workflow bumps the patch version and tags it after every push to `main`
that passes the quality gates, so each change is distinguishable to this check. Do
not bump the version by hand unless raising the minor or major number.
For sync and normal live host apply, cfg requires a clean personalization Git checkout with a remote
upstream. It fetches that upstream, fast-forwards when behind, tests a divergent rebase
in a temporary worktree before rebasing locally, and pushes local commits. If the checkout
is dirty or the rebase conflicts, apply stops with a fix hint. `--allow-dirty` applies
a dirty checkout without syncing it; a clean checkout still syncs normally. `--dry-run`
allows dirty files and does not fetch, rebase, or push, so its remote status may be stale.
Interactive host applies check access with `sudo true` before making changes. Native sudo
can reprompt after a mistyped password; passwordless command policies need no prompt.
Using `sudo -v` instead can require authentication even when commands are passwordless.
Noninteractive applies keep existing askpass behavior.

`cfg host apply --dry-run` lists the pyinfra operations (home links and feature `deploy.py`
operations) with their proposed changes, without running them. A live apply refuses a
personalization root that is a linked Git worktree, because it would point home at a
disposable checkout. A dry run from a linked worktree still works: it previews the worktree
as if merged into the primary checkout, so existing links and recorded ownership compare
by path relative to the root.

Repo apply records minimal ownership evidence in `.cfg/state.json`; host apply records
the same evidence in `$XDG_CONFIG_HOME/cfg/state.json`. When configuration stops managing
a mirror, generated file, or overlay, cfg removes the stale output only if it still
matches that evidence; user-modified replacements fail safely. Host state is written
only after pyinfra succeeds and cfg verifies actual declared outputs.
When retrying a failed host apply, a symlink already pointing to its desired overlay
source is preserved even if recorded ownership still describes the previous output.
An existing regular file matching the overlay, apart from trailing newline bytes, is
replaced by the overlay symlink. The overlay's trailing newlines take precedence.
If contents differ, compare the destination and source and consolidate their differences.

`cfg validate` parses and resolves the complete personalization repository without
writing to hosts, repositories, or the configuration root.

## Managed-path safety

Managed repo outputs cannot target `.git` components or the root `.cfg` directory.
Mirror plans capture bytes and permissions before applying; later source edits do
not change the plan. Stale overlays are removed only when their target still
matches recorded ownership. Links without recorded ownership are left untouched.

Host feature `generated` paths name files created by that feature's `deploy.py`.
Successful host apply verifies those files and records their digests. This makes
platform-selected or tool-generated host configuration part of normal ownership
cleanup without forcing its bytes into an overlay.

## Documentation

- [Architecture](docs/architecture.md)
- [Design conventions](CONVENTIONS.md)
- [Generated files](docs/generated-files.md)
- [pyinfra conventions](docs/pyinfra-idioms.md)
- [`stat` compatibility](docs/pyinfra-stat-hang-fix.md)
- [Quality scorecard](docs/QUALITY.md)

## Linux host resources

Declare these in a host feature's `feature.toml`. Put unit files next to it,
using the exact unit names. Example:

```toml
apt = ["jq", "ripgrep"]

[[cron]]
name = "report"
schedule = "15 3 * * *"
command = "{home}/bin/report"

[[systemd]]
name = "report-cleanup.service"

[[systemd]]
name = "report-cleanup.timer"
enabled = true
```

`cfg host managed` lists declarations. Local Linux host apply plans the resolved
feature set against the machine and the last successful host state. Preview
with `cfg host apply --local --dry-run`. Other platforms skip these resources.
The operations run inside pyinfra's approval boundary. A failed apply does not
advance state; it does not roll back operations already completed.

- Native apt packages are shared across features. Missing packages install
  before feature deploys. Removing the last declaration reports packages
  installed by cfg for review, never uninstalls them.
- User cron requires `crontab`. Use five numeric or wildcard fields and a
  single command line. `{home}` expands to the shell-quoted home directory.
  Keep names stable across edits. Existing identical unmarked jobs are left
  alone. New jobs carry a cfg comment; only unchanged owned jobs are removed.
- System services and timers install under `/etc/systemd/system`. By default
  cfg manages only the file. Set `enabled = true` for units that should be
  enabled and running. Removing that flag stops and disables activation cfg
  previously managed. Removing the declaration also removes the owned file.
  A daemon reload does not restart an already running service.
- Pre-existing matching unit files stay unowned. An unmanaged unit requested
  as enabled must already be enabled and active. Different contents, mixed
  ownership of a timer pair, overrides and changes to owned files can block
  reconciliation. Inspect the dry run, unit sources and `systemctl cat` or
  `crontab -l` before resolving the conflict. `--force` does not bypass it.

Upgrade cfg before syncing manifests that use these fields. Older state without
resource lists loads with empty lists. Older cfg binaries cannot read the new
fields. Arbitrary side effects of Python deploys remain outside reconciliation.
