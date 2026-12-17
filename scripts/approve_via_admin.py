#!/usr/bin/env python3
"""Approve one slot through the factory admin, the way an approver does, so the audit row says `via=admin`.

    approve_via_admin.py --base http://127.0.0.1:4057 --email E --password-file F --slot SLOT_ID [--tenant T]

Steps, each one a request a browser makes (nothing here knows a secret the browser would not):
  1. `POST /api/auth/login` on the Postiz fork, the JSON body its sign-in form sends.
  2. `GET /api/factory/token` with the login's `auth` value: the 60 s token the "Factory" page hands to the iframe.
  3. `POST /cf/sso` with `token` and `next=/approvals/<slot>` in the form body (never in a URL): the factory opens a session.
  4. `GET` the approval card; the CSRF value is its `cf-csrf` meta tag, the version and the content hash are the hidden
     fields of the approve form.
  5. `POST` that form the way the Approve button does (htmx: the form fields plus the `X-CF-CSRF` header).

`--base` is one origin that serves both `/api` (Postiz) and `/cf` (factory), as the gateway does. `--tenant`, if
given, must be the tenant the session opens: a different one stops the run before any approval.

Success prints `approved slot=<id> via=admin` and exits 0. Any HTTP error, a missing approve form or a refused
approval exits 1 with the status and the page's own error text on stderr. The password, the tokens and the cookies are
never printed: whatever a server sends back is scrubbed of them first.

Standard library only. Plain http is accepted for loopback addresses only, because the password travels in step 1.
"""
from __future__ import annotations

import argparse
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
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
# The factory's own rule for `next` (content_factory.admin.auth.NEXT_PATH): a slot id outside it would send the browser home.
SLOT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]*")


class Failure(Exception):
    """A run that must end with exit code 1; the message is already safe to print."""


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
    """What the admin pages carry that this script needs: the CSRF meta, the approve form, the panel's alerts and
    the error page's text."""

    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.csrf: str | None = None
        self.form: dict | None = None
        self.ok: list[str] = []
        self.bad: list[str] = []
        self.error: list[str] = []
        self._panel = self._form = self._error = False
        self._alert: tuple[list[str], list[str]] | None = None
        self._error_parts: list[str] = []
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

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = False
        elif tag == "p" and self._alert is not None:
            target, parts = self._alert
            text = " ".join("".join(parts).split())
            if text:
                target.append(text)
            self._alert = None
        elif tag == "section":
            if self._error:
                self.error.append(" ".join("".join(self._error_parts).split()))
            self._panel = self._error = False

    def handle_data(self, data: str) -> None:
        if self._alert is not None:
            self._alert[1].append(data)
        if self._error:
            self._error_parts.append(data + " ")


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
        self.secrets: list[str] = []

    def hide(self, *values: str | None) -> None:
        self.secrets.extend(v for v in values if v)

    def scrub(self, text: str) -> str:
        for secret in sorted(set(self.secrets), key=len, reverse=True):
            text = text.replace(secret, "***")
        return text

    def request(self, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None) -> Reply:
        request = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            response = self.opener.open(request, timeout=TIMEOUT_S)
        except urllib.error.HTTPError as exc:  # an HTTP answer, including the 303 NoRedirect hands back
            response = exc
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise Failure(f"cannot reach {self.base}: {self.scrub(str(reason))}") from None
        try:
            reply = Reply(response.status, response.headers, response.read(MAX_BODY))
        except OSError as exc:
            raise Failure(f"cannot read the answer of {method} {path}: {self.scrub(str(exc))}") from None
        finally:
            response.close()
        for line in reply.headers.get_all("Set-Cookie") or []:
            self.hide(line.split(";", 1)[0].partition("=")[2].strip())
        return reply

    def describe(self, reply: Reply) -> str:
        """`HTTP <status>: <what the server said>`, for a person, cut short and scrubbed."""
        said = reply.json().get("detail")
        if not isinstance(said, str):
            page = Page(reply.text)
            said = " ".join(page.bad + page.error) or ("" if "<" in reply.text[:200] else reply.text)
        said = self.scrub(" ".join(said.split()))
        if len(said) > MAX_ERROR_CHARS:
            said = said[:MAX_ERROR_CHARS] + "..."
        return f"HTTP {reply.status}" + (f": {said}" if said else "")


