"""surface/context.py: the workspace a command runs in, its arguments, and how a handler's result or failure becomes
a Reply with an exit code."""

import asyncio
import contextlib
import json
import os
import threading
from pathlib import Path

import pytest

from argus.core import sanitize
from argus.core.config import parse_config
from argus.surface import context
from argus.surface.context import Args, Ctx, Refused, Reply, Unavailable, Usage

CONFIG = '[app]\nstaging_hosts = ["127.0.0.1:8123"]\n'
POLICY = '{"version": 1, "staging_hosts": ["127.0.0.1:8123"]}'


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    (tmp_path / "app" / ".argus").mkdir(parents=True)
    (tmp_path / "app" / ".argus" / "config.toml").write_text(CONFIG)
    return tmp_path / "app"


# ---------------------------------------------------------------- Args


def test_options_and_flags_anywhere() -> None:
    args = Args(["L1", "--done", "--verified", "c1,c2", "--lease=L9", "--verified", "c3", "--max-s", "40"])
    assert args.flag("--done") is True and args.flag("--blocked") is False
    assert args.many("--verified") == ["c1", "c2", "c3"]
    assert args.opt("--lease") == "L9" and args.opt("--bug") is None and args.opt("--bug", "x") == "x"
    assert args.int_opt("--max-s", 100) == 40 and args.int_opt("--top", 10) == 10
    assert args.finish() == ["L1"]


def test_a_single_value_keeps_its_commas() -> None:
    assert Args(["--expect-text", "1,234", "--symptom", ","]).opt("--expect-text") == "1,234"
    assert Args(["--symptom", ","]).opt("--symptom") == ","


def test_a_dash_is_a_value_and_double_dash_ends_options() -> None:
    args = Args(["--results", "-", "--", "--not-an-option", "x"])
    assert args.opt("--results") == "-"
    assert args.finish() == ["--not-an-option", "x"]


@pytest.mark.parametrize(
    ("argv", "use"),
    [
        (["--lease"], lambda a: a.opt("--lease")),  # no value
        (["--lease", "--done"], lambda a: a.opt("--lease")),  # an option is not a value
        (["--lease", "a", "--lease", "b"], lambda a: a.opt("--lease")),  # given twice
        (["--top", "ten"], lambda a: a.int_opt("--top", 1)),
        (["--done=yes"], lambda a: a.flag("--done")),
        (["--bogus"], lambda a: a.finish()),  # an option no handler asked for
        (["a", "b"], lambda a: a.finish(0, 1)),
        (["a"], lambda a: a.finish(0, 0)),
        ([], lambda a: a.finish(1)),
    ],
)
def test_bad_arguments_are_usage_errors(argv: list[str], use: object) -> None:
    assert callable(use)
    with pytest.raises(Usage):
        use(Args(argv))


def test_stdin_is_read_only_when_sent() -> None:
    assert Args([], stdin=b"lines").stdin() == b"lines"
    with pytest.raises(Usage, match="takes a body"):
        Args([]).stdin()


# ---------------------------------------------------------------- Ctx


def test_the_workspace_is_found_by_walking_up(ws: Path, tmp_path: Path) -> None:
    (ws / "src" / "deep").mkdir(parents=True)
    assert Ctx.find(ws / "src" / "deep").workspace == ws
    assert Ctx.find(ws).workspace == ws
    with pytest.raises(Unavailable, match=r"\.argus"):
        Ctx.find(tmp_path)


def test_config_and_policy_are_read_and_reread_when_changed(ws: Path) -> None:
    ctx = Ctx(ws)
    assert ctx.config == parse_config(CONFIG)
    with pytest.raises(Unavailable, match=r"guard_policy\.json is missing") as missing:
        _ = ctx.policy
    assert missing.value.next_step == "argus admin setup"
    (ws / ".argus" / "guard_policy.json").write_text(POLICY)
    assert ctx.policy.staging_hosts == ("127.0.0.1:8123",)
    (ws / ".argus" / "config.toml").write_text("retention_days = 3\n" + CONFIG)
    os.utime(ws / ".argus" / "config.toml", ns=(1, 1))  # a new mtime, whatever the clock's resolution
    assert ctx.config.retention_days == 3


@pytest.mark.parametrize(("name", "text"), [("config.toml", "not toml ["), ("guard_policy.json", "[]")])
def test_a_bad_or_missing_file_is_unavailable(ws: Path, name: str, text: str) -> None:
    ctx = Ctx(ws)
    (ws / ".argus" / name).write_text(text)
    with pytest.raises(Unavailable, match=name):
        _ = ctx.config if name == "config.toml" else ctx.policy
    (ws / ".argus" / "config.toml").unlink()
    with pytest.raises(Unavailable, match=r"config\.toml"):
        _ = Ctx(ws).config


