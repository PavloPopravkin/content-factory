import base64
import hashlib
import json
from pathlib import Path
import stat
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import httpx
import pytest

from content_factory.publishers import wowman_youtube as youtube


AUTHORIZED_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
)


@pytest.fixture
def flow(tmp_path: Path):
    state_dir = tmp_path / "private"
    state_dir.mkdir(mode=0o700)
    ids = {lang: "UC" + str(index) * 22 for index, lang in enumerate(youtube.LOCALES)}
    settings = youtube.Settings("synthetic.apps.googleusercontent.com", "test-secret", ids, state_dir)
    now = [1_000]
    provider = {"called": 0, "channel": ids["EN"], "title": "WowMan EN <Team>", "scope": " ".join(AUTHORIZED_SCOPES)}

    def google(request: httpx.Request) -> httpx.Response:
        provider["called"] += 1
        if str(request.url) == youtube.GOOGLE_TOKEN:
            form = parse_qs(request.content.decode())
            assert form["redirect_uri"] == [youtube.CALLBACK]
            assert form["client_secret"] == ["test-secret"]
            expected = hashlib.sha256(form["code_verifier"][0].encode()).digest()
            assert base64.urlsafe_b64encode(expected).decode().rstrip("=") == provider["challenge"]
            return httpx.Response(200, json={"access_token": "test-access", "refresh_token": "test-refresh",
                                             "scope": provider["scope"]})
        assert str(request.url).startswith(youtube.YOUTUBE_CHANNELS + "?")
        assert request.url.params["mine"] == "true"
        assert request.headers["authorization"] == "Bearer test-access"
        return httpx.Response(200, json=provider.get("channels", {
            "items": [{"id": provider["channel"], "snippet": {"title": provider["title"]}}]}))

    app = youtube.create_app(settings, transport=httpx.MockTransport(google), clock=lambda: now[0])
    store = youtube._Authorizations(state_dir)
    with TestClient(app, base_url=youtube.ORIGIN, follow_redirects=False) as client:
        yield client, provider, state_dir, now, store


def begin(flow, locale="EN"):
    client, provider, _, now, store = flow
    origin = {"Origin": youtube.ORIGIN}
    link = urlsplit(store.invite(locale, now[0]))
    assert not link.query and youtube.OPAQUE.fullmatch(link.fragment)
    assert client.get(link.path).status_code == 200  # Link preview does not spend the invitation.
    body = {"ticket": link.fragment}
    assert client.post(link.path, json=body, headers={"Origin": "https://bad.example"}).status_code == 400
    other_locale = "EN" if locale == "RU" else "RU"
    assert client.post(youtube.PREFIX + "/" + other_locale, json=body, headers=origin).status_code == 400
    initial = client.post(link.path, json=body, headers=origin)
    assert initial.status_code == 200
    assert "HttpOnly" in initial.headers["set-cookie"] and "Secure" in initial.headers["set-cookie"]
    query = parse_qs(urlsplit(initial.json()["url"]).query)
    assert query["redirect_uri"] == [youtube.CALLBACK]
    assert query["code_challenge_method"] == ["S256"]
    assert query["prompt"] == ["consent"]
    assert set(query["scope"][0].split()) == set(AUTHORIZED_SCOPES)
    provider["challenge"] = query["code_challenge"][0]
    assert client.post(link.path, json=body, headers=origin).status_code == 400
    return {"state": query["state"][0], "code": "test-code"}


def test_confirm_expected_channel_in_same_browser_once(flow):
    client, provider, directory, _, _ = flow
    params = begin(flow)
    assert client.get(youtube.PREFIX + "/health").json() == {"status": "ok"}
    with TestClient(client.app, base_url=youtube.ORIGIN, follow_redirects=False) as stranger:
        not_bound = stranger.get(youtube.PREFIX + "/callback", params=params)
        assert not_bound.headers["location"].endswith("/unavailable")
        assert provider["called"] == 0
    result = client.get(youtube.PREFIX + "/callback", params=params)
    assert result.status_code == 303 and result.headers["location"].endswith("/result/EN")
    assert "test-code" not in result.headers["location"]
    page = client.get(result.headers["location"])
    assert "Подключён канал WowMan EN &lt;Team&gt; (EN)." in page.text
    assert "test-refresh" not in page.text
    assert page.headers["Referrer-Policy"] == "no-referrer"
    assert json.loads((directory / "youtube-EN.json").read_text())["refresh_token"] == "test-refresh"
    assert stat.S_IMODE((directory / "youtube-EN.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((directory / "authorizations.sqlite3").stat().st_mode) == 0o600
    assert not list(directory.glob("youtube-RU.json"))
    with TestClient(client.app, base_url=youtube.ORIGIN, follow_redirects=False) as stranger:
        assert "WowMan EN" not in stranger.get(result.headers["location"]).text
    assert client.get(youtube.PREFIX + "/callback", params=params).headers["location"].endswith("/unavailable")
    assert provider["called"] == 2


def test_wrong_channel_never_stores_refresh_token(flow):
    client, provider, directory, _, _ = flow
    params = begin(flow)
    provider["channel"] = "UC" + "X" * 22
    assert client.get(youtube.PREFIX + "/callback", params=params).headers["location"].endswith("/unavailable")
    assert not list(directory.glob("youtube-*.json"))
    assert "Подключение не подтверждено" in client.get(youtube.PREFIX + "/result/EN").text


def test_expired_flow_and_invite_do_not_reach_google(flow):
    client, provider, _, now, store = flow
    params = begin(flow)
    now[0] += youtube.FLOW_SECONDS
    assert client.get(youtube.PREFIX + "/callback", params=params).headers["location"].endswith("/unavailable")
    expired = urlsplit(store.invite("UA", now[0]))
    now[0] += youtube.INVITE_SECONDS
    assert client.post(expired.path, headers={"Origin": youtube.ORIGIN}, json={"ticket": expired.fragment}).status_code == 400
    assert provider["called"] == 0


@pytest.mark.parametrize("unexpected", ["ambiguous", "more-pages", "missing-analytics", "additional-scope"])
def test_unexpected_google_grant_is_not_stored(flow, unexpected):
    client, provider, directory, _, _ = flow
    params = begin(flow)
    selected = {"id": provider["channel"], "snippet": {"title": provider["title"]}}
    if unexpected == "ambiguous":
        provider["channels"] = {"items": [selected, {"id": "UC" + "X" * 22}]}
    elif unexpected == "more-pages":
        provider["channels"] = {"items": [selected], "nextPageToken": "more"}
    elif unexpected == "missing-analytics":
        provider["scope"] = " ".join(scope for scope in AUTHORIZED_SCOPES if not scope.endswith("/yt-analytics.readonly"))
    else:
        provider["scope"] += " https://www.googleapis.com/auth/youtube.force-ssl"
    reply = client.get(youtube.PREFIX + "/callback", params=params)
    assert reply.headers["location"].endswith("/unavailable")
    assert not list(directory.glob("youtube-*.json"))
