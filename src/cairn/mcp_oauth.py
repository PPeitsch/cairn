"""A single-user OAuth 2.1 authorization server for `cairn mcp --http --oauth`.

Clients that cannot send a fixed `Authorization` header (a custom connector in the Claude apps)
sign in through it: the client registers itself (RFC 7591), opens `/authorize` in the owner's
browser, the owner types the passphrase and a TOTP code on cairn's own login page, and the client
gets short-lived access tokens and refresh tokens that rotate on every use.

The MCP SDK provides the protocol: the metadata documents, `/authorize`, `/token`, `/register`,
`/revoke`, PKCE and the `401` that points clients to the metadata. This module provides what is
cairn's own:

- where clients, codes and tokens are kept (SQLite in the data folder, which is local to the
  node and never synced). Codes and tokens are random strings stored only as SHA-256 hashes;
- the login page and its checks: the passphrase (an scrypt hash), the TOTP code (RFC 6238, each
  code accepted once), the `Origin` of the form, and a lock after repeated failures;
- the fixed bearer token of `--token-file`, which keeps working next to OAuth.

The passphrase hash and the TOTP secret live in `mcp_oauth.json` in the config folder, written
with mode 0600 by `cairn mcp oauth setup`. Nothing here logs a secret.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import struct
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from cairn import config
from cairn.store import CairnError

SCOPE = "cairn"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
STATIC_CLIENT_ID = "cairn-token-file"

ACCESS_TTL = 60 * 60                 # an access token: one hour
REFRESH_TTL = 30 * 24 * 60 * 60      # a refresh token: 30 days from its last use (it rotates)
CODE_TTL = 5 * 60                    # an authorization code: five minutes, once
REQUEST_TTL = 10 * 60                # a pending sign-in (the login page): ten minutes
MAX_PENDING = 50
MAX_CLIENTS = 20
CLIENT_IDLE = 30 * 24 * 60 * 60      # a client with no live token, unused this long, is pruned

MIN_PASSPHRASE = 16
LOCK_AFTER = 10                      # consecutive failed sign-ins before the lock
LOCK_SECONDS = 15 * 60
MAX_FORM_BYTES = 4096

TOTP_PERIOD = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1                      # also accept the code of the previous and the next period

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
SCRYPT_MAXMEM = 64 * 1024 * 1024

LOGIN_FILE = "mcp_oauth.json"
DB_FILE = "mcp_oauth.sqlite"


# ──────────────────────────────────────────────────────────────── secrets on disk

def login_path() -> Path:
    return config.config_dir() / LOGIN_FILE


def db_path(cfg: config.Config) -> Path:
    return cfg.data_dir / DB_FILE


def _write_private(path: Path, text: str) -> None:
    """Writes `text` to `path` atomically, readable only by its owner."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def hash_passphrase(passphrase: str, salt: bytes | None = None) -> dict:
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.scrypt(passphrase.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                            maxmem=SCRYPT_MAXMEM, dklen=32)
    return {"n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P,
            "salt": base64.b64encode(salt).decode(), "hash": base64.b64encode(digest).decode()}


def check_passphrase(stored: dict, passphrase: str) -> bool:
    try:
        salt = base64.b64decode(stored["salt"])
        expected = base64.b64decode(stored["hash"])
        digest = hashlib.scrypt(passphrase.encode(), salt=salt, n=int(stored["n"]), r=int(stored["r"]),
                                p=int(stored["p"]), maxmem=SCRYPT_MAXMEM, dklen=len(expected))
    except (KeyError, TypeError, ValueError):
        return False
    return hmac.compare_digest(digest, expected)


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()


def totp_at(secret: str, step: int) -> str:
    """The RFC 6238 code (HMAC-SHA1, 6 digits) of a time step."""
    key = base64.b32decode(secret, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**TOTP_DIGITS).zfill(TOTP_DIGITS)


