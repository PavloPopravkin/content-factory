"""Isolated Google OAuth entry point for the four WowMan YouTube channels."""

from __future__ import annotations

import argparse
import base64
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
import time
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
import httpx


ORIGIN = "https://postiz.croscor.com"
PREFIX = "/wowman/youtube"
CALLBACK = ORIGIN + PREFIX + "/callback"
GOOGLE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
YOUTUBE_CHANNELS = "https://www.googleapis.com/youtube/v3/channels"
SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
)
LOCALES = ("EN", "ES", "UA", "RU")
INVITE_SECONDS, FLOW_SECONDS, RECEIPT_SECONDS = 5400, 600, 300
FLOW_COOKIE = "__Secure-wowman-youtube-flow-"
RECEIPT_COOKIE = "__Secure-wowman-youtube-result-"
OPAQUE = re.compile(r"[A-Za-z0-9_-]{43}")
CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
SAFE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                "X-Robots-Tag": "noindex, nofollow"}


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Settings:
    client_id: str
    client_secret: str = field(repr=False)
    channels: dict[str, str]
    state_dir: Path

    def __post_init__(self) -> None:
        if (not self.client_id.endswith(".apps.googleusercontent.com") or not self.client_secret
                or set(self.channels) != set(LOCALES) or len(set(self.channels.values())) != len(LOCALES)
                or any(not CHANNEL_ID.fullmatch(v) for v in self.channels.values())):
            raise ValueError("Invalid WowMan OAuth settings")

    @classmethod
    def from_env(cls) -> Settings:
        return cls(os.environ["WOWMAN_YOUTUBE_CLIENT_ID"], os.environ["WOWMAN_YOUTUBE_CLIENT_SECRET"],
                   {lang: os.environ[f"WOWMAN_YOUTUBE_CHANNEL_{lang}"] for lang in LOCALES},
                   Path(os.environ["WOWMAN_YOUTUBE_STATE_DIR"]))


