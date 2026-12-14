# Argus

Argus tests a staging web app from Claude Code. Give it a Jira ticket or a route.
It maps the affected pages, runs browser checks and sends explorers to investigate open questions.
The report says what passed, what failed and what still needs evidence. **You approve each Jira post.**

## Install the plugin

Use Linux or Ubuntu on WSL2 with Claude Code, Python 3.12+, `uv` and system Google Chrome or Microsoft Edge.
Install the browser in Linux and make sure it can open a window for sign-in. Argus never downloads a browser.
For Jira, put Atlassian's authenticated `acli` on your `PATH`. For backend logs, connect a Grafana MCP server
in Claude Code so Argus can query Loki. You can explore a route without Jira.

1. Open Claude Code in the app folder. This folder becomes your Workspace. On WSL2, use the Linux filesystem.
2. Install and reload the plugin.

   ```text
   /plugin marketplace add rgonzal92/argus
   /plugin install argus@argus
   /reload-plugins
   ```

3. Run `/argus:setup` and enter the staging URL. Review the browser, source folders, Grafana sources,
   permissions and command-line tool (CLI) path. Edit, approve or cancel the preview.
4. Sign in with your test account. Close the window once the app loads.
5. Review the proposed deny rules and test data recipes separately. Write probes stay blocked until approval.

Setup installs the CLI under `~/.local/lib/argus/` and links `~/.local/bin/argus`.
Put `~/.local/bin` first on `PATH`. Run `argus admin doctor` from the Workspace to check the installation.

## Configure a Workspace

Start with [config.example.toml](config.example.toml). Explicit values in `.argus/config.toml` take precedence
over discovery. Run `argus admin setup --discover` to refresh the proposals after a source change.

| Decision | What to review |
|---|---|
| Source code | Setup looks here first, then in nearby Git repositories. Check the frontend, backend and tests roles. Without source code the impact map is limited. |
| Permissions | Setup and updates can merge rules into `.claude/settings.local.json`. Argus can then reach its background process outside the Bash sandbox. `Edit(//tmp/**)` lets Claude Code create and edit files in shared `/tmp` without routine prompts. Sandboxed commands can also write there, including to other apps’ writable files. Command permissions and explicit denials still apply. Use `--no-settings` to leave existing settings unchanged. |
| Hosts | Check `app.staging_hosts` before allowing writes to a separate staging API. Keep analytics hosts out. Use `auth.origins` for each app that needs a session. |
| Deny rules | Review routes, HTTP methods and paths, and GraphQL operations that tests must never call. These rules also apply during login. |
| Test data | Check what each recipe creates and how it cleans up. Only after review, approve with `argus admin setup --deny-reviewed`. |

### Choose subagent models and effort

Edit `.argus/config.toml` and run `/argus:update` after finishing open runs. Review the file changes before applying.

```toml
[subagents]
model = "sonnet"
effort = "medium"

[subagents.explorer]
model = "claude-opus-4-7"
effort = "high"

[subagents.mapper]
effort = "low"
```

Verify and explore use the explorer. Map uses the mapper, which keeps `sonnet` in this example.
Each omitted field uses the workspace default, then Claude Code's normal choice. The Coordinator stays unchanged.
Use a model alias, full model ID or `inherit` for the parent model. Effort takes `low`, `medium`, `high`, `xhigh` or `max`.
Claude Code and your account determine availability.
Check the running agent in `/tasks`.

Update generates local definitions under `.claude/agents/` even with `--no-settings`. Keep the plugin enabled
for the guard. Use the Argus skills to select these agents. Direct calls to plugin names keep the plugin defaults.
Remove the settings and update again to restore those defaults. Run `argus admin doctor` to find unapplied changes
or edited files. Move conflicting files aside before updating.

## Sign in and recover a session

Each Workspace uses **one test account**. Choosing a tenant cannot prove another role's permissions.

1. Run `argus auth login`. Claude Code can run this in the background while you sign in.
2. Complete sign-in in the one tab Argus opens. The app may open its own authentication popups.
   Wait for usable app content, then close the login window within ten minutes.
3. Run `argus auth status` to check each configured origin. If the session expired, repeat login.

