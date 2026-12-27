"""`cairn mcp --http --oauth`: the single-user OAuth server, its login page and its rejections."""

import base64
import hashlib
import os
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cairn import mcp_oauth, mcp_server
from cairn.store import CairnError

PUBLIC = "https://cairn.example.com"
RESOURCE = f"{PUBLIC}/mcp"
CALLBACK = mcp_oauth.CLAUDE_CALLBACK
PASSPHRASE = "correct horse battery staple"
TOKEN = "t" * 40
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "0"}}}


class Clock:
    """The provider's clock: real time plus `offset` seconds."""

    def __init__(self):
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


@pytest.fixture
def secret(env):
    s = mcp_oauth.new_totp_secret()
    mcp_oauth.save_login(PASSPHRASE, s)
    return s


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def options(cfg, secret, clock):
    return mcp_oauth.OAuthOptions(public_url=PUBLIC, store_path=mcp_oauth.db_path(cfg),
                                  login_file=mcp_oauth.login_path(), fail_delay=0, clock=clock)


@pytest.fixture
def client(options):
    app = mcp_server.http_app(TOKEN, allowed_hosts=["cairn.example.com"], oauth=options)
    with TestClient(app, base_url=PUBLIC, follow_redirects=False) as c:
        yield c


# ──────────────────────────────────────────────────────────────── helpers

def bearer(token: str) -> dict:
    return {**HEADERS, "authorization": f"Bearer {token}"}


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def register(c, uris=(CALLBACK,)):
    return c.post("/register", json={
        "redirect_uris": list(uris), "client_name": "Claude", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})


def client_id(c) -> str:
    r = register(c)
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def authorize(c, cid: str, challenge: str, **extra):
    params = {"response_type": "code", "client_id": cid, "redirect_uri": CALLBACK, "state": "st",
              "code_challenge": challenge, "code_challenge_method": "S256", "resource": RESOURCE,
              "scope": "cairn", **extra}
    return c.get("/authorize", params={k: v for k, v in params.items() if v is not None})


def request_id(r) -> str:
    assert r.status_code == 302, r.text
    location = r.headers["location"]
    assert location.startswith(f"{PUBLIC}/login?request="), location
    return parse_qs(urlsplit(location).query)["request"][0]


def code_at(secret: str, now: float) -> str:
    return mcp_oauth.totp_at(secret, mcp_oauth.totp_step(now))


def login(c, rid: str, passphrase: str = PASSPHRASE, code: str = "", **headers):
    return c.post("/login", data={"request": rid, "passphrase": passphrase, "code": code}, headers=headers)


def auth_code(r) -> str:
    assert r.status_code == 302, r.text
    location = r.headers["location"]
    assert location.startswith(CALLBACK + "?"), location
    query = parse_qs(urlsplit(location).query)
    assert query["state"] == ["st"]
    return query["code"][0]


def sign_in(c, secret: str, clock: Clock) -> tuple[str, str, str]:
    """Registers a client and goes through the login: (client_id, code_verifier, code)."""
    cid = client_id(c)
    verifier, challenge = pkce()
    rid = request_id(authorize(c, cid, challenge))
    code = auth_code(login(c, rid, code=code_at(secret, clock())))
    return cid, verifier, code


def exchange(c, cid: str, verifier: str, code: str, **extra):
    return c.post("/token", data={"grant_type": "authorization_code", "client_id": cid, "code": code,
                                  "code_verifier": verifier, "redirect_uri": CALLBACK, **extra})


def refresh(c, cid: str, token: str):
    return c.post("/token", data={"grant_type": "refresh_token", "client_id": cid, "refresh_token": token})


def tokens(c, secret, clock) -> tuple[str, dict]:
    cid, verifier, code = sign_in(c, secret, clock)
    r = exchange(c, cid, verifier, code)
    assert r.status_code == 200, r.text
    return cid, r.json()


# ──────────────────────────────────────────────────────────────── TOTP and the passphrase

