"""The MCP server over Streamable HTTP: the token gate, the Host check and a tool call."""

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cairn import mcp_server
from cairn.store import CairnError

TOKEN = "t" * 40
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def rpc(method: str, params: dict | None = None, id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}


INIT = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "test", "version": "0"}})


@pytest.fixture
def client(cfg):
    with TestClient(mcp_server.http_app(TOKEN), base_url="http://127.0.0.1:8738") as c:
        yield c


def auth(token: str = TOKEN) -> dict:
    return {**HEADERS, "authorization": f"Bearer {token}"}


def test_without_token_401(client):
    r = client.post("/mcp", json=INIT, headers=HEADERS)
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


@pytest.mark.parametrize("value", [f"Bearer {'x' * 40}", f"Basic {TOKEN}", TOKEN, "Bearer "])
def test_wrong_credential_401(client, value):
    r = client.post("/mcp", json=INIT, headers={**HEADERS, "authorization": value})
    assert r.status_code == 401


def test_initialize_and_call(client, env):
    r = client.post("/mcp", json=INIT, headers=auth())
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["serverInfo"]["name"] == "cairn"
    assert "Remote server" in result["instructions"] and "repo=" in result["instructions"]

    r = client.post("/mcp", headers=auth(), json=rpc("tools/call", {
        "name": "cairn_new", "arguments": {"area": "demo", "topic": "remote", "type": "plan",
                                           "repo": "demo"}}, id=2))
    assert r.status_code == 200, r.text
    text = r.json()["result"]["content"][0]["text"]
    assert "Created: 2026-03-10_demo_remote" in text and "repo: demo" in text


def test_websocket_without_token_rejected(client):
    with pytest.raises(WebSocketDisconnect) as e, client.websocket_connect("/mcp"):
        pass
    assert e.value.code == 1008


def test_scheme_is_case_insensitive(client):
    r = client.post("/mcp", json=INIT, headers={**HEADERS, "authorization": f"bearer {TOKEN}"})
    assert r.status_code == 200


def test_allowed_host(cfg):
    app = mcp_server.http_app(TOKEN, allowed_hosts=["cairn.example.com"])
    with TestClient(app, base_url="https://cairn.example.com") as c:
        assert c.post("/mcp", json=INIT, headers=auth()).status_code == 200
        r = c.post("/mcp", json=INIT, headers={**auth(), "host": "evil.example.com"})
        assert r.status_code != 200


def test_load_token(env, monkeypatch, tmp_path):
    monkeypatch.delenv(mcp_server.TOKEN_ENV, raising=False)
    with pytest.raises(CairnError, match="needs a token"):
        mcp_server.load_token()
    monkeypatch.setenv(mcp_server.TOKEN_ENV, "short")
    with pytest.raises(CairnError, match="too short"):
        mcp_server.load_token()
    monkeypatch.setenv(mcp_server.TOKEN_ENV, TOKEN)
    assert mcp_server.load_token() == TOKEN

    f = tmp_path / "token"
    f.write_text(f"{'f' * 40}\n")
    assert mcp_server.load_token(f) == "f" * 40       # the file wins over the variable
    with pytest.raises(CairnError, match="could not read"):
        mcp_server.load_token(tmp_path / "missing")
    f.write_text(f"{'a' * 20} {'b' * 20}")
    with pytest.raises(CairnError, match="spaces"):
        mcp_server.load_token(f)


def test_cli_options_need_http(cfg, capsys):
    from cairn import cli
    assert cli.main(["mcp", "--allowed-host", "x"]) != 0
    assert "--http" in capsys.readouterr().err
