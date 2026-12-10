"""Structs that cross layer boundaries."""

from typing import Any

import msgspec

from argus.core.enums import BugStatus, DraftAction, FixtureStatus, MacroOp, Severity, TokenKind

# msgspec cannot decode recursive aliases, so nesting below the first level is Any.
JsonValue = str | int | float | bool | None | list[Any] | dict[str, Any]
encode_json = msgspec.json.Encoder().encode
decode_json_object = msgspec.json.Decoder(dict[str, JsonValue]).decode


class Struct(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    pass


class Event(Struct, frozen=True):
    seq: int
    run_id: str
    actor: str
    event_type: str
    payload: dict[str, JsonValue]
    ts_ms: int
    page_id: int | None = None
    trace_id: str | None = None


class TokenTotals(Struct, frozen=True):
    kind: TokenKind
    entries: int
    est_tokens: int


class BugObservation(Struct, frozen=True):
    """What a monitor or explorer saw, before it is matched to a known bug."""

    route_pattern: str
    title: str
    symptom: str
    severity: Severity
    http_status: int | None = None
    error_class: str | None = None
    top_frame: str | None = None
    endpoint: str | None = None


class BugHit(Struct, frozen=True):
    bug_id: str
    title: str
    status: BugStatus
    score: float
    tier: int  # 1 exact fingerprint, 2 full-text fusion, 3 after the MinHash rerank


FRAME_SEP = " >>> "  # joins the iframe selectors of a frame_chain, outermost first


class Locator(Struct, frozen=True):
    page_id: int
    intent: str
    frame_chain: str = ""
    test_id: str | None = None
    aria_role: str | None = None
    aria_name: str | None = None
    stable_selector: str | None = None
    component_ref: str | None = None


class MacroStep(Struct, frozen=True):
    op: MacroOp
    target: str = ""  # an intent, or a route for goto
    value: str = ""  # never a secret


class NavMacro(Struct, frozen=True):
    name: str
    target_page_id: int
    steps: tuple[MacroStep, ...]
    writes: bool = False


class Fixture(Struct, frozen=True):
    run_id: str
    kind: str
    remote_id: str
    teardown_op: str
    teardown_args: dict[str, JsonValue]
    tenant: str | None = None
    fixture_id: int = 0
    status: FixtureStatus = FixtureStatus.LIVE


class ApprovalToken(Struct, frozen=True):
    token_id: str
    draft_id: str
    action: DraftAction
    target_key: str
    payload_sha256: str
    expires_ms: int
