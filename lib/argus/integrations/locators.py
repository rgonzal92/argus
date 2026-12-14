"""Locators (spec section 8.5): an intent ('reserve button') is found through its anchors in the order test id,
role and accessible name, stable selector, source component, inside the frame its frame chain names.

A cache hit is one store read and one element count. On a miss, argus waits briefly for any anchor to appear (as
long again for higher ones matching nothing when a lower one came first), takes the first that matches one element,
and heals once: its anchors are stored and `heal_count` grows by one. A lost role-and-name anchor marks the locator
`a11y_regressed` and raises a `wcag` signal. A ref that worked becomes an intent through `anchors_from_ref`.

Nothing here takes an aria snapshot: any snapshot of a frame resets the refs the model holds for it (see
snapshot.py). Elements are found with selector queries, and their facts are read by DOM evaluation."""

import contextlib
import functools
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

import msgspec
from playwright.async_api import Error, FrameLocator, Page
from playwright.async_api import Locator as Target

from argus.core.enums import SignalKind
from argus.core.models import FRAME_SEP, JsonValue, Locator
from argus.store import events
from argus.store.navigation import get_locator, record_heal, record_hit, record_usage
from argus.store.signals import record_signal
from argus.store.write_queue import awrite

TEST_ID, ROLE, SELECTOR, COMPONENT = "test_id", "role", "stable_selector", "component_ref"
SETTLE_MS = 1_000  # how long a miss waits for any anchor to render before healing
INTENT_CAP = 60
REF = re.compile(r"(?:f\d+)?e\d+")
LOCATOR_WCAG_PREFIX = "locator:"  # SignalKind.WCAG key prefix for a11y regressions noticed while healing a Locator
_LINE = re.compile(r'^\s*- (?P<role>[\w-]+) "(?P<name>(?:[^"\\]|\\.)*)".*\[ref=(?P<ref>(?:f\d+)?e\d+)\]')
# The facts of one element that make anchors: its test id, and an id that does not look generated.
_FACTS = r"""el => ({
  testId: el.getAttribute('data-testid'),
  selector: el.id && /^[A-Za-z][\w-]*$/.test(el.id) && !/\d{3,}/.test(el.id) ? '#' + CSS.escape(el.id) : null,
})"""
_FRAME_SELECTOR = r"""el => el.id ? '#' + CSS.escape(el.id)
  : el.name ? `iframe[name="${CSS.escape(el.name)}"]`
  : el.title ? `iframe[title="${CSS.escape(el.title)}"]`
  : 'iframe >> nth=' + [...el.ownerDocument.querySelectorAll('iframe')].indexOf(el)"""

Root = Page | FrameLocator


class LocatorMiss(LookupError):
    """No stored locator for the intent, or none of its anchors matches exactly one element."""


@dataclass(frozen=True)
class Resolved:
    target: Target
    anchor: str  # the anchor that matched: test_id, role, stable_selector or component_ref
    stored: Locator  # the anchors stored now, healed ones included
    healed: bool = False
    a11y_regressed: bool = False


def frame_root(page: Page, frame_chain: str) -> Root:
    """Where a locator's anchors are looked up: the page, or the iframe its frame chain leads to."""
    root: Root = page
    for selector in filter(None, frame_chain.split(FRAME_SEP)):
        root = root.frame_locator(selector)
    return root


def _anchors(root: Root, loc: Locator) -> list[tuple[str, Target]]:
    out = []
    if loc.test_id:
        out.append((TEST_ID, root.get_by_test_id(loc.test_id)))
    if loc.aria_role and loc.aria_name:
        role: Any = loc.aria_role  # Playwright types the role as a literal of ARIA roles
        out.append((ROLE, root.get_by_role(role, name=loc.aria_name, exact=True)))
    if loc.stable_selector:
        out.append((SELECTOR, root.locator(loc.stable_selector)))
    if loc.component_ref:
        out.append((COMPONENT, root.locator(f"[data-component={json.dumps(loc.component_ref)}]")))
    if loc.aria_name:
        # Intersect at action time too. A reused id must never select a differently named control.
        named = dict(out).get(ROLE)
        text = (
            root.locator(":not([aria-label]):not([aria-labelledby])")
            .filter(has_text=re.compile(r"^\s*" + re.escape(loc.aria_name) + r"\s*$"))
            .or_(root.locator(f"[aria-label={json.dumps(loc.aria_name, ensure_ascii=False)}]:not([aria-labelledby])"))
        )
        return [
            (kind, target if kind == ROLE else target.and_(named if kind == TEST_ID and named else text))
            for kind, target in out
        ]
    return out