class _Authorizations:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        if not directory.is_absolute():
            raise ValueError("WowMan state directory must be absolute")
        mode = directory.lstat()
        if not stat.S_ISDIR(mode.st_mode) or stat.S_IMODE(mode.st_mode) != 0o700 or mode.st_uid != os.getuid():
            raise ValueError("WowMan state directory must be owned by the service with mode 0700")
        self.path = directory / "authorizations.sqlite3"
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        except FileExistsError:
            pass
        mode = self.path.lstat()
        if not stat.S_ISREG(mode.st_mode) or stat.S_IMODE(mode.st_mode) != 0o600 or mode.st_uid != os.getuid():
            raise ValueError("WowMan state database must be owned by the service with mode 0600")
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS authorization (
                locale TEXT PRIMARY KEY, invite_hash TEXT, invite_expires INTEGER,
                state_hash TEXT UNIQUE, browser_hash TEXT, verifier TEXT, state_expires INTEGER,
                title TEXT, receipt_expires INTEGER)""")

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            yield db

    def invite(self, locale: str, now: int) -> str:
        if locale not in LOCALES:
            raise ValueError("Unknown WowMan locale")
        ticket = secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute("""INSERT INTO authorization(locale, invite_hash, invite_expires) VALUES (?, ?, ?)
                ON CONFLICT(locale) DO UPDATE SET invite_hash=excluded.invite_hash,
                invite_expires=excluded.invite_expires, state_hash=NULL, browser_hash=NULL,
                verifier=NULL, state_expires=NULL, title=NULL, receipt_expires=NULL""",
                       (locale, _digest(ticket), now + INVITE_SECONDS))
        # The fragment stays out of HTTP requests and cannot be consumed by link previews.
        return f"{ORIGIN}{PREFIX}/{locale}#{ticket}"

    def begin(self, locale: str, ticket: str, browser: str, now: int) -> tuple[str, str] | None:
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        with self._db() as db:
            changed = db.execute("""UPDATE authorization SET invite_hash=NULL, invite_expires=NULL,
                state_hash=?, browser_hash=?, verifier=?, state_expires=?
                WHERE locale=? AND invite_hash=? AND invite_expires>?""",
                                 (_digest(state), _digest(browser), verifier, now + FLOW_SECONDS,
                                  locale, _digest(ticket), now)).rowcount
        return (state, verifier) if changed else None

    def consume(self, state: str, browser: str, now: int) -> tuple[str, str] | None:
        key = _digest(state)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            match = db.execute("""SELECT locale, verifier FROM authorization WHERE state_hash=? AND browser_hash=?
                AND state_expires>? AND verifier IS NOT NULL""", (key, _digest(browser), now)).fetchone()
            if match:
                db.execute("UPDATE authorization SET verifier=NULL WHERE state_hash=?", (key,))
        return match

    def confirm(self, state: str, locale: str, channel_id: str, title: str, refresh_token: str,
                receipt: str, now: int) -> bool:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE authorization SET title=?, browser_hash=?, receipt_expires=?
                WHERE locale=? AND state_hash=? AND verifier IS NULL AND state_expires>? AND title IS NULL""",
                                 (title, _digest(receipt), now + RECEIPT_SECONDS, locale, _digest(state), now)).rowcount
            if changed:
                self._save_channel(locale, channel_id, title, refresh_token)
        return bool(changed)

    def title(self, locale: str, browser: str, now: int) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT title FROM authorization WHERE locale=? AND browser_hash=? AND receipt_expires>?",
                             (locale, _digest(browser), now)).fetchone()
        return row[0] if row else None

    def _save_channel(self, locale: str, channel_id: str, title: str, refresh_token: str) -> None:
        data = {"channel_id": channel_id, "title": title, "refresh_token": refresh_token}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory, delete=False) as handle:
            temp = Path(handle.name)
            try:
                json.dump(data, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(temp, self.directory / f"youtube-{locale}.json")
            finally:
                temp.unlink(missing_ok=True)


def _connect(settings: Settings, locale: str, code: str, verifier: str,
             transport: httpx.BaseTransport | None) -> tuple[str, str] | None:
    with httpx.Client(timeout=8, transport=transport, trust_env=False) as google:
        response = google.post(GOOGLE_TOKEN, data={"code": code, "client_id": settings.client_id,
                               "client_secret": settings.client_secret, "code_verifier": verifier,
                               "grant_type": "authorization_code", "redirect_uri": CALLBACK})
        if response.status_code != 200 or not isinstance(tokens := response.json(), dict):
            return None
        access, refresh, scope = (tokens.get(key) for key in ("access_token", "refresh_token", "scope"))
        if not all(isinstance(s, str) and s for s in (access, refresh, scope)) or set(scope.split()) != set(SCOPES):
            return None
        response = google.get(YOUTUBE_CHANNELS, params={"part": "id,snippet", "mine": "true", "maxResults": 50},
                              headers={"Authorization": f"Bearer {access}"})
        if response.status_code != 200 or not isinstance(channels := response.json(), dict):
            return None
    items = channels.get("items")
    if channels.get("nextPageToken") or not isinstance(items, list) or len(items) != 1:
        return None
    channel = items[0]
    if not isinstance(channel, dict) or channel.get("id") != settings.channels[locale]:
        return None
    snippet = channel.get("snippet")
    title = snippet.get("title") if isinstance(snippet, dict) else None
    return (title.strip(), refresh) if isinstance(title, str) and 0 < len(title.strip()) <= 200 else None


def _page(message: str, *, script: str = "", nonce: str = "", status_code: int = 200) -> HTMLResponse:
    csp = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; style-src 'unsafe-inline'"
    if script:
        csp += f"; script-src 'nonce-{nonce}'; connect-src 'self'"
    return HTMLResponse(f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1"><title>WowMan · YouTube</title>
        <style>body{{margin:0;padding:3rem 1.5rem;font:18px system-ui;color:#17233a;background:#f6f7fa}}
        main{{max-width:34rem;margin:auto}}h1{{font-size:1.75rem;margin-bottom:.75rem}}</style></head>
        <body><main><h1>WowMan · YouTube</h1><p id="status" role="status">{escape(message)}</p></main>{script}</body></html>""",
                        status_code=status_code, headers={**SAFE_HEADERS, "Content-Security-Policy": csp})


def create_app(settings: Settings, *, transport: httpx.BaseTransport | None = None, clock=time.time) -> FastAPI:
    store = _Authorizations(settings.state_dir)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.get(PREFIX + "/health")
    def health():
        return JSONResponse({"status": "ok"}, headers=SAFE_HEADERS)

    @app.get(PREFIX + "/unavailable")
    def unavailable():
        return _page("Подключение не подтверждено. Откройте новую ссылку и выберите нужный канал YouTube.")

    @app.get(PREFIX + "/callback")
    def callback(request: Request):
        bad = RedirectResponse(PREFIX + "/unavailable", 303, headers=SAFE_HEADERS)
        query = request.query_params
        state, code = query.get("state", ""), query.get("code", "")
        if not OPAQUE.fullmatch(state) or len(query.getlist("state")) != 1:
            return bad
        flow_cookie = FLOW_COOKIE + _digest(state)[:24]
        browser = request.cookies.get(flow_cookie, "")
        if not OPAQUE.fullmatch(browser):
            return bad
        try:
            attempt = store.consume(state, browser, int(clock()))
            if not attempt or "error" in query or len(query.getlist("code")) != 1 or not 1 <= len(code) <= 4096:
                return bad
            locale, verifier = attempt
            linked = _connect(settings, locale, code, verifier, transport)
            receipt = secrets.token_urlsafe(32)
            if not linked or not store.confirm(state, locale, settings.channels[locale], *linked, receipt, int(clock())):
                return bad
        except (httpx.HTTPError, ValueError, OSError, sqlite3.Error):
            return bad
        result_path = PREFIX + f"/result/{locale}"
        response = RedirectResponse(result_path, 303, headers=SAFE_HEADERS)
        response.set_cookie(RECEIPT_COOKIE + locale, receipt, max_age=RECEIPT_SECONDS, path=result_path,
                            secure=True, httponly=True, samesite="lax")
        response.delete_cookie(flow_cookie, path=PREFIX + "/callback", secure=True, httponly=True)
        return response

    @app.get(PREFIX + "/result/{locale}")
    def result(locale: str, request: Request):
        if locale not in LOCALES:
            return unavailable()
        receipt = request.cookies.get(RECEIPT_COOKIE + locale, "")
        title = store.title(locale, receipt, int(clock())) if OPAQUE.fullmatch(receipt) else None
        return _page(f"Подключён канал {title} ({locale}).") if title else unavailable()

    @app.get(PREFIX + "/{locale}")
    def start(locale: str):
        if locale not in LOCALES:
            return _page("Такого канала нет.", status_code=404)
        nonce = secrets.token_urlsafe(16)
        script = f"""<script nonce="{nonce}">
        const ticket = location.hash.slice(1);
        history.replaceState(null, '', location.pathname);
        const failed = () => document.getElementById('status').textContent = 'Ссылка устарела. Запросите новую.';
        if (ticket) fetch(location.pathname, {{method:'POST', headers:{{'Content-Type':'application/json'}},
            body:JSON.stringify({{ticket}}), credentials:'same-origin', cache:'no-store'}})
            .then(r => r.ok ? r.json() : Promise.reject())
            .then(data => location.replace(data.url)).catch(failed);
        else failed();</script>"""
        return _page(f"Открываем Google для канала WowMan {locale}…", script=script, nonce=nonce)

    @app.post(PREFIX + "/{locale}")
    async def begin(locale: str, request: Request):
        bad = JSONResponse({"status": "unavailable"}, 400, headers=SAFE_HEADERS)
        if locale not in LOCALES or request.headers.get("origin") != ORIGIN:
            return bad
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > 160:
                return bad
            raw.extend(part)
        try:
            form = json.loads(raw)
        except ValueError:
            return bad
        ticket = form.get("ticket") if isinstance(form, dict) else None
        if not isinstance(ticket, str) or not OPAQUE.fullmatch(ticket):
            return bad
        browser = secrets.token_urlsafe(32)
        attempt = await run_in_threadpool(store.begin, locale, ticket, browser, int(clock()))
        if not attempt:
            return bad
        state, verifier = attempt
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("=")
        query = urlencode({"client_id": settings.client_id, "response_type": "code", "redirect_uri": CALLBACK,
                           "access_type": "offline", "prompt": "consent", "scope": " ".join(SCOPES),
                           "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
        response = JSONResponse({"url": GOOGLE_AUTHORIZE + "?" + query}, headers=SAFE_HEADERS)
        response.set_cookie(FLOW_COOKIE + _digest(state)[:24], browser, max_age=FLOW_SECONDS, path=PREFIX + "/callback",
                            secure=True, httponly=True, samesite="lax")
        return response

    return app


def app_from_env() -> FastAPI:
    return create_app(Settings.from_env())


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description="Issue a private WowMan YouTube invitation")
    cli.add_argument("command", choices=("invite",))
    cli.add_argument("locale", choices=LOCALES)
    args = cli.parse_args()
    settings = Settings.from_env()
    print(_Authorizations(settings.state_dir).invite(args.locale, int(time.time())))