def parse_base(value: str) -> str:
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise argparse.ArgumentTypeError("must look like http://127.0.0.1:PORT or https://host")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in {"", "/"}:
        raise argparse.ArgumentTypeError("must be an origin only: scheme, host and port")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK:
        raise argparse.ArgumentTypeError("plain http is for loopback only (the password is sent); use https")
    return f"{parts.scheme}://{parts.netloc}"


def read_password(path: Path) -> str:
    try:
        password = path.read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise Failure(f"cannot read the password file: {type(exc).__name__}") from None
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
    if not auth:
        raise Failure("Postiz login answered 200 but gave no auth value")
    org = reply.headers.get("showorg") or reply.set_cookie("showorg")
    client.hide(auth, org)
    return {"auth": auth, **({"showorg": org} if org else {})}


def factory_token(client: Client, login: dict[str, str]) -> str:
    reply = client.request("GET", "/api/factory/token", headers={"Accept": "application/json", **login})
    token = reply.json().get("token")
    if reply.status != 200 or not isinstance(token, str) or not token:
        raise Failure(f"Postiz gave no factory token: {client.describe(reply)}")
    client.hide(token)
    return token


def factory_sso(client: Client, token: str, slot: str) -> str:
    """Exchange the token for a factory session. Returns the path the factory sends the browser to."""
    form = urllib.parse.urlencode({"token": token, "next": f"/approvals/{slot}"}).encode()
    reply = client.request("POST", "/cf/sso", headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html"}, body=form)
    if reply.status != 303:
        raise Failure(f"factory sign-in refused: {client.describe(reply)}")
    wanted = f"/cf/approvals/{slot}"
    location = urllib.parse.urlsplit(reply.headers.get("Location", ""))
    if urllib.parse.unquote(location.path) != wanted or location.netloc:
        raise Failure(f"factory sign-in sent the browser to {client.scrub(location.path or '?')}, not to {wanted}")
    return location.path


def check_tenant(client: Client, tenant: str) -> None:
    reply = client.request("GET", "/cf/session", headers={"Accept": "application/json"})
    if reply.status != 200:
        raise Failure(f"cannot read the factory session: {client.describe(reply)}")
    opened = reply.json().get("tenant")
    if opened != tenant:
        raise Failure(f"the session opened tenant {opened!r}, not {tenant!r}; nothing was approved")


def approve(client: Client, card_path: str, slot: str) -> None:
    card = client.request("GET", card_path, headers={"Accept": "text/html"})
    if card.status != 200:
        raise Failure(f"approval card refused: {client.describe(card)}")
    page = Page(card.text)
    if page.form is None:
        raise Failure("no approve form on the card: " + (client.scrub(" ".join(page.bad)) or "the page has no Approve button"))
    if not page.csrf:
        raise Failure("the approval card carries no CSRF value")
    client.hide(page.csrf)
    fields = page.form["fields"]
    if page.form["method"] != "post" or "slot_version" not in fields or "content_hash" not in fields:
        raise Failure("the approve form is not the one this script knows (POST with slot_version and content_hash)")
    action = urllib.parse.urlsplit(urllib.parse.urljoin(client.base + card_path, page.form["action"]))
    if f"{action.scheme}://{action.netloc}" != client.base or action.query:
        raise Failure("the approve form points away from the factory; nothing was sent")
    reply = client.request("POST", action.path, body=urllib.parse.urlencode(fields).encode(), headers={
        "Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html",
        "X-CF-CSRF": page.csrf, "HX-Request": "true", "HX-Target": "approve-panel"})
    answer = Page(reply.text)
    if reply.status != 200 or not answer.ok:
        raise Failure(f"approval refused: {client.describe(reply)}" if reply.status != 200 else
                      "the factory answered 200 but did not confirm the approval; check the card")


def run(args: argparse.Namespace) -> None:
    if not SLOT_ID.fullmatch(args.slot):
        raise Failure(f"slot id {args.slot!r} cannot be a path segment of the factory pages")
    password = read_password(args.password_file)
    client = Client(args.base)
    client.hide(password)
    login = postiz_login(client, args.email, password)
    token = factory_token(client, login)
    card_path = factory_sso(client, token, args.slot)
    if args.tenant:
        check_tenant(client, args.tenant)
    approve(client, card_path, args.slot)
    print(f"approved slot={args.slot} via=admin")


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
