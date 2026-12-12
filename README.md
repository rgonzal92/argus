# argus

Token-lean QA for a web app on staging, driven from Claude Code. It reads a Jira ticket, maps the change to the
pages it touches, runs a zero-token browser pre-pass, sends explorer subagents only where something is still open,
and closes the Run with a QA Status. argus never writes to Jira on its own: bugs and verification comments are
staged as drafts, and `argus bug publish` posts one only with a single-use token a human approved.

- Spec: [`docs/ARGUS_V2_SPEC.md`](docs/ARGUS_V2_SPEC.md)
- Module map: [`docs/ARGUS_ARCHITECTURE_MAP.md`](docs/ARGUS_ARCHITECTURE_MAP.md)

## Requirements

- WSL2 (Ubuntu) or Linux, Python 3.12+, `uv` (Astral)
- Google Chrome or Microsoft Edge installed on the system (argus never downloads a browser)
- Claude Code; for Jira, the Atlassian `acli` on `PATH`; for logs, a Grafana MCP server in Claude Code

## Day 1 on WSL2

```sh
# 1. Get the code (keep it on the Linux filesystem, not under /mnt/c)
gh repo clone rgonzal92/argus ~/argus   # or git clone over HTTPS/SSH
cd ~/argus

# 2. Install: uv sync --frozen with native TLS, no browser download, links ~/.local/bin/argus
./scripts/wsl2_setup.sh

# 3. Create a workspace for your app and describe it: base_url and a persona are enough;
#    every other key in the example is an optional override
mkdir -p ~/qa/myapp/.argus && cd ~/qa/myapp
cp ~/argus/config.example.toml .argus/config.toml
$EDITOR .argus/config.toml

# 4. Let argus read your source checkouts (the folders in the workspace, or the git repos next to it). It writes
#    .argus/discovered.json (repos, [codemap.names], [deny] candidates, seed recipes from the tests repo), builds the
#    code map, writes the guard policy and prints the diff. Add --write-settings to merge the Claude Code permission
#    rules it prints. In a git work tree it also adds .argus/ to .git/info/exclude.
argus admin setup --discover
argus admin setup --deny-reviewed      # after you have read the diff: the [deny] list and the seed recipes

# 5. Check everything
argus admin doctor

# 6. Sign in once per persona (a browser window opens; sign in, then close it)
argus auth login admin
argus auth status admin
```

## Install the Claude Code plugin

The repo is its own plugin marketplace (`.claude-plugin/marketplace.json`). In Claude Code:

```
/plugin marketplace add rgonzal92/argus
/plugin install argus@argus
```

From a local checkout instead: `/plugin marketplace add ~/argus`. From a shell:
`claude plugin marketplace add rgonzal92/argus` then `claude plugin install argus@argus`.

Claude Code runs a GitHub-marketplace install from its own cached copy, not from your checkout, so after a
`git pull` update that copy too (the plugin pins no version, so the update follows the commits):

```
claude plugin marketplace update argus
claude plugin update argus@argus
```

then `/reload-plugins` in Claude Code (or restart it). A marketplace added from a local folder
(`/plugin marketplace add ~/argus`) loads the checkout in place: after a `git pull` it only needs
`/reload-plugins` or a new session. `argus admin doctor` warns (`plugin copy`) when the cached copy's guard
differs from the checkout's.

The plugin adds ten `/argus:*` skills (`verify`, `explore`, `inbox`, `map`, `explain`, `bug`, `publish`, `reverify`,
`triage`, `feedback`), the `argus-explorer` and `argus-mapper` agents, and the hook guard (`hooks/`).

## Everyday use

In Claude Code, from the workspace folder:

```
/argus:inbox                 # your tickets, open Runs and staged drafts
/argus:verify PROJ-123       # verify a ticket end to end
/argus:explore /checkout     # explore pages without a ticket
/argus:explain PROJ-123      # onboard onto a ticket, a route or a code symbol (add --jira for history)
/argus:publish               # review a staged draft and, on your go, publish it
```

Each `argus run …` command ends with a `next:` line naming the one command that moves the Run forward.

A verify Run asks you nothing between its start and its report. What it could not settle (an open `TBD` criterion, a bug the code map cannot place, a page nobody resolved, a missing log source) is recorded UNVERIFIED with its reason, and the Run ends BLOCKED: read the report, then answer or re-run. Add `--review` to get the plan and close pauses back. Jira is written only by `/argus:publish`.

From a shell: `argus help` lists every command, `argus <command> --help` (for example `argus map sync --help`)
prints its usage, and `argus --version` prints the version and the checkout's commit.

## Development

```sh
uv sync
uv run pre-commit install                 # ruff, mypy, actionlint and shfmt on every commit
ARGUS_REQUIRE_BROWSER=1 uv run pytest     # full suite, including real-browser tests (needs Node: the twin builds itself)
ARGUS_NO_BROWSER=1 ARGUS_NO_TWIN=1 uv run pytest   # no browser, no served twin (what CI runs)
uv run ruff format --check . && uv run ruff check . && uv run mypy
shellcheck hooks/gate.sh scripts/wsl2_setup.sh
```

Each layer under `lib/argus/` has a statement budget, counted as Python AST statements (`tests/test_line_budgets.py`, spec section 13).
