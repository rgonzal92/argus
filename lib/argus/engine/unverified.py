"""The Unverified reason: why an obligation ended Unverified, in words a person reads.

Every reason the engine sets is stored with the obligation (`coverage_obligations.waiver_reason`) when it is resolved:
`coverage.resolve` refuses an UNVERIFIED with none. The report, the staged Jira comment and `run status` read it
there and nowhere else. While an obligation is OPEN the same column may hold a hint (`coverage.note`), which becomes
its reason when it closes. The texts below are the reasons the engine gives; a downgrade gives its own.
"""

from argus.core.observability import MAX_SWEEP_CALLS

NOT_SETTLED = "not settled in the ticket and nobody answered its question: nothing to check it against"
HINTED = ". A hint from the code, matched by field name and checked by nobody: "
COMMENTED = ". A Jira comment names it (a hint, checked by nobody): "
_RECORDED = "; recorded "  # after an unsettled criterion's hint: what its explorer found, which decides nothing
NOT_RESOLVED = "still open when the Run closed: no explorer verified or failed it"
UNPLACED_TEXT = "Whether this bug is the ticket's own change"
UNPLACED = "the code map cannot place the bug, so nothing says whether the ticket's change caused it"
NO_LOG_SOURCE = "the backend sweep did not run: the Grafana server lists no single Loki datasource"
NOTHING_TO_QUERY = "the backend sweep read no log: no backend service or no trace or fixture id to look up"
NO_LOG_CHECK = "No backend log check ran ([grafana] sweep = false)."  # no obligation: said where the sweep would be


def recorded(hint: str, found: str) -> str:
    """The reason of an unsettled criterion that was explored for its hint: the hint, then what the explorer found."""
    return f"{hint}{_RECORDED}{found}"


def hint_of(reason: str | None) -> str | None:
    """The hint a `recorded` reason starts with; None for any other reason. A Build change reopens the criterion
    with it: the ticket is as unsettled on the new Build."""
    return reason.rpartition(_RECORDED)[0] or None if reason else None


def build_moved(old: str, new: str) -> str:
    """The reason of the drift obligation a Build change after the pre-pass leaves: nothing was checked twice."""
    return f"the Build changed from {old} to {new} after the pre-pass: the Run's results come from both"


def partial(swept: int, left: int) -> str:
    """The sweep's reason when the call cap cut it short and nothing failed."""
    return (
        f"backend sweep PARTIAL: {swept} of {swept + left} ids swept,"
        f" {left} left out past the {MAX_SWEEP_CALLS}-call cap"
    )
