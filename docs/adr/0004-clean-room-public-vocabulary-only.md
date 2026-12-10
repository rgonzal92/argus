# Clean-room: tracked files use public vocabulary only

Status: accepted (2026-12-09)

Argus is built on a personal machine that cannot reach the work app, from facts about that app held in a local-only store (the Brain). Tracked files in this repo may name public frameworks and generic architectural patterns, and nothing specific to the work app: no product, module, route, component, operation, field or flag names, no counts or sizes, no hostnames, ticket keys or other identifiers, and nothing the Brain marks restricted. The repo being private does not relax this.

Anything app-specific that argus needs at runtime (the names code-map rules key on, the deny list, hosts, Jira fields) lives in untracked configuration on the work laptop.

## Considered options

- Commit anything the Brain already screened: rejected. Screening stops secrets and hostnames, not structural detail such as counts and layouts.
- Keep argus stack-agnostic and write all rules on the laptop: rejected. It would spend rationed work tokens on building argus.

## Consequences

- Code-map rules in git match public framework shapes. App-specific identifiers are parameters read from untracked configuration.
- The synthetic twin is a fictional app in an unrelated domain that reproduces the generic patterns only.
- Questions about the work environment go to the human as Gap Cards, answered without an LLM. Answers are stored in the Brain, not here.
- A hygiene test fails the suite on non-reserved hostnames, databases, secrets or runtime data in tracked files.
