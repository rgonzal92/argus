"""Phase 5 store additions: the Grafana datasources `admin setup --grafana` stores, and the signal reads and status
changes behind `bug search --signals`, `bug update --ignore` and the page dossier."""

import sqlite3

import pytest

from argus.core.enums import Severity, SignalKind
from argus.core.models import BugObservation
from argus.store import bugs, grafana, signals
from argus.store.pages import ensure_page

# ---------------------------------------------------------------- grafana_sources


def test_grafana_sources_round_trip_and_replace_by_kind(conn: sqlite3.Connection) -> None:
    assert grafana.source(conn, "loki") is None and grafana.source(conn, "tempo") is None
    loki = grafana.GrafanaSource(
        kind="loki", datasource_uid="loki-1", label_keys=("service_name", "level"), service_label="service_name"
    )
    tempo = grafana.GrafanaSource(kind="tempo", datasource_uid="tempo-1", label_keys=(), service_label="service.name")
    grafana.put_sources(conn, [loki, tempo], ts_ms=10)
    assert grafana.source(conn, "loki") == grafana.GrafanaSource(
        kind="loki",
        datasource_uid="loki-1",
        label_keys=("service_name", "level"),
        service_label="service_name",
        cached_ms=10,
    )
    assert [s and s.kind for s in (grafana.source(conn, "loki"), grafana.source(conn, "tempo"))] == ["loki", "tempo"]
    grafana.put_sources(
        conn, [grafana.GrafanaSource(kind="loki", datasource_uid="loki-2", service_label="app")], ts_ms=20
    )
    got = grafana.source(conn, "loki")
    assert got is not None and (got.datasource_uid, got.label_keys, got.service_label, got.cached_ms) == (
        "loki-2",
        (),
        "app",
        20,
    )
    assert grafana.source(conn, "tempo") is not None  # a kind not in the new list is kept


def test_a_grafana_source_of_an_unknown_kind_is_refused(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        grafana.put_sources(conn, [grafana.GrafanaSource(kind="prometheus", datasource_uid="p", service_label="job")])


# ---------------------------------------------------------------- signals


def _bug(conn: sqlite3.Connection, page_id: int) -> str:
    obs = BugObservation(route_pattern="/dashboard", title="NaN badge", symptom="NaN", severity=Severity.HIGH)
    return bugs.insert_bug(conn, obs, page_id=page_id, fingerprint="f" * 64)


def test_active_lists_active_signals_most_seen_first(conn: sqlite3.Connection) -> None:
    dash, members = ensure_page(conn, "/dashboard"), ensure_page(conn, "/members")
    a = signals.record_signal(conn, dash, SignalKind.BAD_TEXT, "NaN|badge", sample="NaN", build="b1", ts_ms=10)
    b = signals.record_signal(conn, members, SignalKind.JS_ERROR, "TypeError|x", ts_ms=20)
    c = signals.record_signal(conn, dash, SignalKind.WCAG, "label|input", ts_ms=30)
    conn.execute("UPDATE signals SET seen_runs = 3 WHERE signal_id = ?", (b,))
    got = signals.active(conn)
    assert [s.signal_id for s in got] == [b, c, a]
    first = got[-1]
    assert first.kind is SignalKind.BAD_TEXT
    assert (first.page_id, first.route, first.kind, first.sig_key, first.sample) == (
        dash,
        "/dashboard",
        SignalKind.BAD_TEXT,
        "NaN|badge",
        "NaN",
    )
    assert (first.status, first.bug_id, first.seen_runs, first.last_build, first.last_seen_ms) == (
        "ACTIVE",
        None,
        1,
        "b1",
        10,
    )
    assert [s.signal_id for s in signals.active(conn, page_id=dash)] == [c, a]
    assert [s.signal_id for s in signals.active(conn, limit=1)] == [b]


def test_set_status_ignores_and_promotes(conn: sqlite3.Connection) -> None:
    dash = ensure_page(conn, "/dashboard")
    a = signals.record_signal(conn, dash, SignalKind.BAD_TEXT, "NaN|badge", ts_ms=10)
    b = signals.record_signal(conn, dash, SignalKind.JS_ERROR, "TypeError|x", ts_ms=20)
    assert signals.set_status(conn, a, "IGNORED") is True
    bug_id = _bug(conn, dash)
    assert signals.set_status(conn, b, "PROMOTED", bug_id=bug_id) is True
    assert signals.active(conn) == []
    signals.record_signal(conn, dash, SignalKind.BAD_TEXT, "NaN|badge", ts_ms=40)  # a recurring hit stays ignored
    assert signals.active(conn) == []
    row = conn.execute("SELECT status, bug_id FROM signals WHERE signal_id = ?", (b,)).fetchone()
    assert tuple(row) == ("PROMOTED", bug_id)
    assert signals.set_status(conn, b, "ACTIVE") is True  # back to active drops the bug link
    assert [(s.signal_id, s.bug_id) for s in signals.active(conn)] == [(b, None)]
    assert signals.set_status(conn, 999, "IGNORED") is False


def test_known_keys_filters_by_kind_and_status(conn: sqlite3.Connection) -> None:
    dash, members = ensure_page(conn, "/dashboard"), ensure_page(conn, "/members")
    nan = signals.record_signal(conn, dash, SignalKind.BAD_TEXT, "NaN|badge", ts_ms=10)
    signals.record_signal(conn, dash, SignalKind.WCAG, "label|input", ts_ms=20)
    signals.record_signal(conn, dash, SignalKind.WCAG, "control-name|button", ts_ms=30)
    signals.record_signal(conn, members, SignalKind.WCAG, "label|other-page", ts_ms=40)
    ignored = signals.record_signal(conn, dash, SignalKind.JS_ERROR, "TypeError|x", ts_ms=50)
    signals.set_status(conn, ignored, "IGNORED")
    signals.set_status(conn, nan, "PROMOTED", bug_id=_bug(conn, dash))
    wcag = {(SignalKind.WCAG, "label|input"), (SignalKind.WCAG, "control-name|button")}
    every = wcag | {(SignalKind.BAD_TEXT, "NaN|badge"), (SignalKind.JS_ERROR, "TypeError|x")}
    assert signals.known_keys(conn, dash) == every  # every kind and status of this page only
    assert signals.known_keys(conn, dash, kinds=(SignalKind.WCAG,)) == wcag
    assert signals.known_keys(conn, dash, statuses=["IGNORED"]) == {(SignalKind.JS_ERROR, "TypeError|x")}
    assert signals.known_keys(conn, dash, kinds=(SignalKind.WCAG, SignalKind.BAD_TEXT), statuses=["PROMOTED"]) == {
        (SignalKind.BAD_TEXT, "NaN|badge")
    }
    assert signals.known_keys(conn, dash, kinds=(SignalKind.WCAG,), statuses=["IGNORED"]) == set()
    assert all(type(k) is SignalKind for k, _ in signals.known_keys(conn, dash))
    assert signals.known_keys(conn, 999) == set()


@pytest.mark.parametrize(
    ("status", "bug_id"), [("PROMOTED", None), ("IGNORED", "bug_x"), ("ACTIVE", "bug_x"), ("DELETED", None)]
)
def test_set_status_rejects_a_bad_combination(conn: sqlite3.Connection, status: str, bug_id: str | None) -> None:
    sid = signals.record_signal(conn, ensure_page(conn, "/dashboard"), SignalKind.BAD_TEXT, "k", ts_ms=1)
    with pytest.raises(ValueError):
        signals.set_status(conn, sid, status, bug_id=bug_id)  # type: ignore[arg-type]
