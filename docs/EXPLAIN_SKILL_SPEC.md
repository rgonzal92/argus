# `/argus:explain` and `argus map explain`

`/argus:explain <target>` onboards an engineer onto a ticket, a page or Section, or a code symbol. It is two steps: one deterministic gather, `argus map explain`, which costs no model tokens, and one synthesis turn in which the model writes a five-part briefing from what the gather printed. The skill is `skills/explain/SKILL.md`; the gather is `lib/argus/codemap/explain.py` (the packet) and `lib/argus/views/explain.py` (its text), called by `surface/cmd_misc.py:map_explain`.

## Command

`argus map explain <target> [--jira] [--tenant <t>]`. Not daemon-only, reads no standard input.

## Target detection

Checked in this order:

| Mode | When | Seeds |
|---|---|---|
| A `ticket` | The target is a ticket key, `[A-Z][A-Z0-9_]+-[0-9]+` (`core.ids.TICKET_KEY_RE`, shared with `run plan --ticket`) | The code nodes of the files changed by the commits whose message names the key (`MapFacts.touched_files`); with none, the nodes the ticket's text names (dual FTS, RRF). Pages: those the commit seeds reach (backward impact with the prop-variant covering set), then those the text's nodes reach. |
| B `page` | The target starts with `/`, or equals a `pages.route_pattern` (a Section's is `<host route>#<section path>`) | The page's route nodes; a Section's code is its host page's. The page is the exact route pattern, else the page a path is on (`pages.page_for_path`); a path's `#<section path>` names a Section of that page when one is known. |
| C `symbol` | Anything else | The code nodes of exactly that name (not `e2e_test`), else the 5 best of the dual FTS. Pages: those the seeds reach. |

The code chain is every node the seeds (B: the route nodes) lead to; for A and C also every node that leads to the seeds. Only `component`, `store`, `operation`, `api_client`, `handler`, `service` and `validator` nodes are listed, grouped in that flow order, nearest first.

## Packet (`codemap.explain.ExplainPacket`)

| Field | Content |
|---|---|
| `mode`, `target`, `warnings` | The detected mode; the target; why something was skipped (a Jira read, a target the map does not know). |
| `summary`, `description` | The ticket's, when Jira returned it. |
| `files` | `<repo_id>:<rel_path>` changed by the commits naming the ticket. |
| `pages` | `route_pattern`, `host_route`, `section_path`, `frame_chain`, `risk`, `last_build`. |
| `macro`, `nav_steps` | The first listed page's verified macro (`nav_macros.verified_build` set) as UI steps: `Open /x`, `Click <intent>`, `Type "v" into <intent>`, `Choose "v" in <intent>`, `Press <key>`, `Wait for <intent>`. |
| `locators` | The pages' `locator_cache` intents with their anchors and `a11y_regressed`, regressed first, then the most used. |
| `chain` | Code nodes: kind, name, `repo_id`, `rel_path`, line, depth. |
| `constraints` | `schema_constraints` of every node reached, with the node's anchor: `guard_branch` first, then value rules, then `required`, `nullable`, `type`. |
| `dark` | `flag`, `guard`, `query_param`, `storage_key` and `overlay` nodes reached, or declared in the files of the components and routes reached. |
| `tests` | `codemap.pwtest.e2e_tests_for` over the pages, the operations reached and the locators' test ids: title path, anchor. |
| `bugs` | The pages' bugs: CONFIRMED, FILED and REGRESSED first, then the others, each labeled with its status. |
| `signals` | The pages' ACTIVE, then IGNORED signals: ambient staging noise, not feature bugs. |
| `settled`, `open_questions` | Decisions about the pages or the ticket, answered or not, with their ids. Never a Run's own (`[<run_id>] ` prefix). With `--tenant`, those for that tenant or for none. |
| `jira` | Up to 5 recent tickets mentioning the target (`--jira`): key, summary, status. |
| `roots` | The root folder of every repo an anchor names. |
| `dropped` | How many rows each gather cap left out. |

"The pages" for bugs, signals, locators, tests and decisions are the listed pages, each Section's host page and each page's Sections.

## Caps

At gather time: 5 pages, 10 chain nodes per group, 20 rows of every other list, 5 Jira tickets, 2,000 characters of summary and description. In the text: a few rows per section (`views.explain.ROWS`), each row at most 160 characters, then `+N more` counting the rows the view and the gather left out. While the text is over 1,000 estimated tokens (`core.sanitize.est_tokens`, about 4,000 bytes), every section is shrunk, down to one row; a last `sanitize.cap` of the body guarantees the cap.

## Text

Warning lines (`[WARN] ...`) first, then `explain <target> (<mode>)`, then the body fenced as `<untrusted_evidence nonce="...">` (`core.sanitize.fence`): ticket, changed files, pages, how to get there, locators, repo roots, code chain, constraints, dark features, e2e tests, `Bugs (confirmed/filed/regressed)`, `Ambient staging signals (not feature bugs)`, `Settled decisions`, `Open parked questions` (`#id`), `Jira history`. Every row is scrubbed (`clean`, `mask`) and anchored `repo:path:line` where it has code. The nonce is a hash of the packet, so the same store prints the same text through `argusd` and `--no-daemon`. The last line is the copy-paste command that parks a question: `next: argus run plan --ask "<question>" [--ticket <key>] --page '<route>'`.

## Read-only contract

`map explain` reads the code map, the store and git. It creates no `runs` row, writes no domain table and opens no browser; it imports neither asyncio nor playwright on the `--no-daemon` path. Its one write is a `token_ledger` row of kind `cli_output` with the estimated tokens of its output.

## Jira degradation

Jira is only read, through `integrations.jira`: `view(<key>)` in mode A and one `search` under `--jira`, a `text ~ "<target>"` JQL (backslashes and double quotes escaped, the configured project first) ordered by `updated DESC`. When `acli` fails (missing, exits non-zero, prints an error or no JSON), the output starts with `[WARN] Jira ticket read skipped: <reason>` or `[WARN] Jira history skipped: <reason>`, one line each, and the local packet follows: mode A then rests on the git commits alone (no ticket text to search with).
