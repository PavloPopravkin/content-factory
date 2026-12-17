#!/usr/bin/env python3
"""Approve one slot through the factory admin, the way an approver does, so the audit row says `via=admin`.

    approve_via_admin.py --base http://127.0.0.1:4057 --email E --password-file F --slot SLOT_ID [--tenant T]

Steps, each one a request a browser makes (nothing here knows a secret the browser would not):
  1. `POST /api/auth/login` on the Postiz fork, the JSON body its sign-in form sends.
  2. `GET /api/factory/token` with the login's `auth` value: the 60 s token the "Factory" page hands to the iframe.
  3. `POST /cf/sso` with `token` and `next=/approvals/<slot>` in the form body (never in a URL): the factory opens a session.
  4. `GET /cf/session`: the tenant, the CSRF value and the session cookie that every later step must keep.
  5. `GET` the approval card. Its `cf-csrf` meta tag must be the session's CSRF value; the version and the content hash
     are the hidden fields of the approve form. The form must post to `/cf/approvals/<slot>/approve` on the same
     origin, the path this script builds itself: any other action stops the run before a byte is sent.
  6. `POST` that form the way the Approve button does (htmx: the two fields plus the `X-CF-CSRF` header).
  7. `GET` the card again. The run counts as approved only when that fresh card is this slot's, has no approve form
     and shows a new `admin` row in its history for the version and the hash that were posted. The answer to the POST
     is not proof; a cut-off or self-contradicting answer is a failure.
  8. `GET /cf/session` again: tenant, CSRF value and cookie must be the ones of step 4.

`--base` is one origin that serves both `/api` (Postiz) and `/cf` (factory), as the gateway does. `--tenant`, if
given, must be the tenant the session opens: a different one stops the run before any approval ("tenant mismatch").

Success prints `approved slot=<id> via=admin` and exits 0. Any HTTP error, a missing approve form, a refused or
unconfirmed approval, or a session that changed between the steps exits 1 with the status and the page's own error
text on stderr. The password, the tokens, the cookies and the CSRF value are never printed, in any form a server may
echo them (as sent, URL-encoded, JSON- or HTML-escaped, whitespace-collapsed): each is registered for masking the
moment it is read. A server field that an error would echo (the tenant, `Location`) is reduced to a fixed phrase or to
a short safe token.

Standard library only. Plain http is accepted for loopback addresses only, because the password travels in step 1.
"""
from __future__ import annotations

import argparse
import html
import http.client
import http.cookiejar
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path

TIMEOUT_S = 30
MAX_BODY = 2_000_000
MAX_ERROR_CHARS = 300
MASK = "***"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
SESSION_COOKIE = "cf_session"
# The factory's own rule for `next` (content_factory.admin.auth.NEXT_PATH): a slot id outside it would send the browser home.
SLOT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]*")
SAFE_TOKEN = re.compile(r"[A-Za-z0-9._~-]{1,32}")
HASH = re.compile(r"[0-9a-f]{64}")
HISTORY_CELLS = {"Version", "Via", "Hash", "Current"}


class Failure(Exception):
    """A run that must end with exit code 1; `run` scrubs the message before it leaves."""


def masked_forms(secret: str) -> set[str]:
    """Every shape a server may echo a secret in: as sent, whitespace-collapsed (how an error text is normalised),
    URL-encoded (path, strict and form style), JSON-escaped, HTML-escaped, and percent escapes in lower case."""
    base = {secret, " ".join(secret.split())}
    forms = set(base)
    for value in base:
        forms |= {urllib.parse.quote(value), urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value),
                  json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1],
                  html.escape(value), html.escape(value, quote=False)}
    forms |= {re.sub(r"%[0-9A-F]{2}", lambda found: found.group().lower(), form) for form in forms}
    return {form for form in forms if form}


@dataclass
class Reply:
    status: int
    headers: Message
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> dict:
        try:
            value = json.loads(self.body)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def set_cookie(self, name: str) -> str | None:
        for line in self.headers.get_all("Set-Cookie") or []:
            key, _, value = line.split(";", 1)[0].strip().partition("=")
            if key == name and value:
                return value
        return None


