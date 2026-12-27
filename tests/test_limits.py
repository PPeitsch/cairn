"""The limits of `cairn mcp --http --limited`, the requests it leaves and `undo`."""

import pytest
from starlette.testclient import TestClient

from cairn import config, docs, edit, history, limits, mcp_server
from cairn.cli import main
from cairn.events import Event
from cairn.store import CairnError, Hidden, Store

TOKEN = "t" * 40
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json",
           "authorization": f"Bearer {TOKEN}"}
LONG = "# T\n\n## TL;DR\n\n" + "secretword and more text. " * 60
NOW = "2026-03-10T12:00:00.000000+00:00"


def receive(log, events):
    """Appends another node's events, as sync does."""
    raw = "".join(ev.to_json() + "\n" for ev in events).encode()
    log.append_raw(events[0].node, "000001", 0, raw)


@pytest.fixture
def data(cfg):
    with Store(cfg) as s:
        for repo in ("demo", "infra"):
            d = docs.new(s, repo, "doc", "plan", repo).doc
            edit.apply(s, d.id, body=LONG)
        d = docs.new(s, "server", "infra_logs", "infra", "").doc       # cross-repo, hidden by name
        edit.apply(s, d.id, body=LONG)
        docs.handoff_new(s, "demo", "for_infra", to=["infra"], repo="demo")
    return cfg


