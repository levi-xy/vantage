# Developing Vantage with Codex

Start with [AGENTS.md](../AGENTS.md) and [CONTRIBUTING.md](../CONTRIBUTING.md).
Check the working tree, current branch and open PRs before choosing a task.
Use one branch per task. Keep unrelated changes in separate worktrees.
Each worktree needs its own installed dependencies.

## Setup

Use Python 3.12 with venv support and Node 22.22.2 or later in the major
version specified by [.nvmrc](../.nvmrc). Install pre-commit before setup
to register the Git hooks. Install Gitleaks separately for local history scans.

```sh
python3.12 scripts/dev_setup.py
backend/.venv/bin/python -m pip install -e 'backend[dev,postgres]'
backend/.venv/bin/python -m pip check
```

## Local checks

```sh
python3.12 scripts/check.py --fast
python3.12 scripts/check.py
backend/.venv/bin/ruff check --config backend/pyproject.toml scripts
backend/.venv/bin/ruff format --config backend/pyproject.toml --check scripts
git diff --check
```

The fast run skips dependency audits. For a focused run, pass `backend`
or `frontend` to the check script. Confirm Gitleaks actually ran.
The frontend checks include the Node tests for the Claude command guard.
Codex does not run Claude's automatic formatter. Review formatting changes
before staging and keep them within the task.

Backend tests use SQLite by default. For CI parity, set
`VANTAGE_TEST_POSTGRES_URL` only for the test run and point it at a fresh,
disposable PostgreSQL 17 database. Tests recreate database objects.
Use fixtures for devices. Never point tests at an existing installation.

## Docker on a shared or cloned VM

Inventory existing Compose projects before starting services. Use a dedicated
project name, new volumes, fresh secrets and a local TLS certificate. Bind the
frontend to loopback on an unused port. The source Compose file sets a fixed
subnet and frontend address. If that subnet is taken, change the subnet,
gateway, allocation range, frontend address and trusted proxy together in
the local configuration. Keep the trusted proxy restricted to the frontend.
Use `docker compose config --quiet` to validate without printing configuration.
Check both `/healthz/live` and `/healthz` with certificate verification enabled.

## Review

Check the [CI workflow](../.github/workflows/ci.yml) for deployment, upgrade
and other jobs outside the local check script. Report skipped checks and
which database engines ran. Follow the independent review checklist in
AGENTS.md and leave merging to the maintainer.

## Codex roles

Start Codex in the trusted worktree containing the project configuration.
The primary session coordinates the task using AGENTS.md. The builder and
reviewer are defined in `.codex/agents/`. They inherit session permissions.
Read-only review is an instruction. Use a read-only session for an enforced
filesystem boundary. Worktrees share the same VM, so give each builder a
specific path and avoid concurrent writes to the same checkout.

Use the [Codex model routing table](../AGENTS.md#codex-model-routing) to set
the model and reasoning effort on each spawn. Start from the task's tier in
BUILD-PLAN.md and apply the risk override in AGENTS.md. Give each agent fresh
context and a focused handoff. The primary session can push or open a PR
with explicit user authorization.

Run `python3.12 scripts/check_codex.py` to validate the model table, role
files and instruction size. Restart Codex after changing project settings.
For a Light-tier smoke test, ask the primary session to have a builder
propose a wording edit in a development doc without editing any files, then
have a fresh reviewer assess the proposal against the repository checklist.
Check both spawn requests against the routing table and verify that the
worktree is unchanged. If either spawn cannot use the requested model or
effort, report the unavailable selection.