class Page(HTMLParser):
    """What the admin pages carry that this script needs: the CSRF meta, the approve form, the panel's alerts, the
    error page's text, the slot id of the card and the rows of its approval history."""

    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.csrf: str | None = None
        self.form: dict | None = None
        self.slot_id: str | None = None
        self.history: list[dict[str, str]] = []
        self.ok: list[str] = []
        self.bad: list[str] = []
        self.error: list[str] = []
        self._panel = self._form = self._error = self._head = False
        self._alert: tuple[list[str], list[str]] | None = None
        self._error_parts: list[str] = []
        self._mono: list[str] | None = None
        self._cell: tuple[str, list[str], str] | None = None
        self._row: dict[str, str] = {}
        self.feed(text)
        self.close()

    def handle_starttag(self, tag: str, attrs: list) -> None:
        a = {k: v or "" for k, v in attrs}
        classes = a.get("class", "").split()
        if tag == "meta" and a.get("name") == "cf-csrf":
            self.csrf = a.get("content", "")
        elif tag == "section" and a.get("id") == "approve-panel":
            self._panel = True
        elif tag == "section" and "error-page" in classes:
            self._error = True
        elif tag == "form" and self._panel and a.get("data-cf") == "approve-form":
            self.form, self._form = {"action": a.get("action", ""), "method": a.get("method", "get").lower(), "fields": {}}, True
        elif tag == "input" and self._form and a.get("name"):
            self.form["fields"][a["name"]] = a.get("value", "")
        elif tag == "p" and self._panel and "alert" in classes:
            target = self.ok if "alert-ok" in classes else self.bad if "alert-bad" in classes else []
            self._alert = (target, [])
        elif tag == "header" and "page-head" in classes:
            self._head = True
        elif tag == "p" and self._head and self.slot_id is None and "mono" in classes:
            self._mono = []
        elif tag == "tr":
            self._row = {}
        elif tag == "td" and a.get("data-label") in HISTORY_CELLS:
            self._cell = (a["data-label"], [], a.get("title", ""))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = False
        elif tag == "p" and self._alert is not None:
            target, parts = self._alert
            text = " ".join("".join(parts).split())
            if text:
                target.append(text)
            self._alert = None
        elif tag == "p" and self._mono is not None:
            self.slot_id = "".join(self._mono).strip()
            self._mono = None
        elif tag == "section":
            if self._error:
                self.error.append(" ".join("".join(self._error_parts).split()))
            self._panel = self._error = False
        elif tag == "header":
            self._head = False
        elif tag == "td" and self._cell is not None:
            label, parts, title = self._cell
            self._row[label] = title or " ".join("".join(parts).split())
            self._cell = None
        elif tag == "tr":
            if "Via" in self._row and "Hash" in self._row:
                self.history.append(self._row)
            self._row = {}

    def handle_data(self, data: str) -> None:
        if self._alert is not None:
            self._alert[1].append(data)
        if self._error:
            self._error_parts.append(data + " ")
        if self._mono is not None:
            self._mono.append(data)
        if self._cell is not None:
            self._cell[1].append(data)

    def admin_approvals(self, version: str, digest: str) -> int:
        """History rows that say: approved through the admin, this version, this hash, and still current."""
        return sum(1 for row in self.history if row.get("Via") == "admin" and row.get("Version") == version
                   and row.get("Hash") == digest and row.get("Current") == "Yes")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 303 is an answer to read (where does the SSO send the browser?), not a hop to follow."""

    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.origin = urllib.parse.urlsplit(self.base)
        # Plain http is only ever loopback here (checked in `parse_base`), where browsers also keep Secure cookies.
        policy = http.cookiejar.DefaultCookiePolicy(secure_protocols=("https", "wss", "http"))
        self.jar = http.cookiejar.CookieJar(policy)
        # No proxies: a proxy variable in the environment must not carry loopback credentials anywhere.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect,
                                                  urllib.request.HTTPCookieProcessor(self.jar))
        self.secrets: set[str] = set()

    def hide(self, *values: object) -> None:
        """Register secrets for masking. Called the moment a value is read, before any check that can raise."""
        self.secrets.update(v for v in values if isinstance(v, str) and v)

    def scrub(self, text: str) -> str:
        forms = {form for secret in self.secrets for form in masked_forms(secret)}
        for form in sorted(forms, key=len, reverse=True):
            text = text.replace(form, MASK)
        return text

    def safe(self, text: str) -> str:
        """Server text for a person: masked, whitespace-collapsed (and masked again, for a secret that the collapsing
        brought together), cut short."""
        said = self.scrub(" ".join(self.scrub(text).split()))
        return said[:MAX_ERROR_CHARS] + "..." if len(said) > MAX_ERROR_CHARS else said

    def session_cookies(self) -> tuple[str, ...]:
        """The factory session cookies the jar would send now: the identity every step of one run must share."""
        return tuple(sorted(c.value or "" for c in self.jar if c.name == SESSION_COOKIE))

    def learn(self, headers: Message) -> None:
        for line in headers.get_all("Set-Cookie") or []:
            self.hide(line.split(";", 1)[0].partition("=")[2].strip())
        self.hide(headers.get("auth"), headers.get("showorg"))

    def request(self, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None) -> Reply:
        request = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            response = self.opener.open(request, timeout=TIMEOUT_S)
        except urllib.error.HTTPError as exc:  # an HTTP answer, including the 303 NoRedirect hands back
            response = exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            raise Failure(f"cannot reach {self.base}: {self.safe(str(reason))}") from None
        self.learn(response.headers)
        try:
            data = self._read(response, method, path)
        finally:
            response.close()
        return Reply(response.status, response.headers, data)

    def _read(self, response, method: str, path: str) -> bytes:
        """The whole answer or a failure: an answer that is longer than MAX_BODY, or shorter than its own
        Content-Length, is cut off, and a cut-off page can show an "approved" that the rest of it takes back."""
        chunks: list[bytes] = []
        size = 0
        try:
            while chunk := response.read(65536):
                size += len(chunk)
                if size > MAX_BODY:
                    raise Failure(f"the answer of {method} {path} is longer than {MAX_BODY} bytes, so it is cut off and not trusted")
                chunks.append(chunk)
        except (OSError, http.client.HTTPException) as exc:
            raise Failure(f"the answer of {method} {path} was cut off ({type(exc).__name__}) and is not trusted") from None
        declared = (response.headers.get("Content-Length") or "").strip()
        if declared.isdigit() and int(declared) != size:
            raise Failure(f"the answer of {method} {path} was cut off ({size} of {declared} bytes) and is not trusted")
        return b"".join(chunks)

    def describe(self, reply: Reply) -> str:
        """`HTTP <status>: <what the server said>`, for a person, cut short and scrubbed."""
        said = reply.json().get("detail")
        if not isinstance(said, str):
            page = Page(reply.text)
            said = " ".join(page.bad + page.error) or ("" if "<" in reply.text[:200] else reply.text)
        said = self.safe(said)
        return f"HTTP {reply.status}" + (f": {said}" if said else "")


@dataclass(frozen=True)
class Bound:
    """The session one run holds: the factory cookie, its CSRF value and the tenant it opens."""
    cookies: tuple[str, ...]
    csrf: str
    tenant: str


def parse_base(value: str) -> str:
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise argparse.ArgumentTypeError("must look like http://127.0.0.1:PORT or https://host")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in {"", "/"}:
        raise argparse.ArgumentTypeError("must be an origin only: scheme, host and port")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK:
        raise argparse.ArgumentTypeError("plain http is for loopback only (the password is sent); use https")
    return f"{parts.scheme}://{parts.netloc}"


def read_password(client: Client, path: Path) -> str:
    try:
        password = path.read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise Failure(f"cannot read the password file: {type(exc).__name__}") from None
    client.hide(password)
    if not password:
        raise Failure("the password file is empty")
    return password


def postiz_login(client: Client, email: str, password: str) -> dict[str, str]:
    """The sign-in form of the fork: JSON with provider LOCAL. Returns the headers that carry the login on later calls.

    The fork sets the `auth` cookie (Secure, SameSite=None, on the domain) and, when NOT_SECURED, repeats the value as
    an `auth` response header. The fork's own page sends it back as an `auth` request header, so both are read here
    and a Secure cookie that a cookie jar would not return over http does not matter."""
    reply = client.request("POST", "/api/auth/login", headers={"Content-Type": "application/json", "Accept": "application/json"},
                           body=json.dumps({"providerToken": "", "provider": "LOCAL", "email": email, "password": password}).encode())
    if reply.status != 200:
        raise Failure(f"Postiz login refused: {client.describe(reply)}")
    auth = reply.headers.get("auth") or reply.set_cookie("auth")
    org = reply.headers.get("showorg") or reply.set_cookie("showorg")
    client.hide(auth, org)
    if not auth:
        raise Failure("Postiz login answered 200 but gave no auth value")
    return {"auth": auth, **({"showorg": org} if org else {})}


def factory_token(client: Client, login: dict[str, str]) -> str:
    reply = client.request("GET", "/api/factory/token", headers={"Accept": "application/json", **login})
    token = reply.json().get("token")
    client.hide(token)
    if reply.status != 200 or not isinstance(token, str) or not token:
        raise Failure(f"Postiz gave no factory token: {client.describe(reply)}")
    return token


def first_segment(path: str) -> str:
    """The one part of a server-sent path that an error may show: its first segment, if it is a plain token."""
    segment = path.lstrip("/").split("/", 1)[0]
    return segment if SAFE_TOKEN.fullmatch(segment) else "?"


def factory_sso(client: Client, token: str, slot: str) -> None:
    """Exchange the token for a factory session. The factory must send the browser to this slot's card."""
    form = urllib.parse.urlencode({"token": token, "next": f"/approvals/{slot}"}).encode()
    reply = client.request("POST", "/cf/sso", headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html"}, body=form)
    if reply.status != 303:
        raise Failure(f"factory sign-in refused: {client.describe(reply)}")
    wanted = card_path(slot)
    location = urllib.parse.urlsplit(reply.headers.get("Location", ""))
    if (urllib.parse.unquote(location.path) != wanted or location.scheme or location.netloc or location.query
            or location.fragment):
        raise Failure(f"factory sign-in sent the browser away from {wanted} (first path segment: {first_segment(location.path)})")


def card_path(slot: str) -> str:
    return f"/cf/approvals/{urllib.parse.quote(slot, safe='')}"


def read_session(client: Client) -> Bound:
    reply = client.request("GET", "/cf/session", headers={"Accept": "application/json"})
    data = reply.json()
    client.hide(data.get("csrf"))
    if reply.status != 200:
        raise Failure(f"cannot read the factory session: {client.describe(reply)}")
    tenant, csrf = data.get("tenant"), data.get("csrf")
    if not isinstance(tenant, str) or not isinstance(csrf, str) or not csrf:
        raise Failure("the factory session answer is not the one this script knows")
    return Bound(client.session_cookies(), csrf, tenant)


def open_card(client: Client, path: str) -> Page:
    reply = client.request("GET", path, headers={"Accept": "text/html"})
    page = Page(reply.text)
    client.hide(page.csrf)
    if reply.status != 200:
        raise Failure(f"approval card refused: {client.describe(reply)}")
    return page


def approve(client: Client, slot: str, tenant: str | None) -> None:
    card = card_path(slot)
    target = f"{card}/approve"
    # The session of the run, read once before the card: every later step must still be this session and this tenant.
    held = read_session(client)
    if tenant is not None and held.tenant != tenant:
        raise Failure("tenant mismatch; nothing was approved")
    page = open_card(client, card)
    if page.form is None:
        raise Failure("no approve form on the card: " + (client.safe(" ".join(page.bad)) or "the page has no Approve button"))
    if not page.csrf:
        raise Failure("the approval card carries no CSRF value")
    if client.session_cookies() != held.cookies or page.csrf != held.csrf:
        raise Failure("the card was opened under another session than the tenant check; nothing was sent")
    if page.slot_id != slot:
        raise Failure("the card is not this slot's card; nothing was sent")
    fields = page.form["fields"]
    if page.form["method"] != "post" or "slot_version" not in fields or "content_hash" not in fields:
        raise Failure("the approve form is not the one this script knows (POST with slot_version and content_hash)")
    version, digest = fields["slot_version"], fields["content_hash"]
    if not version.isdigit() or not HASH.fullmatch(digest):
        raise Failure("the approve form carries values this script does not know; nothing was sent")
    if urllib.parse.urljoin(client.base + card, page.form["action"]) != client.base + target:
        raise Failure("the approve form does not post to this slot's approve path; nothing was sent")
    already = page.admin_approvals(version, digest)
    reply = client.request("POST", target, body=urllib.parse.urlencode({"slot_version": version, "content_hash": digest}).encode(), headers={
        "Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html",
        "X-CF-CSRF": page.csrf, "HX-Request": "true", "HX-Target": "approve-panel"})
    if reply.status != 200:
        raise Failure(f"approval refused: {client.describe(reply)}")
    answer = Page(reply.text)
    if answer.ok and answer.bad:
        raise Failure("the factory's answer to the approval contradicts itself (approved and refused); check the card")
    if not answer.ok:
        raise Failure("the factory answered 200 but did not confirm the approval; check the card")
    # The answer is a claim. The proof is the card, read again, under the session the POST used.
    if client.session_cookies() != held.cookies:
        raise Failure("the factory session changed during the approval; it is not confirmed, check the card")
    fresh = open_card(client, card)
    if (fresh.slot_id != slot or fresh.form is not None or fresh.csrf != held.csrf
            or fresh.admin_approvals(version, digest) <= already):
        raise Failure("the factory said it approved the post, but the card read again does not show the approval; check the card")
    after = read_session(client)
    if after.tenant != held.tenant:
        raise Failure("tenant mismatch after the approval; it is not confirmed, check the card")
    if after != held:
        raise Failure("the factory session changed during the approval; it is not confirmed, check the card")


def execute(client: Client, args: argparse.Namespace) -> None:
    if not SLOT_ID.fullmatch(args.slot):
        raise Failure(f"slot id {args.slot!r} cannot be a path segment of the factory pages")
    password = read_password(client, args.password_file)
    login = postiz_login(client, args.email, password)
    token = factory_token(client, login)
    factory_sso(client, token, args.slot)
    approve(client, args.slot, args.tenant)
    print(f"approved slot={args.slot} via=admin")


def run(args: argparse.Namespace) -> None:
    client = Client(args.base)
    try:
        execute(client, args)
    except Failure as exc:
        raise Failure(client.scrub(str(exc))) from None  # the last mask: nothing leaves without it


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Approve one slot through the factory admin (audit via=admin).")
    parser.add_argument("--base", required=True, type=parse_base, help="origin serving /api (Postiz) and /cf (factory), e.g. http://127.0.0.1:4057")
    parser.add_argument("--email", required=True, help="Postiz user who is the tenant's approver")
    parser.add_argument("--password-file", required=True, type=Path, help="file with that user's Postiz password")
    parser.add_argument("--slot", required=True, help="slot id to approve")
    parser.add_argument("--tenant", help="tenant the session must open; stops before approving if it differs")
    args = parser.parse_args(argv)
    try:
        run(args)
    except Failure as exc:
        print(f"approve_via_admin: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # never a traceback: the run holds a password and tokens
        print(f"approve_via_admin: unexpected {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
