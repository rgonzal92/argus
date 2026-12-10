"""What the engine is handed instead of importing it. The engine depends on core and store only; the code map,
the Jira reader, the browser check and the env check reach it through these shapes, wired by the surface.

Never call an injected function inside a store write: integrations helpers open their own write transactions.
"""

from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import Protocol

from argus.core.enums import PrepassResult
from argus.core.fingerprint import content_hash
from argus.core.models import BugObservation, JsonValue, MonitorHit, Struct

BROWSER_STEP = "browser.step"  # one browser command an explorer ran; bug reverify replays them
EXPECT_OP = "expect"  # a browser.step whose value is text that showed a bug: bug reverify waits for it
NET_TRACE = "net.trace"  # a trace id the pre-pass saw on a page; the backend sweep queries by it


def ac_macro_prefix(ticket_key: str) -> str:
    """What the names of every macro recorded for the ticket's acceptance criteria start with."""
    return f"ac:{ticket_key}:"


def ac_macro_name(ticket_key: str, ac_id: str, text: str) -> str:
    """The name of the macro recorded for an acceptance criterion, 'ac:<ticket>:<AC id>:<hash of its text>';
    replaying it cleanly verifies the criterion. AC ids are positional, so the text's hash keeps a macro recorded
    for a criterion's old text from verifying its rewrite."""
    return f"{ac_macro_prefix(ticket_key)}{ac_id}:{content_hash(text.encode())[:8]}"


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


ReadTicket = Callable[[str], JsonValue]  # ticket key -> the ticket JSON; integrations.jira.view fits


class PageTask(Struct, frozen=True):
    """One run page for the pre-pass check."""

    run_id: str
    page_id: int
    route: str
    build: str | None
    persona: str
    tenant: str | None = None
    macro: str | None = None  # the page's macro, replayed to reach it; else the check goes to the route
    ac_macros: tuple[str, ...] = ()  # macros recorded for the page's open acceptance criteria (ac_macro_name)


class PageOutcome(Struct, frozen=True):
    """What the pre-pass check found on one page."""

    result: PrepassResult
    hits: tuple[MonitorHit, ...] = ()  # the dispatch decision reads these, not the signals table
    findings: tuple[BugObservation, ...] = ()
    ac_passed: tuple[str, ...] = ()  # ids of the acceptance criteria whose macro and assertion passed
    trace_ids: tuple[str, ...] = ()
    evidence_cas: tuple[str, ...] = ()
    error: str = ""  # why the page could not be checked, when result is ERROR
    auth_expired: bool = False  # the persona's sign-in expired: the page is an ERROR and the Run waits for a new one


PageCheck = Callable[[PageTask], Awaitable[PageOutcome]]


ENV_WARNING = "env.warning"  # the pre-pass went on despite an env check warning (an unknown Build, say)


class EnvReport(Struct, frozen=True):
    """`env check`: the deployed Build and service health. Unhealthy holds a Run (T7, `detail` says why); a warning
    does not (an unknown Build turns build tracking off)."""

    build: str | None
    healthy: bool
    detail: str = ""
    warning: str = ""