def test_totp_rfc6238_vector():
    # RFC 6238, appendix B: SHA-1, T = 59 s, 8 digits 94287082 -> the last 6 are 287082
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert mcp_oauth.totp_at(secret, 59 // 30) == "287082"


def test_totp_window_and_format():
    secret = mcp_oauth.new_totp_secret()
    now = 1_000_000.0
    step = mcp_oauth.totp_step(now)
    assert mcp_oauth.totp_match(secret, mcp_oauth.totp_at(secret, step), now) == step
    assert mcp_oauth.totp_match(secret, mcp_oauth.totp_at(secret, step - 1), now) == step - 1
    assert mcp_oauth.totp_match(secret, mcp_oauth.totp_at(secret, step + 1), now) == step + 1
    assert mcp_oauth.totp_match(secret, mcp_oauth.totp_at(secret, step - 2), now) is None
    for bad in ("", "12345", "1234567", "abcdef", "12 34 5x"):
        assert mcp_oauth.totp_match(secret, bad, now) is None


def test_passphrase_hash():
    stored = mcp_oauth.hash_passphrase(PASSPHRASE)
    assert PASSPHRASE not in str(stored)
    assert mcp_oauth.check_passphrase(stored, PASSPHRASE)
    assert not mcp_oauth.check_passphrase(stored, PASSPHRASE + " ")
    assert not mcp_oauth.check_passphrase({"salt": "x"}, PASSPHRASE)


def test_short_passphrase_refused(env):
    with pytest.raises(CairnError, match="too short"):
        mcp_oauth.save_login("short", mcp_oauth.new_totp_secret())


@pytest.mark.parametrize("url", ["http://cairn.example.com", "https://cairn.example.com/x",
                                 "https://cairn.example.com?a=1", "https://u:p@cairn.example.com", "cairn"])
def test_public_url_checked(url):
    with pytest.raises(CairnError):
        mcp_oauth.check_public_url(url)


# ──────────────────────────────────────────────────────────────── discovery and the 401

def test_metadata(client):
    prm = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == RESOURCE
    assert prm["authorization_servers"][0].rstrip("/") == PUBLIC
    assert prm["scopes_supported"] == ["cairn"]
    asm = client.get("/.well-known/oauth-authorization-server").json()
    assert asm["issuer"].rstrip("/") == PUBLIC
    assert asm["authorization_endpoint"] == f"{PUBLIC}/authorize"
    assert asm["token_endpoint"] == f"{PUBLIC}/token"
    assert asm["registration_endpoint"] == f"{PUBLIC}/register"
    assert asm["code_challenge_methods_supported"] == ["S256"]


@pytest.mark.parametrize("value", [None, "Bearer " + "x" * 40, f"Basic {TOKEN}", TOKEN, "Bearer "])
def test_without_a_valid_token_401_with_metadata(client, value):
    headers = HEADERS if value is None else {**HEADERS, "authorization": value}
    r = client.post("/mcp", json=INIT, headers=headers)
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert challenge.startswith("Bearer")
    assert f'resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/mcp"' in challenge


def test_token_file_token_still_works(client):
    r = client.post("/mcp", json=INIT, headers=bearer(TOKEN))
    assert r.status_code == 200, r.text
    assert r.json()["result"]["serverInfo"]["name"] == "cairn"


def test_token_file_token_is_optional(options):
    app = mcp_server.http_app(None, allowed_hosts=["cairn.example.com"], oauth=options)
    with TestClient(app, base_url=PUBLIC) as c:
        assert c.post("/mcp", json=INIT, headers=bearer(TOKEN)).status_code == 401


# ──────────────────────────────────────────────────────────────── the whole flow

def test_sign_in_call_and_refresh(client, secret, clock, env):
    cid, issued = tokens(client, secret, clock)
    assert issued["token_type"].lower() == "bearer" and issued["expires_in"] == mcp_oauth.ACCESS_TTL
    assert issued["scope"] == "cairn"

    r = client.post("/mcp", json=INIT, headers=bearer(issued["access_token"]))
    assert r.status_code == 200, r.text
    r = client.post("/mcp", headers=bearer(issued["access_token"]), json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "cairn_new", "arguments": {"area": "demo", "topic": "oauth", "type": "plan",
                                                      "repo": "demo"}}})
    assert r.status_code == 200, r.text
    assert "Created: 2026-03-10_demo_oauth" in r.json()["result"]["content"][0]["text"]

    r = refresh(client, cid, issued["refresh_token"])
    assert r.status_code == 200, r.text
    renewed = r.json()
    assert renewed["refresh_token"] != issued["refresh_token"]
    assert client.post("/mcp", json=INIT, headers=bearer(renewed["access_token"])).status_code == 200


def test_replayed_refresh_token_ends_the_session(client, secret, clock):
    cid, issued = tokens(client, secret, clock)
    renewed = refresh(client, cid, issued["refresh_token"]).json()
    r = refresh(client, cid, issued["refresh_token"])            # the rotated one, again
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    r = refresh(client, cid, renewed["refresh_token"])           # the whole family is gone
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert client.post("/mcp", json=INIT, headers=bearer(renewed["access_token"])).status_code == 401


