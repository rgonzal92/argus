---
name: feedback
description: Show what made recent argus Runs cost more than they should (locator heals, failed macros, expired leases, blocked pages, refused requests, token spend and pre-pass savings) and produce a counts-only diagnostic to share. Use when asked how argus is doing, why a Run was slow or expensive, or for feedback for the argus maintainers.
argument-hint: "[--days <n>]"
---

1. `argus feedback analyze [--days <n>]` (default: the last 7 days): show its hints as printed.
2. Token spend per Run and budget: `argus admin quota`.
3. Locator health for a page that heals often: `argus nav stats`.
4. To share with the maintainers: `argus admin clean-diag`. It writes CLEAN_DIAG.json with integer counts only and prints the path. Share that file as is.

Share only CLEAN_DIAG.json as a diagnostic file. Never paste app text, routes, hosts, ticket text or screenshots into feedback.
Neither feedback nor CLEAN_DIAG.json reports internal subagent retry counts.
For problems with Argus in this chat, the human can run `/argus:debrief` separately. They must review the generic prompt before copying it to a private builder chat.