def totp_step(now: float) -> int:
    return int(now // TOTP_PERIOD)


def totp_match(secret: str, code: str, now: float) -> int | None:
    """The time step whose code is `code`, within the window around `now`; None if none is."""
    code = code.strip().replace(" ", "")
    if len(code) != TOTP_DIGITS or not code.isdigit():
        return None
    current = totp_step(now)
    found = None
    for step in range(current - TOTP_WINDOW, current + TOTP_WINDOW + 1):
        if hmac.compare_digest(totp_at(secret, step), code):
            found = step
    return found


def otpauth_uri(secret: str, label: str) -> str:
    name = quote(f"cairn:{label}")
    return (f"otpauth://totp/{name}?secret={secret}&issuer=cairn&algorithm=SHA1"
            f"&digits={TOTP_DIGITS}&period={TOTP_PERIOD}")


def save_login(passphrase: str, totp_secret: str, path: Path | None = None) -> None:
    if len(passphrase) < MIN_PASSPHRASE:
        raise CairnError(f"the passphrase is too short: at least {MIN_PASSPHRASE} characters")
    data = {"passphrase": hash_passphrase(passphrase), "totp": totp_secret}
    _write_private(path or login_path(), json.dumps(data, indent=2) + "\n")


def load_login(path: Path | None = None) -> dict | None:
    """The passphrase hash and TOTP secret, or None if `cairn mcp oauth setup` was not run."""
    path = path or login_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise CairnError(f"{path}: could not read the OAuth login: {e}") from None
    if not isinstance(data, dict) or "passphrase" not in data or "totp" not in data:
        raise CairnError(f"{path}: not an OAuth login file; run `cairn mcp oauth setup` again")
    return data


# ──────────────────────────────────────────────────────────────── store

def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created REAL NOT NULL, last_used REAL NOT NULL);
CREATE TABLE IF NOT EXISTS codes (
    hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL,
    explicit INTEGER NOT NULL, challenge TEXT NOT NULL, scopes TEXT NOT NULL,
    resource TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (
    hash TEXT PRIMARY KEY, kind TEXT NOT NULL, client_id TEXT NOT NULL, family TEXT NOT NULL,
    scopes TEXT NOT NULL, resource TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS tokens_family ON tokens (family);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class OAuthStore:
    """Clients, codes, tokens and the sign-in counters, in one SQLite file (mode 0600)."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        with self._db() as db:
            db.executescript(SCHEMA)

    def _db(self):
        return closing(sqlite3.connect(self.path, timeout=10, isolation_level=None))

    # meta

    def get(self, key: str, default: str = "") -> str:
        with self._db() as db:
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def put(self, **values: object) -> None:
        with self._db() as db:
            db.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                           [(k, str(v)) for k, v in values.items()])

    # clients

    def client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._db() as db:
            row = db.execute("SELECT info FROM clients WHERE client_id = ?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row[0]) if row else None

    def add_client(self, info: OAuthClientInformationFull, now: float) -> None:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM clients WHERE last_used < ? AND client_id NOT IN "
                "(SELECT client_id FROM tokens WHERE expires > ?)", (now - CLIENT_IDLE, now))
            (count,) = db.execute("SELECT count(*) FROM clients").fetchone()
            if count >= MAX_CLIENTS:
                db.execute("ROLLBACK")
                raise RegistrationError("invalid_client_metadata",
                                        "too many registered clients; `cairn mcp oauth revoke` clears them")
            db.execute("INSERT INTO clients (client_id, info, created, last_used) VALUES (?, ?, ?, ?)",
                       (info.client_id, info.model_dump_json(), now, now))
            db.execute("COMMIT")

    def touch_client(self, client_id: str, now: float) -> None:
        with self._db() as db:
            db.execute("UPDATE clients SET last_used = ? WHERE client_id = ?", (now, client_id))

    # codes

    def add_code(self, code: str, client_id: str, params: AuthorizationParams, resource: str,
                 now: float) -> None:
        with self._db() as db:
            db.execute("DELETE FROM codes WHERE expires < ?", (now,))
            db.execute(
                "INSERT INTO codes (hash, client_id, redirect_uri, explicit, challenge, scopes, resource, "
                "expires) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (_digest(code), client_id, str(params.redirect_uri),
                 int(params.redirect_uri_provided_explicitly), params.code_challenge,
                 " ".join(params.scopes or [SCOPE]), resource, now + CODE_TTL))

    def code(self, code: str) -> sqlite3.Row | None:
        with self._db() as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM codes WHERE hash = ?", (_digest(code),)).fetchone()

    def take_code(self, code: str, client_id: str) -> bool:
        """Deletes the code; False if it was already used (or is another client's)."""
        with self._db() as db:
            cur = db.execute("DELETE FROM codes WHERE hash = ? AND client_id = ?", (_digest(code), client_id))
            return cur.rowcount == 1

    # tokens

    def add_tokens(self, client_id: str, family: str, scopes: list[str], resource: str,
                   now: float) -> tuple[str, str]:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        joined = " ".join(scopes)
        rows = [(_digest(access), "access", client_id, family, joined, resource, now, now + ACCESS_TTL),
                (_digest(refresh), "refresh", client_id, family, joined, resource, now, now + REFRESH_TTL)]
        with self._db() as db:
            db.execute("DELETE FROM tokens WHERE expires < ?", (now,))
            db.executemany("INSERT INTO tokens (hash, kind, client_id, family, scopes, resource, created, "
                           "expires) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        return access, refresh

    def token(self, value: str, kind: str) -> sqlite3.Row | None:
        with self._db() as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM tokens WHERE hash = ? AND kind = ?",
                              (_digest(value), kind)).fetchone()

    def use_refresh(self, value: str) -> bool:
        """Marks a refresh token used; False if it already was (it is being replayed)."""
        with self._db() as db:
            cur = db.execute("UPDATE tokens SET used = 1 WHERE hash = ? AND kind = 'refresh' AND used = 0",
                             (_digest(value),))
            return cur.rowcount == 1

    def revoke_family(self, family: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM tokens WHERE family = ?", (family,))

    def revoke_all(self) -> tuple[int, int]:
        """Deletes every token, code and client: every client has to sign in again."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            (tokens,) = db.execute("SELECT count(DISTINCT family) FROM tokens").fetchone()
            (clients,) = db.execute("SELECT count(*) FROM clients").fetchone()
            db.execute("DELETE FROM tokens")
            db.execute("DELETE FROM codes")
            db.execute("DELETE FROM clients")
            db.execute("COMMIT")
        return tokens, clients

    def sessions(self, now: float) -> list[dict]:
        """One entry per client: its name, when it registered and was last used, live sessions."""
        with self._db() as db:
            rows = db.execute(
                "SELECT c.client_id, c.info, c.created, c.last_used, "
                "(SELECT count(*) FROM tokens t WHERE t.client_id = c.client_id AND t.kind = 'refresh' "
                " AND t.used = 0 AND t.expires > ?) FROM clients c ORDER BY c.last_used DESC",
                (now,)).fetchall()
        out = []
        for client_id, info, created, last_used, live in rows:
            parsed = json.loads(info)
            out.append({"client_id": client_id, "name": parsed.get("client_name") or "",
                        "redirect_uris": parsed.get("redirect_uris") or [], "created": created,
                        "last_used": last_used, "sessions": live})
        return out


# ──────────────────────────────────────────────────────────────── provider

@dataclass
class OAuthOptions:
    """`public_url`: the address clients reach cairn at (`https://cairn.example.com`), the
    issuer. `redirect_uris`: the only callbacks a client may register."""
    public_url: str
    store_path: Path
    login_file: Path
    access: str = "every doc in this cairn: reading, writing and deleting"   # what the login page says
    redirect_uris: tuple[str, ...] = (CLAUDE_CALLBACK,)
    fail_delay: float = 1.0
    clock: Callable[[], float] = field(default=time.time)


@dataclass
class _Pending:
    client_id: str
    params: AuthorizationParams
    resource: str
    expires: float


def check_public_url(url: str) -> str:
    """The issuer URL, without a trailing slash: https (or http on a loopback name), no path."""
    parts = urlsplit(url)
    loopback = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise CairnError(f"--public-url has to be https: {url}")
    if not parts.hostname or parts.path not in ("", "/") or parts.query or parts.fragment \
            or parts.username or parts.password:
        raise CairnError(f"--public-url is the bare address, e.g. https://cairn.example.com: {url}")
    return f"{parts.scheme}://{parts.netloc}"


def _same_url(a: str, b: str) -> bool:
    pa, pb = urlsplit(a), urlsplit(b)
    return (pa.scheme.lower(), (pa.hostname or "").lower(), pa.port, pa.path.rstrip("/"), pa.query) == \
           (pb.scheme.lower(), (pb.hostname or "").lower(), pb.port, pb.path.rstrip("/"), pb.query)


class CairnOAuthProvider:
    """The SDK's `OAuthAuthorizationServerProvider` for one owner, plus the login page.

    `static_token` is the fixed token of `--token-file`: it is accepted as an access token for
    this resource, so the clients that send it keep working."""

    def __init__(self, options: OAuthOptions, resource: str, static_token: str | None):
        self.options = options
        self.issuer = check_public_url(options.public_url)
        self.resource = resource
        self.store = OAuthStore(options.store_path)
        self._static = static_token.encode() if static_token else None
        self._pending: dict[str, _Pending] = {}
        self._login_lock = asyncio.Lock()

    def _now(self) -> float:
        return self.options.clock()

    # registration

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.store.client(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or any(u not in self.options.redirect_uris for u in uris):
            raise RegistrationError("invalid_redirect_uri",
                                    "this server only accepts these redirect URIs: "
                                    + ", ".join(self.options.redirect_uris))
        self.store.add_client(client_info, self._now())

    # authorization

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource is not None and not _same_url(params.resource, self.resource):
            raise AuthorizeError("invalid_target", f"this server only issues tokens for {self.resource}")
        if params.scopes and any(s != SCOPE for s in params.scopes):
            raise AuthorizeError("invalid_scope", f"the only scope is {SCOPE}")
        if load_login(self.options.login_file) is None:
            raise AuthorizeError("temporarily_unavailable",
                                 "the sign-in is not set up yet (cairn mcp oauth setup)")
        now = self._now()
        self._prune_pending(now)
        request_id = secrets.token_urlsafe(32)
        self._pending[request_id] = _Pending(client.client_id or "", params, self.resource, now + REQUEST_TTL)
        return f"{self.issuer}/login?request={request_id}"

    def _prune_pending(self, now: float) -> None:
        for key in [k for k, p in self._pending.items() if p.expires < now]:
            del self._pending[key]
        while len(self._pending) >= MAX_PENDING:
            del self._pending[next(iter(self._pending))]

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        row = self.store.code(authorization_code)
        if row is None or row["client_id"] != client.client_id or row["expires"] < self._now():
            return None
        return AuthorizationCode(
            code=authorization_code, scopes=row["scopes"].split(), expires_at=row["expires"],
            client_id=row["client_id"], code_challenge=row["challenge"], redirect_uri=row["redirect_uri"],
            redirect_uri_provided_explicitly=bool(row["explicit"]), resource=row["resource"])

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        client_id = client.client_id or ""
        if not self.store.take_code(authorization_code.code, client_id):
            raise TokenError("invalid_grant", "authorization code does not exist")
        return self._issue(client_id, authorization_code.scopes, authorization_code.resource or self.resource,
                           secrets.token_urlsafe(16))

    def _issue(self, client_id: str, scopes: list[str], resource: str, family: str) -> OAuthToken:
        now = self._now()
        access, refresh = self.store.add_tokens(client_id, family, scopes, resource, now)
        self.store.touch_client(client_id, now)
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          refresh_token=refresh, scope=" ".join(scopes))

    # refresh

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        row = self.store.token(refresh_token, "refresh")
        if row is None or row["client_id"] != client.client_id:
            return None
        if row["used"]:
            # a rotated refresh token came back: someone holds a copy. End the whole session.
            self.store.revoke_family(row["family"])
            return None
        if row["expires"] < self._now():
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"], scopes=row["scopes"].split(),
                            expires_at=int(row["expires"]), resource=row["resource"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        row = self.store.token(refresh_token.token, "refresh")
        if row is None or not self.store.use_refresh(refresh_token.token):
            if row is not None:
                self.store.revoke_family(row["family"])
            raise TokenError("invalid_grant", "refresh token does not exist")
        return self._issue(client.client_id or "", scopes, row["resource"], row["family"])

    # access

    async def load_access_token(self, token: str) -> AccessToken | None:
        token = token.strip()
        if not token:
            return None
        if self._static is not None and hmac.compare_digest(token.encode(), self._static):
            return AccessToken(token=token, client_id=STATIC_CLIENT_ID, scopes=[SCOPE],
                               resource=self.resource)
        row = self.store.token(token, "access")
        if row is None or row["expires"] < self._now():
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=row["scopes"].split(),
                           expires_at=int(row["expires"]), resource=row["resource"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if token.client_id == STATIC_CLIENT_ID:
            return
        row = self.store.token(token.token, "access") or self.store.token(token.token, "refresh")
        if row is not None:
            self.store.revoke_family(row["family"])

    # the login page

    async def login(self, request: Request) -> Response:
        if request.method == "POST":
            return await self._login_submit(request)
        pending = self._pending_for(request.query_params.get("request", ""))
        if pending is None:
            return _page(_EXPIRED, 400)
        return _page(_form(request.query_params["request"], pending, self.options.access), 200)

    def _pending_for(self, request_id: str) -> _Pending | None:
        pending = self._pending.get(request_id) if request_id else None
        if pending is None or pending.expires < self._now():
            return None
        return pending

    async def _login_submit(self, request: Request) -> Response:
        origin = request.headers.get("origin")
        if origin is not None and not _same_url(origin, self.issuer):
            return _page("<p>This form can only be sent from its own page.</p>", 403)
        length = request.headers.get("content-length")
        if length is None or not length.isdigit() or int(length) > MAX_FORM_BYTES:
            return _page("<p>The form is too large.</p>", 413)
        body = await request.body()
        if len(body) > MAX_FORM_BYTES:
            return _page("<p>The form is too large.</p>", 413)
        form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True).items()}
        request_id = form.get("request", "")

        async with self._login_lock:   # one attempt at a time, so the counter cannot be outrun
            now = self._now()
            locked_until = float(self.store.get("locked_until", "0") or 0)
            if locked_until > now:
                minutes = int((locked_until - now) // 60) + 1
                return _page(f"<p>Too many failed attempts. Try again in {minutes} minutes.</p>", 429)
            pending = self._pending_for(request_id)
            if pending is None:
                return _page(_EXPIRED, 400)
            login = load_login(self.options.login_file)
            if login is None:
                return _page("<p>The sign-in is not set up on this server.</p>", 503)

            passphrase_ok = await asyncio.to_thread(check_passphrase, login["passphrase"],
                                                    form.get("passphrase", ""))
            step = totp_match(login["totp"], form.get("code", ""), now)
            last_step = int(self.store.get("totp_last_step", "-1") or -1)
            if not (passphrase_ok and step is not None and step > last_step):
                failures = int(self.store.get("failures", "0") or 0) + 1
                if failures >= LOCK_AFTER:
                    self.store.put(failures=0, locked_until=now + LOCK_SECONDS)
                else:
                    self.store.put(failures=failures)
                await asyncio.sleep(self.options.fail_delay)
                return _page(_form(request_id, pending, self.options.access,
                                   error="Wrong passphrase or code."), 401)

            self.store.put(failures=0, totp_last_step=step)
            del self._pending[request_id]
            code = secrets.token_urlsafe(32)
            self.store.add_code(code, pending.client_id, pending.params, pending.resource, now)
        target = construct_redirect_uri(str(pending.params.redirect_uri), code=code,
                                        state=pending.params.state)
        return RedirectResponse(target, status_code=302, headers=_HEADERS)


# Two things browsers do that decide these values:
# - under `no-referrer` they send the form with `Origin: null`, which `_login_submit` refuses;
#   `same-origin` keeps the real one and still tells other sites nothing;
# - they apply `form-action` to where the answer to the form redirects too, and a sign-in always
#   ends in the client's callback (and wherever that goes next), so it is left out.
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                               "frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}

_EXPIRED = "<p>This sign-in link has expired or was already used. Start again from the app.</p>"


def _page(body: str, status: int) -> HTMLResponse:
    doc = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
           "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
           "<title>Sign in to cairn</title><style>body{font:16px system-ui,sans-serif;max-width:28rem;"
           "margin:3rem auto;padding:0 1rem}label{display:block;margin:1rem 0 .3rem}"
           "input{width:100%;padding:.5rem;font-size:1rem;box-sizing:border-box}"
           "button{margin-top:1.2rem;padding:.6rem 1.2rem;font-size:1rem}.error{color:#b00020}</style>"
           f"</head><body><h1>Sign in to cairn</h1>{body}</body></html>")
    return HTMLResponse(doc, status_code=status, headers=_HEADERS)


def _form(request_id: str, pending: _Pending, access: str, error: str | None = None) -> str:
    host = urlsplit(str(pending.params.redirect_uri)).hostname or "?"
    message = f"<p class=\"error\">{html.escape(error)}</p>" if error else ""
    return (f"<p><strong>{html.escape(host)}</strong> is asking for access to {html.escape(access)}.</p>"
            f"{message}<form method=\"post\" action=\"/login\" autocomplete=\"off\">"
            f"<input type=\"hidden\" name=\"request\" value=\"{html.escape(request_id)}\">"
            "<label for=\"passphrase\">Passphrase</label>"
            "<input id=\"passphrase\" name=\"passphrase\" type=\"password\" required autofocus>"
            "<label for=\"code\">Code from the authenticator app</label>"
            "<input id=\"code\" name=\"code\" inputmode=\"numeric\" pattern=\"[0-9 ]*\" maxlength=\"7\" "
            "autocomplete=\"one-time-code\" required>"
            "<button type=\"submit\">Allow</button></form>")