Argus saves cookies while the tab is open. Its background process (the daemon) reopens the profile
without a visible window and visits each origin. It saves the session in an encrypted vault and restores
browser storage for new tabs. The background browser keeps a blank tab open to preserve session cookies.
The profile also holds session data outside the vault. Other processes running as you can read it.
Keep the profile, vault, cookies and request headers private.

The daemon checks the session every ten minutes while warm. The default warm period is ten hours after
last use. The server can expire the session sooner. A cookie expiry date alone cannot confirm access.

## Choose a workflow

Use these 13 skills in Claude Code from the Workspace.

| Skill | Use it to |
|---|---|
| `/argus:setup` | Configure a new Workspace. |
| `/argus:update` | Apply an installed plugin update to this Workspace. |
| `/argus:inbox` | Find assigned tickets, open runs, questions and drafts. |
| `/argus:map PROJ-123` | Refresh the code map and find affected pages. |
| `/argus:explain /checkout` | Trace a page, symbol or ticket through the code. Add `--jira` for history. |
| `/argus:test PROJ-123` | Check one ticket against staging and report the QA status. Use `/test 123` for your configured project. |
| `/argus:explore /checkout` | Investigate a page without a ticket. |
| `/argus:triage ci.log` | Classify failures in a Playwright or pytest log. |
| `/argus:reverify <bug>` | Replay a suspected bug in a fresh browser context. |
| `/argus:bug <bug>` | Review duplicates, manage a finding or stage a bug draft. |
| `/argus:publish <draft>` | Preview and approve one Jira ticket or verification comment. |
| `/argus:feedback --days 7` | Review recent blocked steps, failed replays and token costs. |
| `/argus:debrief` | Turn problems with Argus in this chat into one prompt for your private builder chat. |

### Report problems with Argus

1. Run `/argus:debrief` in the work chat while the details are still visible. You can use `/debrief` if the name is free.
2. **Review every line before copying.** Remove any remaining private details. The work laptop cannot check the private deny-term list.
3. Paste only the reviewed block into your private builder chat. Keep the observations out of tracked files.

The Debrief groups repeated problems and keeps successful workarounds. It leaves out bugs in the app.
It calls no tools, changes no files and sends nothing to Jira. If nothing can be reported safely, you get one line explaining why.
Earlier messages can drop out of view. Explorer and Mapper retries are visible only when reported to the Coordinator.

For counts, use `/argus:feedback`. Its shareable file, `CLEAN_DIAG.json`, contains only integer counts.
Neither the feedback report nor the file includes internal subagent retry counts.

### Read-only criterion research

Verification refreshes the code map when the configured checkouts are available.
The Mapper traces each criterion to the rendering code, its settings and the list
that supplies the data. The Coordinator saves cited facts with `run plan --research`.
Only the local index holds file and commit references. A new source commit or a
changed file invalidates the old facts at sync. The Explorer reads live values again.

Set `app.qa_tenant_id` in the private workspace config to require a particular tenant.
Argus prepares an isolated copy of the login before the application opens.
A menu or select can use a source-confirmed storage key. Argus checks the
active ID on a successful first-party request for every lease. It never clicks
the switch or changes the saved login.
An unknown switch, a server-side switch or an unexpected active ID blocks browsing.
This setting grants no write permission. For a known redirect, add an exact pair to
`app.expected_redirects` as shown in `config.example.toml`.

Criterion leases start read-only. Use `browser goto --lookup` on other leases.
Install with the reviewed setup or update workflow. The locked dependencies now
include the Python wheel for `graphql-core` to validate GraphQL operations.
Browser writes, probes and arbitrary script evaluation are unavailable in that mode.
Submit the Mapper array before planning with `run plan <run> --research @<file>`
or `--research -`. Keep the file private. After planning only tenant recovery
and research requested by a replan can change facts. Each required tab gets
its own check. Use the full criterion reference from the brief.

1. For each setting, wait in its own control before checking the result.
   For example, use `browser wait "Color: On" --scope <ref> --lease L`.
   Give `--rule "Color=On"`. Separate settings with `|`. Leave prose out of `--rule`.
   The control’s test ID, accessible label or element ID must match the setting name.
