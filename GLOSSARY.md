# Argus

QA verification of a web app from Jira tickets: argus plans what a ticket's change must be checked for, checks as much as it can without an LLM, sends explorers only where they are needed, and reports the result. It remembers the app between runs.

## Language

### Runs

**Pause** — A break in the pre-pass while a person decides how to proceed after a failed environment check, an expired sign-in, or a Build change.

**Run**:
One verification of a ticket, or one exploration of pages, from its start to its report.
_Avoid_: batch, session, job

**Run mode**:
What a Run is for: VERIFY (a ticket's change) or EXPLORE (pages, with no ticket).

**Run status**:
Where a Run stands in its lifecycle, from created to reported.
_Avoid_: stage, state (alone)

**Ticket**:
A Jira issue whose change a VERIFY Run checks.
_Avoid_: story, issue, work item

**Ticket dossier**:
The compact summary of what is known about a ticket before planning: its change, the code it touches, earlier bugs and open ambiguities.
_Avoid_: dossier (alone), bundle, context

**Ambiguity**:
Something a ticket leaves unclear that needs a human's answer. A blocking one makes the Run wait at plan approval.
_Avoid_: question, clarification

**Assumption**:
What a Run takes to be true while an ambiguity is unanswered.

**Decision**:
An ambiguity a human has answered. It stands for later Runs, so it is not asked again.
_Avoid_: answer, ruling

**Drift**:
A ticket's text changing after its Run was planned. Only a change to its acceptance criteria holds a Gate; any other change is a note.
_Avoid_: staleness

**Coverage obligation**:
One thing a Run owes a check before it may close: an acceptance criterion, an impacted page, a hidden state or a backend sweep.
_Avoid_: case, test case, check

**Page step**:
A check of a **Page** itself. It owns the **Coverage obligations** on that Page except criteria with their own **Criterion step**.

**Criterion step**:
A separate queue step that owns just one acceptance criterion on the **Page** where its result is checked. The **Explorer** may visit other pages to meet the preconditions but must finish on that Page.
_Avoid_: AC page, criterion page

**Blocked step**:
A **Page step** or **Criterion step** that could not be completed. Its reason belongs to that step's latest attempt and stops applying when the step is queued again.

**Unverified**:
An obligation status: looked at, but not truly checked (the explorer ended on another page, made no check, found no matching data, or the sweep was cut short). A check that did not stand is first tried again while its step has tries left; only the last try is recorded Unverified. It does not hold the close Gate, and the Run's QA Status is then BLOCKED, never PASSED.
_Avoid_: partial pass, soft pass

**N/A**

The backend sweep does not apply to this VERIFY Run. The decision records a reason. Relevant backend activity or a change to the page's API dependencies reopens the sweep.

**Hint**:
Guidance for an unsettled criterion from a Jira comment that names it or, if none does, from the code's validation rules for the one field the criterion names. A **Run** keeps the original Hint and any **Criterion step** across re-plans and **Build changes** until the criterion's text changes.
_Avoid_: assumption, answer

**Hinted criterion**:
An acceptance criterion explored against a **Hint**. Whatever the check finds, the criterion ends **Unverified** with the Hint and what was found as its **Unverified reason**.

**Unverified reason**:
Why an obligation ended Unverified: a hint nobody could settle, a check that did not stand, no matching data, an unplaced bug, no log source, a cut-short sweep, or an obligation still open at close. It is stored with the obligation when it is resolved, and the report, the Jira comment and `run status` all read it there.
_Avoid_: note, doubt

**Waiver**:
A human's recorded choice to close a Run with an obligation unverified.
_Avoid_: exclusion, skip

**Gate**:
A point where a Run waits for a human: plan approval or the close decision. A gate passes on its own when there is nothing to decide. Without `--review` the engine also passes what it cannot settle, recording it UNVERIFIED with its reason (ADR 0005).
_Avoid_: amber gate, hold

**QA Status**:
The result fixed when a VERIFY Run closes. A failed obligation linked to a confirmed ticket bug means FAILED. An unlinked confirmed ticket bug or incomplete verification means BLOCKED. Otherwise the Run passes.
_Avoid_: verdict, outcome

**Budget**:
How much LLM exploration a Run may dispatch: lean, standard or deep. It chooses which pages get an explorer and never stops one that is running.
_Avoid_: limit, cap, quota

**Pre-pass**:
The deterministic checks a **Run** performs on its **Pages** before any LLM is involved. A clean load leaves the Page open until a content check succeeds. A blocked **Page step** reopens its Page's clean Pre-pass check, while a blocked **Criterion step** leaves it intact.
_Avoid_: precheck, dry run

### Actors

**Coordinator**:
The main agent session that drives a Run and talks to the human.
_Avoid_: orchestrator, main session

**Explorer**:
The agent that investigates one page in the browser under a lease.
_Avoid_: tester, worker

**Mapper**:
The agent that resolves code-map links the parser could not.

**Brief**:
What an explorer is handed for one page: its obligations, what the pre-pass found there, and the known bugs to leave alone.
_Avoid_: prompt

**Lease**:
An **Explorer**'s time-limited claim on one **Page step** or **Criterion step** in a **Run**.
_Avoid_: lock

**Lease availability**:
Whether a **Run** has room for another **Lease** under the **Workspace**'s current limit across all Runs and a lean Run's limit of one. A lower limit restricts new claims and leaves live Leases intact.

**Test account**
The single account the human signs in to for a **Workspace**. Every Run in that Workspace uses its session.

**Sign-in host**:
A host the sign-in chain passes through (an identity provider, an MFA host), which takes writes only while signing in; learned at `auth login` unless set.
_Avoid_: auth domain

**Route value**:
A real value for a route's `:name` part, set in `[app.route_params]` or learned from a visited URL, a link, the ticket or a path the tests repo opens; never made up.
_Avoid_: route param (alone), sample id

**Module route**:
A route of a module app that a shell mounts under a splat route, opened at the URL the shell serves it on.
_Avoid_: micro-frontend route

**Sweep**:
The backend log search before the close **Gate**, covering trace captures and the lifetime of each temporary **Fixture** through teardown or the time the plan was printed, in at most four calls.
_Avoid_: log scan

**Sweep plan**:
The exact ordered set of log calls given to the **Coordinator** for a **Sweep**, including their time ranges and IDs. Results require a saved plan and exactly one reply per call in that order, even when a call returns no log lines.

**Warm profile**:
The test account's persistent browser profile kept open and refreshed between Runs so its sign-in stays active.
_Avoid_: browser session, warm context

### The app under test

**Page**:
One screen of the app, identified by its route pattern.
_Avoid_: screen, view

**Section**:
A page with no URL of its own, identified by its host page plus the path of clicks that opens it.
_Avoid_: subpage, tab

**Tenant**:
One of the separate sets of data the app keeps, which the test account can switch between.
_Avoid_: customer, organization, account

**Build**:
The version of the app on staging when something was observed. Argus reads it from a version endpoint or combines the versions entered in `[env.manual_builds]` in alphabetical order by name.
_Avoid_: release, version, deploy

**Build change**:
The current Build differs from the one a Run's results came from. Adding, removing or changing a manual version counts. Reordering entries has no effect. During the Pre-pass the Run starts over once on its own. A second change or `--review` requires a human's yes at the plan Gate. After the Pre-pass the Run continues but cannot end PASSED on results from two Builds.
_Avoid_: redeploy, new release, version bump

**Staging**:
The environment argus tests, and the only hosts it may change: by default the host of `base_url` and of each sign-in origin.
_Avoid_: QA environment, test env

**Code map**:
What argus knows about the app from its source: routes, components, state, API operations, backend handlers and validation rules, and how they connect. A criterion hint can include validation rules from a component’s imported schema. It cannot verify an obligation.
_Avoid_: shadow graph, index

**Impact**:
The pages a change can reach, ranked by risk.
_Avoid_: blast radius, impact map

**Dark feature**:
Behaviour the source reveals that no ticket or menu documents: a query parameter, a flag, a permission guard, a stored key or a hidden overlay.
_Avoid_: hidden feature

**App dossier**:
The rendered list of an app's dark features.
_Avoid_: dossier (alone)

### Checks and findings

**Monitor**:
A passive watcher that records problems while pages are used: script errors, failed or slow requests, broken images, bad text, accessibility and layout faults. A monitor never changes the app. It retries an unknown page on the next observation.
_Avoid_: listener, invariant

**Probe**:
A scripted action argus performs to provoke a fault: a double submit, boundary inputs, an interrupted navigation or a network fault. A probe may change app data.
_Avoid_: heuristic, chaos test

**Signal**:
Something a monitor recorded that no bug explains. A signal never changes QA Status.
_Avoid_: error, warning, finding

**Bug**:
A problem in the app: SUSPECTED when seen once, CONFIRMED when reproduced in a fresh browser context.
_Avoid_: defect, issue, finding

**Fingerprint**:
The identity of a bug, derived from where and how it fails, so the same failure is recognised when seen again.
_Avoid_: hash

**Sighting**:
One Run observing a bug on a build.

**Regression**:
A fixed bug sighted again on a newer build.

**Evidence**:
The stored record that shows a finding: a screenshot, the page's structure, recent requests, backend logs.

**Silent write**:
A write the app answered as saved that a later read of the same record does not show.
_Avoid_: fake save, lost update

**Deny list**:
The actions argus must never perform on the app, whatever the Run. No approval overrides it.
_Avoid_: hard ban, safety rule, blocklist

### Navigation memory

**Locator**:
How argus finds one element on a page, kept as several independent anchors.
_Avoid_: selector

**Heal**:
Replacing a locator anchor that stopped matching with one that matches now.

**Macro**:
A recorded sequence of steps that brings the browser to a known state on a page.
_Avoid_: script, setup path

**Fixture**:
A temporary record argus must remove, or a designated record whose original values it must restore.
_Avoid_: test data, seed (noun)

**Seed recipe**:
The steps that create one kind of fixture and the steps that remove it again. A probe that changes app data runs only where a seed recipe or a restore recipe exists.
_Avoid_: factory, setup script

**Reusable check**:
A **Macro** with the expected visible text for one acceptance criterion. It verifies that criterion only when the text still matches the criterion recorded and the expected result appears on the target **Page**.

**Discovery**:
What `admin setup --discover` reads off the local source at no token cost and keeps in `.argus/discovered.json`: repos, code-map names, deny-list candidates and seed recipes. `config.toml` wins over it, and a discovered seed recipe runs only after the deny list was reviewed with it.
_Avoid_: auto-config, bootstrap

**Seeded locator**:
A locator read from the tests repo that argus has not yet confirmed on any build.

**Restore recipe**:
For a designated test record that cannot be created: the read that captures its Baseline and the call that writes the Baseline back after a probe has changed it. A seed recipe for the same call is preferred.
_Avoid_: rollback, snapshot

**Baseline**:
A designated record's values as a restore recipe read them before a probe changed the record; entered in the fixtures ledger before the first change. (A page's visual baseline is its stored screenshot; say which.)
_Avoid_: backup

