"""What the engine is handed instead of importing it. The engine depends on core and store only; the code map,
the Jira reader, the browser check and the env check reach it through these shapes, wired by the surface.

Never call an injected function inside a store write: integrations helpers open their own write transactions.
"""

from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import Protocol

from argus.core.models import (
    BROWSER_EVIDENCE,
    BROWSER_STEP,
    ENV_WARNING,
    EXPECT_OP,
    NET_TRACE,
    BugObservation,
    EnvReport,
    PageOutcome,
    PageTask,
    ac_macro_name,
    ac_macro_prefix,
)

TRANSITION_EVENT = "run.transition"
BUILD_CHANGED = "env.build_changed"
BUG_OBSERVED = "bug.observed"  # a sighting; its payload's `via` says what placed the bug (None: nothing could)
BUG_REVERIFIED = "bug.reverified"
SWEEP_RECORDED = "sweep.recorded"
PAGE_RECORDED = "page.recorded"  # an explorer's result for its leased step
PREPASS_PAGE = "prepass.page"  # one page's pre-pass outcome: result, evidence, hit count, bugs, error


__all__ = [
    "BROWSER_EVIDENCE",
    "BROWSER_STEP",
    "BUG_REVERIFIED",
    "BUILD_CHANGED",
    "ENV_WARNING",
    "EXPECT_OP",
    "NET_TRACE",
    "PREPASS_PAGE",
    "SWEEP_RECORDED",
    "TRANSITION_EVENT",
    "CodeFacts",
    "EnvReport",
    "Hit",
    "PageCheck",
    "PageOutcome",
    "PageTask",
    "ac_macro_name",
    "ac_macro_prefix",
]


class Hit(Protocol):
    """A page a change reaches, best first. codemap.impact.ImpactHit fits."""

    @property
    def page_id(self) -> int: ...
    @property
    def route(self) -> str: ...
    @property
    def score(self) -> float: ...


class CodeFacts(Protocol):
    """The code map, as the engine sees it. A file is named by its file key, '<repo_id>:<rel_path>'."""

    def sweep_required(self, ticket_key: str) -> bool | None:
        """True for backend or API involvement, False for verified presentation alone, None to ask."""
        ...

    def touched_files(self, ticket_key: str) -> set[str] | None:
        """Files changed by the commits that name the ticket."""
        ...

    def impact_of_files(self, files: Collection[str]) -> Sequence[Hit]:
        """Pages a change to these files can reach, best first."""
        ...

    def impact_of_pages(self, page_ids: Collection[int]) -> Sequence[Hit]:
        """Pages reached from the code these pages are built from (an EXPLORE Run's targets), best first."""
        ...

    def search_code(self, text: str, *, limit: int = 20) -> Sequence[Hit]:
        """Pages reached from the code nodes whose names match the text (any text: it is never read as a query
        language), at most `limit`, best first."""
        ...

    def dark_features(self, page_id: int) -> dict[str, list[str]]:
        """Flags, query parameters, guards, storage keys and overlays of the page, by kind."""
        ...

    def services(self, page_id: int) -> list[str]:
        """Backend service names the page reaches: the log-query selectors."""
        ...

    def criterion_hint(self, page_id: int, text: str) -> str: ...

    def place(self, page_id: int, obs: BugObservation) -> tuple[set[str], str] | None:
        """The files the bug's endpoint or top stack frame connect it to (else its page's components), and what
        placed it, as a note for people; None when the map cannot place it."""
        ...


PageCheck = Callable[[PageTask], Awaitable[PageOutcome]]