2. Wait for the exact prediction on the required screen. For a record, use
   `--scope` on the row or its link and give its stable ID or path in `--data`.
   For a pass, the final wait and `--assert-text` must equal `--expected`.
   For a failure, wait for the actual value in the same field and keep the prediction in `--expected`.
   Give the list path and the exact observed filter, such as `--found-by <AC>="/units | Fault"`.
3. For an empty search, fill or select the filter and wait within the list for
   an explicit empty result such as `No results`. Use
   `--no-match <AC> --found-by <AC>="/units | Fault"` only after checking all pages.
   Use `--missing` for a missing input, blocked read or incomplete search.
   Argus retries missing evidence while the step has another try. A complete search with
   no match immediately leaves the criterion unverified.

### Page evidence

A clean Pre-pass means the automatic checks found no problem. Argus credits an impacted page
only after a reusable criterion check on that page succeeds or an Explorer checks its content.
An Explorer finishes with `argus browser wait "<text>" --scope <ref> --lease L` on the intended
screen. The page result must include `--expected "<text>"` and `--checked "<description>"`.
A click or an idle wait cannot verify a page.

Use `--no-preconditions` only when source evidence establishes the exact static display or
the browser confirmed all inputs to a record-independent rule. Otherwise record the qualifying
item and filter or give the missing evidence. After two attempts, unresolved checks are
`UNVERIFIED`. Reports include the expected result, observed text, evidence and any unresolved
reason. Older Runs retain their original results and available evidence.

### Verify, review and report

Use `/test 123` or `/argus:test 123` to test one ticket. Use the full command name if another skill uses `/test`.
For example, with `project_key = "PROJ"` under `[jira]` in `.argus/config.toml`, both commands test `PROJ-123`.
This setting also controls where Argus files new bugs. To test a different project or leave the setting empty,
give the full key, such as `/test PROJ-123`. A number without a configured project stops before a Run starts.
Only this skill and its shell command `argus run start 123` accept ticket numbers alone.

VERIFY needs a known Build before testing. Choose one source in your private `.argus/config.toml`.

**Manual versions** work without a version endpoint. Leave `[env] version_path` empty or unset.
Enter one or more versions and update them whenever a release changes.

```toml
[env.manual_builds]
web = "1.4.2"
api = "2.1.0"
```

Run `argus env check` and look for `manual: api=2.1.0, web=1.4.2`. Argus sorts the names
and saves the full Build on each Run. Changing, adding or removing a version changes the Build.
Argus cannot detect a deployment if you leave the entries unchanged. Blank versions stop VERIFY.
Use letters, digits, dots, underscores or hyphens in names. Quote names containing dots.
Keep each version on one line without commas, equals signs or control characters.

**Automatic detection** uses your signed-in session. Omit `[env.manual_builds]` and set
`[env] version_path` to the app's version endpoint. Set `build_key` to the field in its JSON
response, for example `meta.build`. The default field is `build`. It must hold a nonblank
string or a number. Argus ignores this field in manual mode.

Both options support `[env] health_path`. During the Pre-pass, the first Build change restarts
the checks. A second change or `--review` requires your decision. After the Pre-pass, a changed
or missing manual Build prevents a pass, even when the Run closes automatically.
Earlier reports keep their original Build.

If VERIFY stops because the Build is unknown, check those settings and run
`argus env check`. Look for the Build itself, even if the service says healthy.
Once it appears, resume with `/argus:test <run>` to retry the Pre-pass on the same Run.
EXPLORE can continue without a Build.

1. Start with `/test 123`. Use `/test 123 --review` to pause for plan approval and decisions at close.
   Use `/test 123 --budget deep` for deeper coverage. The number and full key resume the same open Run for that tenant.
2. Check `argus run status <run>` in a shell. Follow the last `next:` command. Resume in Claude Code with
   `/argus:test <run>` or `/argus:explore <run>`.
3. If prompted, sign in, restore a missing tool or supply a missing route value in `[app.route_params]`.
   At a review pause, answer questions, approve the plan or decide whether to retry or waive a check.
