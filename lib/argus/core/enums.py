"""Closed vocabularies. Each one matches a CHECK list in store/schema.sql (pinned by a test)."""

from enum import StrEnum


class RunMode(StrEnum):
    VERIFY = "VERIFY"
    EXPLORE = "EXPLORE"


class RunStatus(StrEnum):
    CREATED = "CREATED"
    HYDRATED = "HYDRATED"
    PLANNED = "PLANNED"
    AWAITING_PLAN_APPROVAL = "AWAITING_PLAN_APPROVAL"
    PREPASS_RUNNING = "PREPASS_RUNNING"
    DISPATCHED = "DISPATCHED"
    EXPLORING = "EXPLORING"
    AWAITING_CLOSE_DECISION = "AWAITING_CLOSE_DECISION"
    CLOSED = "CLOSED"
    REPORTED = "REPORTED"
    ABORTED = "ABORTED"


class BudgetMode(StrEnum):
    LEAN = "lean"
    STANDARD = "standard"
    DEEP = "deep"


class QAStatus(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"


class PageQueueStatus(StrEnum):
    QUEUED = "QUEUED"
    CLEARED = "CLEARED"
    CLAIMED = "CLAIMED"
    DONE = "DONE"
    BLOCKED = "BLOCKED"


class ObligationKind(StrEnum):
    ACCEPTANCE_CRITERION = "acceptance_criterion"
    IMPACTED_PAGE = "impacted_page"
    DARK_FEATURE = "dark_feature"
    BACKEND_SWEEP = "backend_sweep"
    ANOMALY = "anomaly"
    DRIFT = "drift"


class ObligationStatus(StrEnum):
    OPEN = "OPEN"
    NOT_APPLICABLE = "N/A"
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    WAIVED = "WAIVED"
    UNVERIFIED = "UNVERIFIED"  # an explorer could not truly check it (wrong page, no check, no data): never PASSED


class BugStatus(StrEnum):
    SUSPECTED = "SUSPECTED"
    CONFIRMED = "CONFIRMED"
    FILED = "FILED"
    FIXED = "FIXED"
    INVALID = "INVALID"
    REGRESSED = "REGRESSED"


class Severity(StrEnum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class MacroOp(StrEnum):
    GOTO = "goto"
    CLICK = "click"
    FILL = "fill"
    SELECT = "select"
    PRESS = "press"
    WAIT = "wait"


class FixtureStatus(StrEnum):
    LIVE = "LIVE"
    TORN_DOWN = "TORN_DOWN"
    ORPHANED = "ORPHANED"


class DraftAction(StrEnum):
    CREATE_BUG = "create_bug"
    COMMENT = "comment"


class TokenKind(StrEnum):
    BRIEF = "brief"
    BROWSER_OUTPUT = "browser_output"
    CLI_OUTPUT = "cli_output"
    PREPASS_SAVED = "prepass_saved"


class DraftStatus(StrEnum):
    STAGED = "STAGED"
    PUBLISHED = "PUBLISHED"
    DISCARDED = "DISCARDED"
    FAILED = "FAILED"


class SignalKind(StrEnum):
    JS_ERROR = "js_error"
    CONSOLE_ERROR = "console_error"
    HTTP_ERROR = "http_error"
    GRAPHQL_ERROR = "graphql_error"
    SLOW_CALL = "slow_call"
    BROKEN_IMAGE = "broken_image"
    BAD_TEXT = "bad_text"
    HYDRATION = "hydration"
    WCAG = "wcag"
    OVERFLOW = "overflow"
    SCHEMA_DRIFT = "schema_drift"
    VISUAL_DRIFT = "visual_drift"
    SILENT_WRITE = "silent_write"  # a write answered 2xx, and a later read shows none of what it changed


class PrepassResult(StrEnum):
    CLEAN = "clean"
    ANOMALY = "anomaly"
    ERROR = "error"


class PageReason(StrEnum):
    """Why a page is in a Run's queue."""

    TICKET = "ticket"
    IMPACT = "impact"
    DARK_FEATURE = "dark_feature"
    TARGET = "target"
    ANOMALY = "anomaly"


class ResolvedBy(StrEnum):
    PREPASS = "prepass"
    EXPLORER = "explorer"
    COORDINATOR = "coordinator"
    HUMAN = "human"
