"""What the engine is handed instead of importing it. The engine depends on core and store only; the code map,
the Jira reader, the browser check and the env check reach it through these shapes, wired by the surface.

Never call an injected function inside a store write: integrations helpers open their own write transactions.
"""

from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import Protocol

from argus.core.models import (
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
from argus.store import decisions

BUG_REVERIFIED = "bug.reverified"
SWEEP_RECORDED = "sweep.recorded"


def unplaced_question(run_id: str, bug_id: str) -> str:
    """The close-Gate question for a bug the code map cannot place."""
    return decisions.run_question(run_id, f"The code map cannot place bug {bug_id}: is it the ticket's own change?")


__all__ = [
    "BROWSER_STEP",
    "BUG_REVERIFIED",
    "ENV_WARNING",
    "EXPECT_OP",
    "NET_TRACE",
    "SWEEP_RECORDED",
    "CodeFacts",
    "EnvReport",
    "Hit",
    "PageCheck",
    "PageOutcome",
    "PageTask",
    "ac_macro_name",
    "ac_macro_prefix",
    "unplaced_question",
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

    def touched_files(self, ticket_key: str) -> set[str]:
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

    def place(self, page_id: int, obs: BugObservation) -> set[str] | None:
        """Files the bug's page, endpoint or top stack frame connect it to; None when the map cannot place it."""
        ...


PageCheck = Callable[[PageTask], Awaitable[PageOutcome]]