4. Read the path printed by `argus run report <run>`. Default verification can finish **BLOCKED** with
   **UNVERIFIED** items such as unclear criteria, inaccessible pages or missing backend logs.
   Resolve the reason and start a new run for fresh evidence.
5. Verification stages a comment. To post it, use `/argus:publish <draft>`, review the exact text and
   approve the permission prompt after confirming publication. Approval covers one payload once.

For CLI help, run `argus help`, `argus map sync --help` or `argus --version`.
In Claude Code, run each Argus command on its own without pipes or chaining.

## Update the plugin and Workspace

1. Finish open runs and clean up live test records with the previous CLI.
2. Update the plugin in a shell.

   ```sh
   claude plugin marketplace update argus
   claude plugin update argus@argus
   ```

3. Run `/reload-plugins` in Claude Code.
4. Run `/argus:update` in each Workspace. Review the preview and sign in again if prompted.

Update compares the installed content with `.argus/setup.json`. It keeps configuration and earlier reports,
backs up old account settings before conversion and leaves old profiles and encrypted files untouched.
Observe an old bug in a new run before rechecking it.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Browser missing or login times out | Run `argus admin doctor`. Check the Linux browser and display. Retry login and close the window after leaving the sign-in screen. Closing on a blank or error page fails. |
| Signed out on one origin | Review `auth.origins` and the suggested `auth.check_path`. Pick a path that succeeds only when signed in. Review learned sign-in hosts. Setting `app.auth_hosts` explicitly disables learning. |
| `ERR_BLOCKED_BY_CLIENT` | In the browser Network panel, distinguish refused analytics writes from a required app request. Check the destination, method and deny rules before changing host lists. |
| Live updates missing | Check for an event stream with status 200 and a first update. An open stream is normal. With read rules, Argus checks redirects before sending them. If it cannot protect a stream, `redirect.timeout` can interrupt updates. A live criterion needs a current update for the same record from a source-confirmed WebSocket subscription. |
| Sandbox blocks the daemon | Review the local permission changes. If approved, type `! argus admin setup --write-settings` in Claude Code and retry the command. |

To check recovery after an update, run `argus auth status` after login. With no active run,
run `argus admin daemon-stop` and then `argus auth status` again. The second check starts a fresh daemon.
Keep private URLs and credentials out of shared diagnostics.

## How it fits together

- `.claude-plugin/` describes the plugin. `skills/` defines the workflows. `agents/` contains the mapper
  and browser explorer. `hooks/` checks tool use and handles explorer exits.
- Under `lib/argus/`, `surface` handles the CLI and daemon, `engine` coordinates runs and `views` renders output.
  `core` holds shared rules, `codemap` indexes source, `integrations` talks to browsers and services,
  and `store` manages local data.
- The daemon owns the browser. The Workspace keeps its SQLite database in `.argus/argus.db`, evidence in
  `.argus/cas/`, discovered settings in `.argus/discovered.json` and policy in `.argus/guard_policy.json`.
  Setup adds a local Git exclusion for `.argus/` in Git work trees.

See the [specification](docs/ARGUS_V2_SPEC.md) and [architecture map](docs/ARGUS_ARCHITECTURE_MAP.md).

## Development

For a local checkout use `/plugin marketplace add ~/argus`. The manual CLI installer is `./scripts/wsl2_setup.sh`.
The full suite uses Node and npm to build its local test app.

```sh
uv sync
uv run pre-commit install
scripts/test.sh
ARGUS_NO_BROWSER=1 ARGUS_NO_TWIN=1 uv run pytest
uv run ruff format --check . && uv run ruff check . && uv run mypy
shellcheck hooks/gate.sh scripts/wsl2_setup.sh
```

Layer statement budgets are checked in `tests/test_line_budgets.py` and described in section 13 of the specification.

### Check the installed runtime

Run `argus admin doctor` and use the exact absolute path on the
`runtime directory` line. For example, set `runtime` to that path and run
`ls -l "$runtime/hooks"`. A wildcard such as `cd ~/.local/lib/argus/*` can
match several installations. If the command fails, later relative reads
use the old working directory. A shell error alone does not show that
Argus denied the command. Keep vault restrictions in place and run doctor
as the coordinator. Use `/argus:update` to preview any repair before approval.