def test_refresh_rejections(client, secret, clock):
    cid, issued = tokens(client, secret, clock)
    other = client_id(client)
    assert refresh(client, other, issued["refresh_token"]).json()["error"] == "invalid_grant"
    assert refresh(client, cid, "made-up").json()["error"] == "invalid_grant"
    assert refresh(client, cid, issued["access_token"]).json()["error"] == "invalid_grant"
    clock.offset = mcp_oauth.REFRESH_TTL + 60
    assert refresh(client, cid, issued["refresh_token"]).json()["error"] == "invalid_grant"


def test_access_token_expires(client, secret, clock):
    _, issued = tokens(client, secret, clock)
    clock.offset = mcp_oauth.ACCESS_TTL + 60
    assert client.post("/mcp", json=INIT, headers=bearer(issued["access_token"])).status_code == 401


def test_revocation(client, secret, clock, cfg):
    cid, issued = tokens(client, secret, clock)
    # the SDK wants client_secret present, empty for a public client
    r = client.post("/revoke", data={"client_id": cid, "client_secret": "",
                                     "token": issued["access_token"]})
    assert r.status_code == 200, r.text
    assert client.post("/mcp", json=INIT, headers=bearer(issued["access_token"])).status_code == 401
    assert refresh(client, cid, issued["refresh_token"]).json()["error"] == "invalid_grant"

    clock.offset = 2 * mcp_oauth.TOTP_PERIOD      # a new sign-in needs a code of a later period
    _, issued = tokens(client, secret, clock)
    store = mcp_oauth.OAuthStore(mcp_oauth.db_path(cfg))
    assert store.revoke_all() == (1, 2)
    assert client.post("/mcp", json=INIT, headers=bearer(issued["access_token"])).status_code == 401
    assert client.post("/mcp", json=INIT, headers=bearer(TOKEN)).status_code == 200


def test_token_for_another_resource_refused(client, cfg):
    store = mcp_oauth.OAuthStore(mcp_oauth.db_path(cfg))
    access, _ = store.add_tokens("someone", "f", ["cairn"], "https://other.example.com/mcp", time.time())
    assert client.post("/mcp", json=INIT, headers=bearer(access)).status_code == 401


# ──────────────────────────────────────────────────────────────── registration

@pytest.mark.parametrize("uris", [["https://evil.example.com/callback"], ["http://claude.ai/api/mcp/auth_callback"],
                                  [CALLBACK, "https://evil.example.com/callback"], [f"{CALLBACK}/x"],
                                  ["http://127.0.0.1:3118/callback"]])
def test_register_refuses_other_callbacks(client, uris):
    r = register(client, uris)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"


def test_register_caps_clients(client):
    for _ in range(mcp_oauth.MAX_CLIENTS):
        assert register(client).status_code == 201
    r = register(client)
    assert r.status_code == 400 and "too many" in r.json()["error_description"]


# ──────────────────────────────────────────────────────────────── authorization

def test_authorize_unknown_client_or_callback(client):
    _, challenge = pkce()
    r = authorize(client, "nobody", challenge)
    assert r.status_code == 400 and "location" not in r.headers
    cid = client_id(client)
    r = authorize(client, cid, challenge, redirect_uri="https://evil.example.com/callback")
    assert r.status_code == 400 and "location" not in r.headers


@pytest.mark.parametrize("extra", [{"code_challenge": None}, {"code_challenge_method": "plain"},
                                   {"response_type": "token"}, {"scope": "admin"},
                                   {"resource": "https://other.example.com/mcp"}])
def test_authorize_bad_requests_never_reach_the_login(client, extra):
    _, challenge = pkce()
    r = authorize(client, client_id(client), challenge, **extra)
    location = r.headers.get("location", "")
    assert "/login" not in location
    if location:
        assert location.startswith(CALLBACK) and "error=" in location


def test_authorize_without_resource_binds_to_this_one(client, secret, clock):
    cid = client_id(client)
    verifier, challenge = pkce()
    rid = request_id(authorize(client, cid, challenge, resource=None))
    code = auth_code(login(client, rid, code=code_at(secret, clock())))
    issued = exchange(client, cid, verifier, code).json()
    assert client.post("/mcp", json=INIT, headers=bearer(issued["access_token"])).status_code == 200


