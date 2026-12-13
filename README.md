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

## First setup

1. Install the plugin in Claude Code.

   ```
   /plugin marketplace add rgonzal92/argus
   /plugin install argus@argus
   /reload-plugins
   ```

2. Open Claude Code in the folder for the app. On WSL2, use the Linux filesystem.
3. Run `/argus:setup`. Enter the staging URL. Review the browser, source folders, Grafana choices, CLI path and
   permission changes. Edit the choices, cancel, or approve. No separate checkout is needed.
4. Sign in to the browser window with your test account. Close it once the app loads. Argus checks the session.
5. Review the proposed deny rules and test data recipes separately. Until approved, write probes stay blocked.

Setup keeps the CLI in `~/.local/lib/argus/` and links `~/.local/bin/argus`. Put `~/.local/bin` first on PATH.
It writes local configuration, a database and a guard policy under `.argus/`. In Git work trees it adds a local
exclusion for that directory. By default it merges rules into `.claude/settings.local.json`, including a Bash
sandbox exception so Argus can reach its daemon. You can skip the merge. A sandboxed shell may then need
a manual exception. The [example config](config.example.toml) explains optional settings such as API hosts,
health checks and allowed tenants.

Source discovery checks folders here first, then nearby Git repositories if it finds none. With no source,
code mapping is limited. Without Loki, a required backend log check can leave a Run blocked.
Use `argus admin doctor` for diagnostics, `argus auth login` to sign in again and `argus auth status` to check.
Each Workspace uses **one test account**. A Run can select a tenant. It cannot prove what a different role can do.

## After a plugin update

1. Finish open Runs and remove live test records with the previous CLI.
2. Update the plugin in your shell if you have not already done so.

   ```sh
   claude plugin marketplace update argus
   claude plugin update argus@argus
   ```

3. Run `/reload-plugins` in Claude Code.
4. Run `/argus:update` in each Workspace. Review the proposed changes. A current Workspace needs no action.

Update uses the installed plugin. It compares a content hash with `.argus/setup.json`, so it works without
Git history. It preserves your configuration and previous reports. Older account settings are backed up next to
`config.toml` before conversion. Sign in again after conversion. Old profiles and encrypted files stay untouched.
To recheck an old Bug, observe it in a new Run first.

For local development, add a checkout with `/plugin marketplace add ~/argus`. The manual CLI install
`./scripts/wsl2_setup.sh` and `argus admin setup --discover` remain available.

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
prints its usage. `argus --version` shows the installed runtime ID or the checkout commit.

## Development

```sh
uv sync
uv run pre-commit install                 # ruff, mypy, actionlint and shfmt on every commit
scripts/test.sh     # full suite, including real-browser tests (needs Node: the twin builds itself)
ARGUS_NO_BROWSER=1 ARGUS_NO_TWIN=1 uv run pytest   # no browser, no served twin (what CI runs)
uv run ruff format --check . && uv run ruff check . && uv run mypy
shellcheck hooks/gate.sh scripts/wsl2_setup.sh
```

Each layer under `lib/argus/` has a statement budget, counted as Python AST statements (`tests/test_line_budgets.py`, spec section 13).
