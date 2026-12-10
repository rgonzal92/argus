# Only Jira writes are human-gated; app changes run autonomously behind a static deny list

Status: accepted (2026-12-09)

v1 asked the human to approve every change to the app under test before each run, and required an approved time window for actions with effects outside the app. Argus drops per-run approvals: probes and fixture seeding change staging data on their own, and the only human gate is a Jira write, which needs a single-use approval token. In place of approvals stands one static deny list, enforced at the network layer of argus's browser and in the guard, that no Run and no approval can override.

We chose this because v1's approval prompts mostly gated harmless actions and kept runs from finishing unattended, while the dangerous actions are few, known in advance, and better refused outright than asked about each time.

## Considered options

- Keep v1's model (a read-only pre-pass and a run approval for every write): safest, but every Run waits for a human.
- Gate everything except fixtures argus created itself: fewer prompts, still a prompt per Run.
- No deny list: rejected. An unattended probe must not be able to reach an action with effects outside staging.

## Consequences

- The deny list is the only thing between an autonomous probe and a harmful request. It ships empty in git and is filled in on the work laptop. Probes that can write do not run until the human has marked the list reviewed once.
- Teardown removes only what the fixtures ledger says argus created, never a record it did not make.
- v1's approvals, time windows and resolution plans are not ported.