@pytest.fixture
def call(data):
    app = mcp_server.http_app(TOKEN, lim=limits.Limits(Hidden(frozenset({"infra"}), ("*server_*",))))
    with TestClient(app, base_url="http://127.0.0.1:8738") as c:
        def rpc(method, params):
            r = c.post("/mcp", headers=HEADERS,
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            return r.json()["result"]

        def call(name, **args):
            r = rpc("tools/call", {"name": name, "arguments": args})
            return bool(r.get("isError")), r["content"][0]["text"]
        call.rpc = rpc
        yield call


DEMO, INFRA = "2026-03-10_demo_doc", "2026-03-10_infra_doc"


def test_tools(call):
    names = {t["name"] for t in call.rpc("tools/list", {})["tools"]}
    assert "cairn_request" in names and "cairn_edit" in names
    assert not names & {"cairn_delete", "cairn_rename", "cairn_restore", "cairn_check"}
    assert "cairn_request" not in {fn.__name__ for fn, _ in mcp_server.TOOLS}


@pytest.mark.parametrize("name,args", [
    ("cairn_list", {"scope": "all"}), ("cairn_next", {"all_repos": True}), ("cairn_log", {}),
    ("cairn_search", {"pattern": "secretword"}), ("cairn_search", {"pattern": "secretword", "fts": True}),
    ("cairn_handoff_list", {"all_repos": True}),
])
def test_hidden_repo_is_not_listed(call, name, args):
    error, text = call(name, **args)
    assert not error and "infra" not in text, text


@pytest.mark.parametrize("name,args", [
    ("cairn_show", {"doc": INFRA}),
    ("cairn_show", {"doc": "2026-03-10_server_infra_logs"}),
    ("cairn_log", {"doc": INFRA}), ("cairn_diff", {"doc": INFRA}),
    ("cairn_edit", {"doc": INFRA, "set_fields": {"note": "x"}}), ("cairn_close", {"doc": INFRA}),
    ("cairn_request", {"doc": INFRA, "action": "delete", "detail": "x"}),
    ("cairn_promote", {"doc": INFRA, "area": "a", "topic": "b"}),
    ("cairn_link", {"doc": DEMO, "kind": "origin", "other": INFRA}),
    ("cairn_handoff_take", {"note": "2026-03-10_demo_HANDOFF_for_infra"}),
])
def test_hidden_repo_is_not_reachable(call, name, args):
    error, text = call(name, **args)
    assert error and "Not found" in text


@pytest.mark.parametrize("name,args", [
    ("cairn_new", {"area": "a", "topic": "b", "repo": "infra"}),
    ("cairn_new", {"area": "server", "topic": "b", "repo": "demo"}),
    ("cairn_handoff_new", {"area": "a", "topic": "b", "repo": "demo", "to": ["infra"]}),
    ("cairn_edit", {"doc": DEMO, "set_fields": {"repo": "infra"}}),
])
def test_nothing_goes_into_a_hidden_repo(call, name, args):
    error, text = call(name, **args)
    assert error and "no access" in text


def test_edit_cannot_wipe(call):
    for body in ("", "  \n", "# T\n"):
        assert call("cairn_edit", doc=DEMO, body=body)[0]
    assert call("cairn_edit", doc=DEMO, old_text=LONG[5:], new_text="")[0]
    assert not call("cairn_edit", doc=DEMO, body=LONG + "more\n")[0]


def test_small_cuts_add_up(data, peer):
    """What another node last wrote is the measure, not the previous small cut."""
    p = peer("desktop")
    with Store(config.load()) as s:
        d = docs.find(s, DEMO)
        ev = p.sign(Event.new(node="desktop", ts=NOW, op="edit", doc_id=d.id,
                              payload={"body": LONG + "x"}, prev=d.head))
        with s.receiving() as log:
            receive(log, [ev])
        edit.apply(s, d.id, body=LONG[:900])
        d = docs.find(s, DEMO)
        with pytest.raises(CairnError, match="less than half"):
            limits.check_body(s, d, LONG[:700])


def test_request_is_announced_and_settled(call, data, capsys):
    assert not call("cairn_request", doc=DEMO, action="rename", detail="2026-03-10_demo_new")[0]
    with Store(data) as s:
        assert "rename to 2026-03-10_demo_new" in docs.handoff_hook_context(s, "demo")
        assert "requests" not in (docs.handoff_hook_context(s, "other") or "")
        assert any("request waiting" in p for p in docs.check(s))
        assert any(DEMO in line for line in docs.next_up(s, "demo") if "rename to" in line)
        r = docs.rename(s, DEMO, "2026-03-10_demo_new")
        assert docs.REQUEST not in r.doc.meta and docs.requests(s) == []
        limits.request(s, r.doc.id, "delete", "duplicate")
        docs.delete(s, r.doc.id)
        assert docs.REQUEST not in docs.restore(s, "2026-03-10_demo_new").doc.meta


def test_undo(data, peer, capsys, monkeypatch):
    """`vps` wrote on three docs; one of them was changed here afterwards."""
    p = peer("vps")
    with Store(config.load()) as s:
        kept = docs.new(s, "demo", "kept", "plan", "demo").doc
        d = docs.find(s, DEMO)
        late = "2026-03-10T13:00:00.000000+00:00"
        evs = [p.sign(Event.new(node="vps", ts=late, op="edit", doc_id=x.id, prev=x.head,
                                payload={"body": "gone", "set": {"note": "n"}})) for x in (d, kept)]
        evs.append(p.sign(Event.new(node="vps", ts=late, op="create", doc_id="f" * 32, prev=None, payload={
            "name": "2026-03-10_demo_spam", "meta": {"type": "plan", "status": "in_progress"}, "body": "x"})))
        with s.receiving() as log:
            receive(log, evs)
        monkeypatch.setenv("CAIRN_NOW", "2026-03-10T14:00:00+00:00")
        edit.apply(s, kept.id, body="mine")
    args = ["undo", "--node", "vps", "--since", "2026-03-10T12:30:00+00:00"]
    assert main(args) == 0
    assert "Nothing was written" in capsys.readouterr().out
    with Store(config.load()) as s:
        assert docs.find(s, DEMO).body == "gone"
    assert main([*args, "--apply"]) == 0
    assert "left alone: 2026-03-10_demo_kept" in capsys.readouterr().out
    with Store(config.load()) as s:
        d = docs.find(s, DEMO)
        assert d.body == LONG and "note" not in d.meta
        assert docs.find(s, kept.id).body == "mine"
        assert [x.name for x in docs.deleted_docs(s)] == ["2026-03-10_demo_spam"]
        assert len(history.revisions(s, d)) == 4       # the wiped version stays in the history
    assert main(["undo", "--node", "nope", "--since", "2026-03-10"]) == 1
    assert main(["undo", "--node", "vps", "--since", "yesterday"]) == 1


def test_cli_flags(cfg, capsys):
    assert main(["mcp", "--limited"]) == 1
    assert main(["mcp", "--http", "--hide-repo", "x"]) == 1
    assert "--limited" in capsys.readouterr().err
