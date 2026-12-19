# CLAUDE.md — instructions for Claude Code sessions on print-warden

Klipper/Moonraker print manager (Starlette + FastMCP, SQLite). `README.md` is the operator guide; `docs/roadmap.md`
lists each phase and when it is done; `docs/stability.md` names the public surfaces (MCP tools, notification verbs,
`/healthz` fields), and `tests/test_stability_doc.py` holds it to the code.

## Trust model (do not weaken)

- No LLM in any gate. A print starts only from a phone tap, quoted operator consent, or `auto_start`.
- Only the operator says a bed is clear. Cancel, resume, power-off and firmware restart are human actions: a tap on a
  warden notification counts; no MCP tool does them.
- The API token never presses inbox, queue, history or sign-off buttons.
- `/healthz` is the contract for monitors: fields are only added within an api version.

## Checks (CI runs all of them)

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run pytest -q
```

## Workflow

- Work on a `claude/*` branch; every change goes through a draft PR. Merge only when the user says so.
- A behaviour change an operator would notice updates `README.md`, `docs/roadmap.md` and `CHANGELOG.md`
  (`## Unreleased` with **Upgrade notes:**) in the same PR.
- **Releases:** bump `pyproject.toml`'s version, `uv lock`, turn `## Unreleased` into `## X.Y.Z` with a "Since
  <previous>:" summary, and open a "Release X.Y.Z" PR. After that release PR merges and main is green, Claude may
  push its `vX.Y.Z` tag on the merged release commit and watch the Release workflow (it publishes the image to
  ghcr.io; there are no GitHub Release objects). Never retag, never delete a tag, never force-push a tag.
- Never commit secrets (`.env`, tokens, printer credentials).
