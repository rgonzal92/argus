# What argus decides without a human

Status: accepted (2026-12-12)

A Run started without `--review` goes from `run start` to `REPORTED` with no human prompt. The engine may decide, by fixed rules and at zero LLM tokens, only things that can never turn a doubt into a verdict. Anything it cannot settle is recorded `UNVERIFIED` with its reason, so the Run ends `BLOCKED`: never `PASSED`, and never `FAILED` on a guess.

The engine decides alone:

- A criterion with an open `?`/`TBD` question gets no explorer step and is `UNVERIFIED` at plan time. Its question stays open for the human; an answer counts from the next Run.
- A bug the code map cannot place is not the ticket's own, and one `anomaly` obligation naming it is `UNVERIFIED`.
- At the close Gate an obligation nobody resolved is `UNVERIFIED`.
- The first drift of a Run is re-planned once, and the first Build change restarts the pre-pass once. A second of either waits for a human.
- A backend sweep with no single Loki datasource is `UNVERIFIED`. `[grafana] sweep = false` plans no sweep, and the report says no log check ran.

What the code or a Jira comment says about an open criterion is a hint. It is printed in the reason, an explorer checks the app against it, and whatever the explorer records stays `UNVERIFIED`: a hint decides nothing.

Still a human's, on purpose: every Jira write (`/argus:publish`, ADR 0001), `admin setup --deny-reviewed`, `auth login`, an unhealthy environment or a dead sign-in, a second drift or Build change, and fixtures that cannot be torn down. `--review` restores every pause. The Coordinator agent never answers, approves, waives, re-queues or aborts on its own; it only runs the command `next:` names.

The approved VERIFY reliability changes require a Run-specific human Decision for each page without a current frontend route declaration. This exception applies even without `--review`. A general approval cannot replace the page Decision. EXPLORE keeps its target selection.

The enabled backend sweep also requires a Run-specific Decision when verified changes leave applicability unclear, even without `--review`. Only verified frontend stylesheet changes qualify for automatic N/A. A human can confirm N/A for an uncertain change. Evidence of backend involvement reopens the sweep in either case.

## Considered options

- Let code evidence settle an open criterion: rejected. A field-name match can be wrong, and a wrong match would produce a wrong QA Status.
- Treat an unplaced bug as the ticket's own: rejected. It would fail Runs for bugs the change did not cause.
- Keep the pauses and let the Coordinator agent answer them: rejected. A model would then decide a verdict.

## Consequences

- Runs that used to pause now close `BLOCKED`. The report and `run status` print the reason of each `UNVERIFIED` obligation.
- `BLOCKED` is more common and means "a human has something to read", not "the app is broken".