async def _count(target: Target) -> int:
    """How many elements match; -1 for a selector the page cannot parse, or a frame that went away."""
    try:
        return await target.count()
    except Error:
        return -1


async def _attached(targets: list[Target], timeout_ms: int) -> None:
    with contextlib.suppress(Error):  # none rendered in time
        await functools.reduce(Target.or_, targets).first.wait_for(state="attached", timeout=timeout_ms)


async def resolve(
    conn: sqlite3.Connection,
    page: Page,
    page_id: int,
    intent: str,
    *,
    build: str | None = None,
    run_id: str | None = None,
    actor: str = "daemon",
    settle_ms: int = SETTLE_MS,
) -> Resolved:
    """The element an intent names on this page, healing its locator once when its first anchor misses."""
    loc = get_locator(conn, page_id, intent, run_id)
    if loc is None:
        raise LocatorMiss(f"no locator for intent {intent!r} on this page: name the element by its ref in a snapshot")
    anchors = _anchors(frame_root(page, loc.frame_chain), loc)
    if not anchors:
        raise LocatorMiss(f"intent {intent!r} has no anchors")
    if await _count(anchors[0][1]) == 1:
        async with awrite(conn):  # on the event loop: never wait for the lock blocking it
            record_hit(conn, page_id, intent)
            record_usage(conn, run_id, page_id, healed=False)
        return Resolved(anchors[0][1], anchors[0][0], loc)
    await _attached([t for _, t in anchors], settle_ms)
    counts = [await _count(t) for _, t in anchors]
    if 1 in counts and 0 in counts[: counts.index(1)]:  # a lower anchor (a container, say) came before the higher
        await _attached([anchors[i][1] for i in range(counts.index(1)) if counts[i] == 0], settle_ms)
        counts = [await _count(t) for _, t in anchors]
    if 1 not in counts:
        raise LocatorMiss(f"intent {intent!r}: none of {', '.join(n for n, _ in anchors)} matches one element")
    pick = counts.index(1)
    name, target = anchors[pick]
    if pick == 0:  # the first anchor rendered while we waited
        async with awrite(conn):
            record_hit(conn, page_id, intent)
            record_usage(conn, run_id, page_id, healed=False)
        return Resolved(target, name, loc)
    missed = [n for n, _ in anchors[:pick]]
    return await _heal(conn, page, loc, target, name, missed, build=build, run_id=run_id, actor=actor)


async def _heal(
    conn: sqlite3.Connection,
    page: Page,
    loc: Locator,
    target: Target,
    matched: str,
    missed: list[str],
    *,
    build: str | None,
    run_id: str | None,
    actor: str,
) -> Resolved:
    root = frame_root(page, loc.frame_chain)
    test_id, selector = await _dom_anchors(root, target)
    regressed = ROLE in missed and await _count(dict(_anchors(root, loc))[ROLE]) == 0
    healed = msgspec.structs.replace(
        loc,
        test_id=test_id or loc.test_id,
        stable_selector=selector or loc.stable_selector,
        aria_role=None if regressed else loc.aria_role,
    )
    if healed == loc:
        async with awrite(conn):
            record_usage(conn, run_id, loc.page_id, healed=False)
        return Resolved(target, matched, loc)
    payload: dict[str, JsonValue] = {
        "intent": loc.intent,
        "matched": matched,
        "missed": list(missed),
        "a11y_regressed": regressed,
        "old_test_id": loc.test_id,  # ci triage maps a failing getByTestId to the healed one
        "new_test_id": test_id,
    }
    async with awrite(conn):
        record_usage(conn, run_id, loc.page_id, healed=True)
        record_heal(conn, healed, build, a11y_regressed=regressed, run_id=run_id)
        if regressed:
            record_signal(
                conn,
                loc.page_id,
                SignalKind.WCAG,
                f"{LOCATOR_WCAG_PREFIX}{loc.intent}",
                sample=f"{loc.intent}: no element has role {loc.aria_role} named {loc.aria_name!r} any more",
                build=build,
                run_id=run_id,
            )
        if run_id is not None:
            events.append(conn, run_id, actor, "locator.healed", payload, page_id=loc.page_id)
    return Resolved(target, matched, healed, healed=True, a11y_regressed=regressed)