def test_one_store_connection_per_thread(ws: Path) -> None:
    ctx = Ctx(ws)
    assert ctx.db() is ctx.db()
    other: list[object] = []
    t = threading.Thread(target=lambda: other.append(ctx.db()))
    t.start()
    t.join()
    assert other[0] is not ctx.db()
    assert (ws / ".argus" / "argus.db").exists()
    ctx.close()


def test_paths_under_the_workspace_and_the_data_dir(ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    ctx = Ctx(ws)
    assert ctx.argus_dir == ws / ".argus" and ctx.data_dir == tmp_path / "data" / "argus"
    assert ctx.approvals_dir == ws / ".argus" / "approvals" and ctx.views_dir == ws / ".argus" / "views"
    assert ctx.cas.root == ws / ".argus" / "cas"
    ctx.vault.put("persona-admin", b"state")
    assert (ws / ".argus" / "vault" / "persona-admin.bin").exists()
    assert (tmp_path / "data" / "argus" / "vault.key").exists()
    monkeypatch.delenv("XDG_DATA_HOME")
    assert Ctx(ws).data_dir == Path.home() / ".local" / "share" / "argus"
    assert Ctx(ws, data_dir=tmp_path / "d").data_dir == tmp_path / "d"


# ---------------------------------------------------------------- invoke


def test_a_handler_result_becomes_a_reply(ws: Path) -> None:
    ctx = Ctx(ws)

    def text(c: Ctx, a: Args) -> str:
        return f"ok {a.finish()[0]}\n"

    def full(c: Ctx, a: Args) -> Reply:
        return Reply(out="done\n", meta={"lease": "L1"})

    assert context.invoke(text, ctx, ["x"]) == Reply(out="ok x\n")
    assert context.invoke(lambda c, a: "no newline", ctx, []) == Reply(out="no newline\n")  # the shell prompt
    assert context.invoke(lambda c, a: "", ctx, []) == Reply()
    assert context.invoke(full, ctx, []) == Reply(out="done\n", meta={"lease": "L1"})


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (Refused("no live lease", next_step="argus run claim-page"), 1),
        (Usage("--lease needs a value"), 2),
        (Unavailable("the daemon is not running"), 3),
    ],
)
def test_failures_map_to_exit_codes(ws: Path, exc: context.Failure, code: int) -> None:
    def fail(c: Ctx, a: Args) -> str:
        raise exc

    reply = context.invoke(fail, Ctx(ws), [])
    assert (reply.out, reply.exit) == ("", code)
    assert reply.err.startswith(f"argus: {exc.reason}\n")
    assert reply.err.endswith("next: argus run claim-page\n") == bool(exc.next_step)


def test_an_unexpected_error_fails_with_its_message_masked(ws: Path) -> None:
    def boom(c: Ctx, a: Args) -> str:
        raise RuntimeError("Authorization: Bearer abcdefgh12345678 rejected")

    reply = context.invoke(boom, Ctx(ws), [])
    assert reply.exit == 1 and "RuntimeError" in reply.err and "abcdefgh12345678" not in reply.err


def test_output_is_masked(ws: Path) -> None:
    def leak(c: Ctx, a: Args) -> Reply:
        return Reply(out="cookie: sid=abc123\n", err="token=s3cr3t\n")

    reply = context.invoke(leak, Ctx(ws), [])
    assert "abc123" not in reply.out and "s3cr3t" not in reply.err


def test_output_masking_keeps_fenced_evidence_whole(ws: Path) -> None:
    fenced = sanitize.for_model("Sign in\nEmail:\nPassword:", 100)  # a page whose last text is a bare label

    def evidence(c: Ctx, a: Args) -> str:
        return fenced

    reply = context.invoke(evidence, Ctx(ws), [])
    assert reply.out == fenced + "\n" and reply.out.rstrip("\n").endswith(">")


def test_ainvoke_awaits_a_coroutine_handler(ws: Path) -> None:
    async def handler(c: Ctx, a: Args) -> str:
        await asyncio.sleep(0)
        return a.opt("--lease") or ""

    async def bad(c: Ctx, a: Args) -> str:
        raise Usage("no")

    assert asyncio.run(context.ainvoke(handler, Ctx(ws), ["--lease", "L1"])) == Reply(out="L1\n")
    assert asyncio.run(context.ainvoke(bad, Ctx(ws), [])).exit == 2


