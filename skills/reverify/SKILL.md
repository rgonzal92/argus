---
name: reverify
description: Give SUSPECTED argus bugs their second strike by replaying the recorded browser steps in a fresh context. Use when asked to reverify, re-check, reproduce or confirm a bug argus found.
argument-hint: "[<bug id> ...]"
---

Reverify: $ARGUMENTS

1. No ids given: `argus bug search --status SUSPECTED` lists the candidates; take them all, oldest first.
2. For each bug, one at a time: `argus bug reverify <bug>`. Keep `--run <run>` when following a Run’s command. It replays the steps that led to the bug and prints the outcome:
   - `reproduced`: the bug is CONFIRMED;
   - `not reproduced`: the steps ran and the failure did not show; it stays SUSPECTED;
   - `could not be checked: <why>`: no verdict; it stays SUSPECTED and is reported "to check". Tell the human the why. A bug the backend sweep found is in the logs, not on a page: show it with `argus bug show <bug>` and let the human decide.
3. If a line ends with `next:`, follow it (a Run waiting on this reverify moves on).
4. Summarize: confirmed, still suspected, and why. Suggest `/argus:bug <bug>` to stage a confirmed one.

Do not change a bug's status by hand here; `bug reverify` decides. Exit 3 (no daemon or browser): show the message and stop.
