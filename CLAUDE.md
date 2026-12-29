# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# beeminder-utils

Beeminder automation: two standalone scripts run as scheduled GitHub Actions, plus an MCP server for interactive use.

## Commands

```
make setup      # create .venv, install mcp (for typecheck only)
make test       # uv run --with pytest --with mcp pytest -v
make lint       # ruff check
make format     # ruff format
make typecheck  # ty check
make check      # lint + typecheck + format --check
make run        # uv run autoratchet.py (needs env vars set)
```

Run a single test: `uv run --with pytest --with mcp pytest test_autoratchet.py::test_parse_mixed -v`

Trigger workflows manually: `gh workflow run autoratchet` / `gh workflow run habits`

## Architecture

Three entry points, each a standalone `uv run` script with inline PEP 723 metadata (`# /// script`) — no shared package, no requirements file:

- `autoratchet.py` — for each configured goal, reads `safebuf` and ratchets down to the goal's max-buffer if over. Scheduled daily.
- `habits.py` — for yesterday and today (PT), fetches all rows due that day (paginated) from one Notion data source (a database can hold several, and querying by database ID fails once it does), counts those with Status=Complete, and posts the count as that day's datapoint. Status is counted client-side because the row total doubles as a sanity check: a revoked `NOTION_TOKEN` returns HTTP 200 with zero rows, so filtering server-side made a broken token look like a real 0. Zero rows for *yesterday* aborts the run instead of posting 0; zero rows for today just means Notion hasn't created them yet (they appear some hours after midnight), so today is skipped. Note `Skipped` belongs to Notion's `complete` status *group* but deliberately does not count. The cron says hourly but GitHub drops most scheduled runs (in late 2026 it fired 1-3 times a day, often last around mid-afternoon PT), which is why every run re-syncs yesterday: evening completions land the next morning. Autoratchet ratchets the `habits` goal; if it runs before yesterday's final sync it sees less buffer and ratchets less, which is lenient, never harmful.
- `vacation.py` — schedules a flat (rate 0) break across every configured goal by rewriting `roadall`. Dispatch-only, dry-run by default.
- `mcp_server.py` — MCP server (`MCPServer` from the `mcp` SDK) exposing list/get goals, datapoints, and ratchet as tools. Configured in `.mcp.json` via `uv run`.

Because GitHub's schedules are unreliable, the time-sensitive runs are also dispatched from Michael's always-on `claude` VM via its user crontab (clock is America/Los_Angeles): `habits` at 23:55, so the day's final count lands, and `autoratchet` at 00:10 (a dispatch sets `FORCE=1`, bypassing the hour-0 gate). Log: `~/.local/state/beeminder/dispatch.log` on that VM. The GitHub schedules stay as a fallback; both scripts are idempotent, so double runs are harmless.

`.github/workflows/keepalive.yml` has no script: GitHub disables a repo's scheduled workflows after 60 days with no pushes and never re-enables them, so it runs twice a month to push an empty commit when the repo has been quiet for 45+ days and to re-enable anything already disabled. Without it the schedules silently stop (this is how `habits` went dark for 9 days in Aug 2026).

Each script reimplements its own Beeminder `api()` helper and (for the two workflow scripts) an identical `request_with_retry` (3 retries with exponential backoff on 5xx/429/connection errors). This duplication is intentional — keeping each script self-contained so `uv run <file>.py` works with zero project setup. If you change retry or API-call behavior, update all copies.

Beeminder auth is via `?auth_token=` query param (GET) or `auth_token` in the JSON body (POST). `ratchet.json` with `newsafety=0` also requires `beemergency: true`.

`habits.py` sends a stable `requestid` (`habits-<daystamp>`) so re-running the same day overwrites rather than duplicates the datapoint — the sync is idempotent.

## Config

`BEEMINDER_GOALS` (autoratchet) is a comma list with optional per-goal buffer overrides: `"duolingo:1,lifts:3,running2:4,habits"`. Entries without `:N` fall back to `MAX_BUFFER_DAYS`. `safebuf` is days you can do *nothing* without derailing, so `:1` grants one free day and `:0` makes every day an eep day — daily habits get a few (`duolingo` 3, `headspace` 2, and `habits` 2 because it tracks several habits a day), since at 0 any extra practice is ratcheted away overnight and every missed day derails; use higher buffers for lower-frequency goals (e.g. 4 for a 2x/week goal) to preserve scheduling flexibility. Ratcheting to 0 requires `beemergency: true`, and is irreversible inside the akrasia horizon. Live values live in `goals.conf`, which is the source of truth for which goals are managed — both `autoratchet.yml` and `vacation.yml` load it into `BEEMINDER_GOALS`, so a goal cannot be ratcheted but missed by a vacation break. `vacation.py` ignores the `:N` suffixes.

Beeminder has no archive, pause, or break endpoint; the only lever is `PUT /users/:u/goals/:g.json` with `roadall`, which "must not make the goal easier between now and the akrasia horizon" (today + 7 days). So a break can only be scheduled a week out, never started today — stopping a goal now means archiving it in the UI. `vacation.py` emits history in value form and everything from the break onwards in rate form, which resumes the original slopes and avoids interpolating road values.

Env vars: `BEEMINDER_USERNAME`, `BEEMINDER_AUTH_TOKEN` (all); `NOTION_TOKEN`, `NOTION_DATA_SOURCE_ID`, `BEEMINDER_HABITS_GOAL`, `TZ_NAME` (habits). Workflows read these from repo secrets/workflow env; local runs use `.env` auto-loaded by `direnv` (run `direnv allow` after cloning).

## Conventions

- Python 3.12+, managed by `uv`. No dependencies beyond stdlib except `mcp` (server only), pinned `mcp>=2,<3` — it was left unpinned and floated to 2.0, which renamed `mcp.server.fastmcp.FastMCP` to `mcp.server.mcpserver.MCPServer` and broke the whole test suite at collection.
- Tests mock the `api()` function and assert on exact call args (method, path, body) — match that style when adding tests.
