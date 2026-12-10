# Argus owns the browser: one daemon holds it and explorers drive it through argus verbs

Status: accepted (2026-12-09)

In v1 the explorer drove a separate browser CLI, one shell call per action. Argus keeps the browser inside a long-lived daemon and gives explorers a small set of argus commands (snapshot, click, fill, goto, eval). The pre-pass and the explorers therefore share one browser, one set of sign-ins and one view of each page.

We chose a single owner so that every action an explorer takes passes through the same monitors, flight recorder, trace capture and deny list as the deterministic pre-pass. It is also the reason a daemon exists at all: a browser cannot outlive a short CLI process.

## Considered options

- Explorers keep a separate browser CLI: two browser stacks, two sign-ins to keep alive, and monitors blind to explorer actions.
- A browser MCP server for explorers: its tool schemas cost prompt tokens, and v1 had already banned it.

## Consequences

- Browser commands need the daemon. The no-daemon fallback serves store-only commands.
- Depends on Playwright for Python providing snapshots with element references (`aria_snapshot(mode="ai")`, added in 1.59) and `get_by_ref` (added in 1.64). The minimum Playwright version is 1.64.
- Every browser command carries the explorer's lease, so using the browser is also the lease heartbeat.