### Jira boundary

**Draft**:
A Jira write argus has prepared and not sent: a new bug ticket or a comment.
_Avoid_: bug report, staged ticket

**Approval token**:
A single-use, short-lived permission for one draft, minted only after the human approves its exact content. Kept in `.argus/approvals/`, which the first one creates; a Run's plan approval is a Run event, not a token.
_Avoid_: confirm hash, approval (alone)

**Publish**:
Sending one approved draft to Jira. If Jira accepts the write but local recording fails, the draft stays claimed. A human checks Jira, then uses `argus bug reconcile` to record the result locally. A missing write needs a fresh draft and approval.
_Avoid_: submit, file

### Building argus

**Workspace**:
The folder that holds `.argus/` for one staging app. Its sources may also live in nearby folders.
_Avoid_: project dir

**Workspace update**
An approved change that brings an existing Workspace and its CLI into sync with the installed plugin.

**Brain**:
The local-only store of authorized facts about the work app, kept on the personal machine and never in this repo.

**Gap Card**:
A multiple-choice question about the work environment that the human answers on the work laptop without using an LLM.
_Avoid_: knowledge gap (the Brain's word for the open question itself)

**Synthetic twin**:
The fictional app argus is tested against.
_Avoid_: fixture app, mock app

**Clean-room**:
The rule that nothing specific to the work app enters this repo's tracked files.

**Debrief**
A prompt about problems with Argus in the visible conversation. It uses generic descriptions only.
A human must review it before copying it to a private builder chat.

**Guard**:
The check that runs before and after every tool call and refuses the ones argus forbids.
_Avoid_: hook (alone), firewall

**Fence**:
One rule the guard enforces.