async def _dom_anchors(root: Root, target: Target) -> tuple[str | None, str | None]:
    """The element's test id and stable id selector, each kept only when it matches that element alone."""
    facts = await target.evaluate(_FACTS)
    test_id, selector = facts.get("testId"), facts.get("selector")
    if test_id and await _count(root.get_by_test_id(test_id)) != 1:
        test_id = None
    if selector and await _count(root.locator(selector)) != 1:
        selector = None
    return test_id or None, selector or None


def claim(conn: sqlite3.Connection, loc: Locator) -> Locator:
    """A locator offered from a ref, renamed 'save button 2', 'save button 3' ... while its intent names a stored
    locator of another element (another frame chain, role or name), so it never overwrites that one."""
    place, intent, n = (loc.frame_chain, loc.aria_role, loc.aria_name), loc.intent, 1
    while (old := get_locator(conn, loc.page_id, intent)) and (old.frame_chain, old.aria_role, old.aria_name) != place:
        intent, n = f"{loc.intent[: INTENT_CAP - 4]} {n + 1}", n + 1
    return msgspec.structs.replace(loc, intent=intent)


def ref_role_name(snapshot_text: str, ref: str) -> tuple[str, str] | None:
    """The role and accessible name Playwright printed for a ref, or None when the line shows no name."""
    for line in snapshot_text.splitlines():
        m = _LINE.match(line)
        if m and m["ref"] == ref:
            try:
                name = json.loads(f'"{m["name"]}"')
            except ValueError:
                name = m["name"]
            return m["role"], str(name)
    return None


async def anchors_from_ref(page: Page, page_id: int | None, ref: str, snapshot_text: str = "") -> Locator | None:
    """Turn a ref from the latest snapshot into a locator for a new intent: its frame chain, its test id and id
    selector, and the role and name the snapshot printed for it, each kept when it matches that element alone.
    None when the ref no longer resolves or no anchor is unique."""
    target = page.get_by_ref(ref)
    if await _count(target) != 1:
        return None
    handle = await target.element_handle()
    try:
        frame = await handle.owner_frame()
        chain: list[str] = []
        while frame is not None and frame.parent_frame is not None:
            owner = await frame.frame_element()
            chain.insert(0, await owner.evaluate(_FRAME_SELECTOR))
            await owner.dispose()
            frame = frame.parent_frame
        frame_chain = FRAME_SEP.join(chain)
        root = frame_root(page, frame_chain)
        test_id, selector = await _dom_anchors(root, target)
        role, name = ref_role_name(snapshot_text, ref) or (None, None)
        if role and name:
            role_arg: Any = role
            named = root.get_by_role(role_arg, name=name, exact=True)
            if not await named.evaluate_all("(els, ref) => els.includes(ref)", handle):
                raise LocatorMiss("The control name changed. Take a new snapshot.")
            if await _count(named) != 1:
                role = None  # keep the name as a guard, never as a fallback to a different row
    finally:
        await handle.dispose()
    label = f"{name} {role}" if role and name else test_id or selector
    if not label or page_id is None:
        return None
    return Locator(
        page_id=page_id,
        intent=" ".join(label.lower().split())[:INTENT_CAP],
        frame_chain=frame_chain,
        test_id=test_id,
        aria_role=role,
        aria_name=name,
        stable_selector=selector,
    )