def test_authorize_before_setup(cfg, clock):
    options = mcp_oauth.OAuthOptions(public_url=PUBLIC, store_path=mcp_oauth.db_path(cfg),
                                     login_file=mcp_oauth.login_path(), fail_delay=0, clock=clock)
    app = mcp_server.http_app(TOKEN, allowed_hosts=["cairn.example.com"], oauth=options)
    with TestClient(app, base_url=PUBLIC, follow_redirects=False) as c:
        _, challenge = pkce()
        r = authorize(c, client_id(c), challenge)
        assert r.headers["location"].startswith(CALLBACK)
        assert "error=temporarily_unavailable" in r.headers["location"]


# ──────────────────────────────────────────────────────────────── the login page

def test_login_page(client):
    _, challenge = pkce()
    rid = request_id(authorize(client, client_id(client), challenge))
    r = client.get("/login", params={"request": rid})
    assert r.status_code == 200
    assert "claude.ai" in r.text and 'name="passphrase"' in r.text and 'name="code"' in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    # a browser would send `Origin: null`, or not follow the redirect to the callback
    assert r.headers["referrer-policy"] == "same-origin"
    assert "form-action" not in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"
    assert client.get("/login", params={"request": "made-up"}).status_code == 400


def test_login_rejections(client, secret, clock):
    _, challenge = pkce()
    rid = request_id(authorize(client, client_id(client), challenge))
    now = clock()
    good = code_at(secret, now)
    wrong = "000000" if good != "000000" else "111111"
    old = mcp_oauth.totp_at(secret, mcp_oauth.totp_step(now) - 3)
    for passphrase, code in [("wrong passphrase, long", good), (PASSPHRASE, wrong), (PASSPHRASE, old),
                             ("", ""), (PASSPHRASE, "")]:
        r = login(client, rid, passphrase, code)
        assert r.status_code == 401 and "location" not in r.headers
        assert "Wrong passphrase or code." in r.text
    assert login(client, "made-up", code=good).status_code == 400
    r = login(client, rid, code=good, origin="https://evil.example.com")
    assert r.status_code == 403 and "location" not in r.headers
    r = client.post("/login", content=b"request=" + b"x" * 5000,
                    headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413
    # after all that, the right passphrase and code still work, once
    assert auth_code(login(client, rid, code=good, origin=PUBLIC))
    assert login(client, rid, code=good).status_code == 400


def test_login_code_is_accepted_once(client, secret, clock):
    sign_in(client, secret, clock)
    _, challenge = pkce()
    rid = request_id(authorize(client, client_id(client), challenge))
    r = login(client, rid, code=code_at(secret, clock()))    # the same period's code, again
    assert r.status_code == 401 and "location" not in r.headers


def test_login_request_expires(client, secret, clock):
    _, challenge = pkce()
    rid = request_id(authorize(client, client_id(client), challenge))
    clock.offset = mcp_oauth.REQUEST_TTL + 60
    assert login(client, rid, code=code_at(secret, clock())).status_code == 400


def test_login_locks_after_repeated_failures(client, secret, clock):
    _, challenge = pkce()
    rid = request_id(authorize(client, client_id(client), challenge))
    for _ in range(mcp_oauth.LOCK_AFTER):
        assert login(client, rid, "wrong passphrase, long", "000000").status_code == 401
    r = login(client, rid, code=code_at(secret, clock()))     # right, but locked
    assert r.status_code == 429 and "location" not in r.headers
    clock.offset = mcp_oauth.LOCK_SECONDS + 60
    # the pending request expired meanwhile: start again
    _, challenge = pkce()
    rid = request_id(authorize(client, client_id(client), challenge))
    assert auth_code(login(client, rid, code=code_at(secret, clock())))


def test_success_resets_the_failure_count(client, secret, clock, cfg):
    _, challenge = pkce()
    rid = request_id(authorize(client, client_id(client), challenge))
    for _ in range(mcp_oauth.LOCK_AFTER - 1):
        login(client, rid, "wrong passphrase, long", "000000")
    assert auth_code(login(client, rid, code=code_at(secret, clock())))
    assert mcp_oauth.OAuthStore(mcp_oauth.db_path(cfg)).get("failures") == "0"


# ──────────────────────────────────────────────────────────────── the token endpoint

def test_code_rejections(client, secret, clock):
    cid, verifier, code = sign_in(client, secret, clock)
    other = client_id(client)
    assert exchange(client, cid, "x" * 50, code).json()["error"] == "invalid_grant"
    assert exchange(client, other, verifier, code).json()["error"] == "invalid_grant"
    assert exchange(client, cid, verifier, code,
                    redirect_uri="https://evil.example.com/callback").status_code == 400
    assert exchange(client, cid, verifier, code).status_code == 200
    assert exchange(client, cid, verifier, code).json()["error"] == "invalid_grant"   # used


def test_code_expires(client, secret, clock):
    cid, verifier, code = sign_in(client, secret, clock)
    clock.offset = mcp_oauth.CODE_TTL + 60
    assert exchange(client, cid, verifier, code).json()["error"] == "invalid_grant"


# ──────────────────────────────────────────────────────────────── Host, WebSockets and files

def test_other_host_refused_everywhere(client):
    for path in ("/.well-known/oauth-authorization-server", "/authorize", "/login", "/token", "/mcp"):
        r = client.get(path, headers={"host": "evil.example.com"})
        assert r.status_code == 421, path


def test_websocket_refused(client):
    with pytest.raises(WebSocketDisconnect) as e, client.websocket_connect("/mcp"):
        pass
    assert e.value.code == 1008


def test_secrets_on_disk(client, secret, clock, cfg):
    _, issued = tokens(client, secret, clock)
    login_file = mcp_oauth.login_path()
    db = mcp_oauth.db_path(cfg)
    assert os.stat(login_file).st_mode & 0o777 == 0o600
    assert os.stat(db).st_mode & 0o777 == 0o600
    assert PASSPHRASE.encode() not in login_file.read_bytes()
    stored = db.read_bytes()
    assert issued["access_token"].encode() not in stored
    assert issued["refresh_token"].encode() not in stored


# ──────────────────────────────────────────────────────────────── the CLI

def test_cli_setup(cfg, monkeypatch, capsys):
    from cairn import cli
    known = mcp_oauth.new_totp_secret()
    monkeypatch.setattr(mcp_oauth, "new_totp_secret", lambda: known)
    answers = iter([PASSPHRASE, PASSPHRASE])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    codes = iter(["000000" if code_at(known, time.time()) != "000000" else "111111",
                  code_at(known, time.time())])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(codes))
    assert cli.main(["mcp", "oauth", "setup"]) == 0
    out = capsys.readouterr().out
    assert f"secret={known}" in out
    login = mcp_oauth.load_login()
    assert login["totp"] == known and mcp_oauth.check_passphrase(login["passphrase"], PASSPHRASE)
    assert os.stat(mcp_oauth.login_path()).st_mode & 0o777 == 0o600