def test_write_file_replaces_a_file_whole_and_keeps_it_private(tmp_path: Path) -> None:
    path = context.write_file(tmp_path / "views" / "INBOX.md", "one")
    assert path.read_text() == "one" and path.stat().st_mode & 0o777 == 0o600
    context.write_file(path, "two")
    assert path.read_text() == "two" and [p.name for p in path.parent.iterdir()] == ["INBOX.md"]  # no temp left


def test_two_threads_draining_the_same_notice_both_reply(ws: Path) -> None:
    both = threading.Barrier(2, timeout=0.5)

    class Notices(list[str]):
        def __len__(self) -> int:  # a check-then-pop drain reads the length in both threads before either pops
            n = super().__len__()
            with contextlib.suppress(threading.BrokenBarrierError):
                both.wait()
            return n

    ctx = Ctx(ws)
    ctx.upgrades = Notices(["upgraded the store"])
    replies: list[Reply] = []
    threads = [
        threading.Thread(target=lambda: replies.append(context.invoke(lambda c, a: "ok", ctx, []))) for _ in "ab"
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert [r.exit for r in replies] == [0, 0]
    assert sum(r.err.count("upgraded the store") for r in replies) == 1


# ---------------------------------------------------------------- discovered.json under config.toml

RECIPE = {
    "kind": "unit",
    "create": {"method": "POST", "url": "/api/units"},
    "id_path": "id",
    "teardown": {"method": "DELETE", "url": "/api/units/{id}"},
}


def _found(ws: Path, doc: object) -> None:
    (ws / ".argus" / context.DISCOVERED).write_text(doc if isinstance(doc, str) else json.dumps(doc))


def test_config_toml_wins_leaf_key_by_leaf_key_and_a_changed_discovery_is_seen(ws: Path) -> None:
    (ws / ".argus" / "config.toml").write_text(CONFIG + '[deny]\nroutes = ["/mine/*"]\n')
    ctx = Ctx(ws)
    assert ctx.config.deny.routes == ("/mine/*",) and not ctx.config.deny.graphql_operations
    _found(ws, {"deny": {"routes": ["/found/*"], "graphql_operations": ["PurgeAll"]}, "codemap": {"names": {}}})
    assert ctx.config.deny.routes == ("/mine/*",) and ctx.config.deny.graphql_operations == ("PurgeAll",)
    _found(ws, {"deny": {"graphql_operations": ["PurgeAll", "DropTenant"]}})
    assert list(ctx.config.deny.graphql_operations) == ["PurgeAll", "DropTenant"] and not ctx.discovered_error


def test_a_discovered_recipe_takes_the_first_persona_or_is_left_out_alone(ws: Path) -> None:
    _found(ws, {"seed": {"found": [RECIPE]}, "deny": {"routes": ["/found/*"]}})
    ctx = Ctx(ws)
    assert not ctx.config.seed.found and ctx.config.deny.routes == ("/found/*",)  # no persona: only it is dropped
    (ws / ".argus" / "config.toml").write_text(CONFIG + '[auth]\npersonas = [{name = "qa"}, {name = "admin"}]\n')
    assert [(r.kind, r.persona) for r in ctx.config.seed.found] == [("unit", "qa")]
    mine = (
        '[[seed.recipes]]\nkind = "unit"\nid_path = "id"\npersona = "admin"\ncreate = {method = "POST", url = "/a"}\n'
    )
    (ws / ".argus" / "config.toml").write_text(
        CONFIG + '[auth]\npersonas = [{name = "admin"}]\n' + mine + 'teardown = {method = "DELETE", url = "/a/{id}"}\n'
    )
    assert not ctx.config.seed.found and ctx.config.seed.recipes[0].create.url == "/a"  # the human's kind wins


@pytest.mark.parametrize("doc", ["{not json", "[1]", {"deny": {"routes": ["no-slash"]}}, {"seed": 3}])
def test_a_broken_discovery_never_blocks_a_command(ws: Path, doc: object) -> None:
    _found(ws, doc)
    ctx = Ctx(ws)
    assert ctx.config == parse_config(CONFIG) and ctx.discovered_error.startswith("discovered.json ignored")
    (ws / ".argus" / "config.toml").write_text("[app")
    with pytest.raises(Unavailable):
        _ = ctx.config


def test_request_notices_are_isolated(ws: Path) -> None:
    ctx = Ctx(ws)
    both = threading.Barrier(2, timeout=4)

    def note(c: Ctx, a: context.Args) -> str:
        c.notices.append(a.finish()[0])
        both.wait()
        return "done"

    replies: list[Reply] = []
    threads = [
        threading.Thread(target=lambda name=name: replies.append(context.invoke(note, ctx, [name]))) for name in "ab"
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.err for r in replies) == ["a\n", "b\n"]
