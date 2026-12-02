# Self-hosted GitHub Actions runner (owner's PC)

**Decision:** OPS-13 option ค — during the MVP the owner runs the test workflow on
their own Windows PC ("เดี๋ยวผมทยอยรันในคอมนี้แล้วอัพเดทเองไปก่อน", 2026-12-02).
**Cost:** $0. The runner is a process on a machine the owner already owns.

This is a convenience, not a CI requirement: nothing merges or deploys from this
workflow. It exists so the full suite — including the tests that need
`data/repindex.db` (1.9 GB, gitignored, never in the repository) — can run with one
click instead of a terminal session.

## Why the workflow is `workflow_dispatch` only

A `pull_request` or `push` trigger on a self-hosted runner runs **someone else's code**
on the owner's machine. A fork's PR could read local files, use the runner's network
position, or leave a process running after the job. The workflow therefore has exactly
one trigger — `workflow_dispatch` — and only the owner can start it. Do not add
`pull_request` or `push` to `.github/workflows/ci-selfhosted.yml`.

## One-time setup

1. **Create the runner** (GitHub web UI → repository → Settings → Actions → Runners →
   New self-hosted runner → Windows). Follow the download and `config.cmd` steps
   GitHub prints. When asked for labels, keep the defaults: `self-hosted`, `Windows`,
   `X64`. The workflow selects those three labels.
2. **Run it as the owner's user**, not as a Windows service for a shared account: the
   job needs the owner's filesystem (the `D:\` data directory) and their `uv`
   installation.
3. **Put `uv` on the runner's PATH.** Open a normal terminal and check `uv --version`
   answers. If the runner was installed before `uv`, restart the runner process so it
   inherits the updated PATH.
4. **Do not install the runner inside the project directory.** It checks out into its
   own work folder (for example `D:\actions-runner\_work\zapproof\zapproof`);
   the workflow creates a junction from that checkout's `data/` to the real data.

## The data junction

`actions/checkout` runs `git clean -ffdx` by default. On this repository that deletes
`data/` — the settlement database that the tests read and that takes hours to rebuild.
The workflow passes `clean: false` and then creates a junction:

```powershell
New-Item -ItemType Junction -Path data `
  -Target 'D:\kp_ai_agent\Zapproof_theAgent_reputation_project\data'
```

The step is a no-op when `data` already resolves. If the project ever moves, update the
target in `.github/workflows/ci-selfhosted.yml`.

`clean: false` has one consequence to know: files a previous run left in the work tree
(including the `.venv` and the junction) survive between runs. `actions/checkout` still
resets tracked files to the dispatched commit, so a stale tracked file cannot pass a
test.

## Running it

GitHub web UI → Actions → Self-hosted test run → Run workflow (branch
`docs/ln-phase0-2026-11-16` while it is the working branch). The job runs, in order:

```sh
uv sync --frozen
uv run pytest -o addopts="" -q
uv run ruff check .
uv run mypy
```

`--frozen` means the run fails if `uv.lock` disagrees with `pyproject.toml`, instead of
silently re-resolving dependencies on the owner's machine. `-o addopts=""` disables the
quiet summary so a failure prints the full pytest output.

## Security notes

- The runner has the owner's filesystem and network access. Keep it offline when not in
  use, or stop the runner process (`Ctrl+C` in its console, or the Windows service
  manager if installed as a service).
- Never add secrets to this workflow. It reads a local database; it does not need
  `TELEGRAM_BOT_TOKEN`, a PyPI token, or anything from `.env`.
- A self-hosted runner is visible to anyone who can open a PR on a public repository,
  even with dispatch-only triggers: GitHub will still offer queued jobs to it. The
  workflow itself is what limits execution here, so do not create a second
  self-hosted workflow.