def test_cli_setup_needs_a_matching_code(cfg, monkeypatch):
    from cairn import cli
    monkeypatch.setattr("getpass.getpass", lambda prompt="": PASSPHRASE)
    monkeypatch.setattr("builtins.input", lambda prompt="": "abcdef")
    assert cli.main(["mcp", "oauth", "setup"]) != 0
    assert mcp_oauth.load_login() is None


def test_cli_setup_passphrases_must_match(cfg, monkeypatch):
    from cairn import cli
    answers = iter([PASSPHRASE, PASSPHRASE + "!"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert cli.main(["mcp", "oauth", "setup"]) != 0
    assert mcp_oauth.load_login() is None


def test_cli_sessions_and_revoke(cfg, capsys):
    from cairn import cli
    assert cli.main(["mcp", "oauth", "sessions"]) == 0
    assert "No registered OAuth clients" in capsys.readouterr().out
    assert cli.main(["mcp", "oauth", "revoke"]) == 0
    assert "Revoked 0 session(s)" in capsys.readouterr().out


@pytest.mark.parametrize("argv, message", [
    (["mcp", "--oauth"], "--http"),
    (["mcp", "--http", "--oauth"], "--public-url"),
    (["mcp", "--http", "--oauth", "--public-url", PUBLIC], "--allowed-host cairn.example.com"),
    (["mcp", "--http", "--public-url", PUBLIC], "only go with --oauth"),
    (["mcp", "--http", "--oauth", "--public-url", PUBLIC, "--allowed-host", "cairn.example.com",
      "--redirect-uri", "http://x.example.com/cb"], "https"),
])
def test_cli_oauth_options(cfg, capsys, monkeypatch, argv, message):
    from cairn import cli
    monkeypatch.setattr(mcp_server, "run_http", lambda *a, **k: pytest.fail("should not serve"))
    assert cli.main(argv) != 0
    assert message in capsys.readouterr().err
