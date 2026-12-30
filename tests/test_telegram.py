import json
import re
from types import SimpleNamespace

import httpx
import pytest

from content_factory import health
from content_factory.models import State
from content_factory.publishers.base import PolicyBlocked, PublishRejected, UnknownResult, public_address
from content_factory.publishers.telegram import TelegramPublisher
from content_factory.scheduler import tick
from content_factory.storage import utc_text

BASE = "https://api.telegram.org/bottest-token"


def setup(slot, tenant, *media):
    slot.media_ids = [a.id for a in media]
    return tenant.channels[0]


def test_send_message_and_delete(respx_mock, client, delivery, slot, tenant):
    route = respx_mock.post(BASE + "/sendMessage").respond(200, json={"ok": True, "result": {"message_id": 11}})
    adapter = TelegramPublisher(client, "test-token", "-100")
    result = adapter.publish(delivery, slot, setup(slot, tenant), [])
    assert result.state == State.PUBLISHED
    assert result.parts[0].external_id == "11"
    assert json.loads(route.calls[0].request.content) == {"chat_id": "-100", "text": "Hello"}
    deleted = respx_mock.post(BASE + "/deleteMessage").respond(200, json={"ok": True, "result": True})
    adapter.delete(result.parts[0])
    assert json.loads(deleted.calls[0].request.content)["message_id"] == "11"


def test_mixed_album_records_every_id(respx_mock, client, delivery, slot, tenant, photo, video):
    route = respx_mock.post(BASE + "/sendMediaGroup").respond(200, json={"ok": True, "result": [{"message_id": 21}, {"message_id": 22}]})
    checkpoints = []
    adapter = TelegramPublisher(client, "test-token", "-100", checkpoint=checkpoints.append)
    result = adapter.publish(delivery, slot, setup(slot, tenant, photo, video), [photo, video])
    payload = json.loads(route.calls[0].request.content)
    assert [m["type"] for m in payload["media"]] == ["photo", "video"]
    assert payload["media"][0]["caption"] == "Hello"
    assert payload["media"][1]["width"] == 1080
    assert result.external_ids["message_ids"] == ["21", "22"]
    assert [p.external_id for p in checkpoints[0].parts] == ["21", "22"]


def test_long_caption_precedes_album(respx_mock, client, delivery, slot, tenant, photo):
    slot.caption = "x" * 1025
    second = photo.model_copy(update={"id": "second"})
    text = respx_mock.post(BASE + "/sendMessage").respond(200, json={"ok": True, "result": {"message_id": 1}})
    album = respx_mock.post(BASE + "/sendMediaGroup").respond(200, json={"ok": True, "result": [{"message_id": 2}, {"message_id": 3}]})
    result = TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, photo, second), [photo, second])
    assert text.called and album.called
    assert [call.request.url.path.split("/")[-1] for call in respx_mock.calls] == ["sendMessage", "sendMediaGroup"]
    assert all("caption" not in m for m in json.loads(album.calls[0].request.content)["media"])
    assert len(result.parts) == 3


def test_caption_1024_stays_in_media(respx_mock, client, delivery, slot, tenant, photo):
    slot.caption = "x" * 1024
    route = respx_mock.post(BASE + "/sendPhoto").respond(200, json={"ok": True, "result": {"message_id": 1}})
    TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, photo), [photo])
    assert len(json.loads(route.calls[0].request.content)["caption"]) == 1024
    assert set(route.calls[0].request.extensions["timeout"].values()) == {30}  # no file in the request


def test_video_local_ffprobe_multipart(respx_mock, client, delivery, slot, tenant, tmp_path, video, monkeypatch):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"fake-mp4")
    video.source = str(path)
    video.width = video.height = video.duration = None
    def probe(args, **kwargs):
        assert args[0] == "ffprobe"
        return SimpleNamespace(stdout=json.dumps({"streams": [{"width": 640, "height": 480}], "format": {"duration": "3.2"}}))
    monkeypatch.setattr("content_factory.publishers.base.subprocess.run", probe)
    route = respx_mock.post(BASE + "/sendVideo").respond(200, json={"ok": True, "result": {"message_id": 7}})
    result = TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, video), [video])
    body = route.calls[0].request.content
    assert b'name="width"\r\n\r\n640' in body
    assert b'name="height"\r\n\r\n480' in body
    assert b'name="duration"\r\n\r\n4' in body
    assert b"fake-mp4" in body and result.parts[0].external_id == "7"
    assert set(route.calls[0].request.extensions["timeout"].values()) == {300}


def test_video_without_ffprobe(respx_mock, client, delivery, slot, tenant, tmp_path, video, monkeypatch):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"fake")
    video.source = str(path)
    video.width = video.height = video.duration = None
    def missing(*args, **kwargs):
        raise FileNotFoundError()
    monkeypatch.setattr("content_factory.publishers.base.subprocess.run", missing)
    respx_mock.post(BASE + "/sendVideo").respond(200, json={"ok": True, "result": {"message_id": 7}})
    assert TelegramPublisher(client, "test-token", "chat").publish(
        delivery, slot, setup(slot, tenant, video), [video]).state == State.PUBLISHED


@pytest.mark.parametrize("status,body,error", [
    (400, {"ok": False}, PublishRejected),
    (200, {"ok": False, "error_code": 403}, PublishRejected),
    (500, {}, UnknownResult),
    (200, {"ok": True, "result": {}}, UnknownResult),
])
def test_failures(respx_mock, client, delivery, slot, tenant, status, body, error):
    respx_mock.post(BASE + "/sendMessage").respond(status, json=body)
    with pytest.raises(error):
        TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant), [])


def test_timeout_and_reconcile(respx_mock, client, delivery, slot, tenant):
    respx_mock.post(BASE + "/sendMessage").mock(side_effect=httpx.ReadTimeout("secret response lost"))
    adapter = TelegramPublisher(client, "test-token", "chat")
    with pytest.raises(UnknownResult, match="ReadTimeout") as error:
        adapter.publish(delivery, slot, setup(slot, tenant), [])
    assert "test-token" not in str(error.value)
    assert adapter.reconcile(delivery).state == State.UNKNOWN


# --- Telegram cannot take the media by its URL -------------------------------------------------------------------

PUBLIC = "93.184.215.14"
REFUSED = {"ok": False, "error_code": 400, "description": "Bad Request: failed to get HTTP URL content"}


@pytest.fixture
def dns(monkeypatch, tmp_path):
    """Host names answer with these addresses. Temporary directories go under `tmp_path`, so a leftover is visible."""
    hosts = {"media.test": [PUBLIC]}
    monkeypatch.setattr("content_factory.publishers.base.socket.getaddrinfo", lambda host, port, **kwargs: [
        (2, 1, 6, "", (address, port)) for address in hosts[host]])
    folder = tmp_path / "downloads"
    folder.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    yield hosts
    assert list(folder.iterdir()) == []


def attempts(route, *responses):
    route.mock(side_effect=[httpx.Response(status, json=body) for status, body in responses])
    return route


@pytest.mark.parametrize("kind,method", [("photo", "sendPhoto"), ("video", "sendVideo")])
@pytest.mark.parametrize("status,description", [
    (400, "Bad Request: failed to get HTTP URL content"),
    (400, "Bad Request: wrong file identifier/HTTP URL specified"),
    (400, "Bad Request: wrong type of the web page content"),
    (400, "Bad Request: WEBPAGE_CURL_FAILED"),
    (400, "Bad Request: WEBPAGE_MEDIA_EMPTY"),
    (200, "Bad Request: failed to get HTTP URL content"),
])
def test_a_refused_url_is_downloaded_and_uploaded_once(respx_mock, client, delivery, slot, tenant, photo, video, dns,
                                                       kind, method, status, description):
    asset = photo if kind == "photo" else video
    route = attempts(respx_mock.post(f"{BASE}/{method}"), (status, {**REFUSED, "description": description}),
                     (200, {"ok": True, "result": {"message_id": 5}}))
    file = respx_mock.get(host=PUBLIC).respond(200, content=b"media-bytes")
    gates = []
    adapter = TelegramPublisher(client, "test-token", "chat", gate=lambda: gates.append(len(respx_mock.calls)))
    result = adapter.publish(delivery, slot, setup(slot, tenant, asset), [asset])
    assert result.state == State.PUBLISHED and result.external_ids["message_ids"] == ["5"]
    assert gates == [0, 1, 2]                                         # the send, the download, the upload
    [download] = file.calls
    assert download.request.headers["Host"] == "media.test" and download.request.extensions["sni_hostname"] == "media.test"
    upload = route.calls[1].request.content
    assert b"media-bytes" in upload and b"Hello" in upload and b"https://media.test" not in upload


def test_a_refused_album_is_uploaded_whole_and_its_text_is_not_sent_again(respx_mock, client, delivery, slot, tenant, photo,
                                                                          video, dns):
    slot.caption = "x" * 1025
    text = respx_mock.post(BASE + "/sendMessage").respond(200, json={"ok": True, "result": {"message_id": 1}})
    album = attempts(respx_mock.post(BASE + "/sendMediaGroup"),
                     (400, {**REFUSED, "description": 'Bad Request: failed to send message #2 with the error message "WEBPAGE_CURL_FAILED"'}),
                     (200, {"ok": True, "result": [{"message_id": 2}, {"message_id": 3}]}))
    files = respx_mock.get(host=PUBLIC).mock(side_effect=lambda request: httpx.Response(200, content=request.url.path.encode()))
    result = TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, photo, video), [photo, video])
    assert text.call_count == 1 and album.call_count == 2 and files.call_count == 2
    assert result.external_ids["message_ids"] == ["1", "2", "3"]
    body = album.calls[1].request.content
    assert b"attach://media0" in body and b"attach://media1" in body and b"/photo.jpg" in body and b"/video.mp4" in body


@pytest.mark.parametrize("answer,error", [
    (httpx.ReadTimeout("lost"), UnknownResult),
    (httpx.Response(502, json=REFUSED), UnknownResult),
    (httpx.Response(200, text="not json"), UnknownResult),
    (httpx.Response(403, json={**REFUSED, "error_code": 403}), PublishRejected),
    (httpx.Response(400, json={**REFUSED, "description": "Bad Request: chat not found"}), PublishRejected),
    (httpx.Response(400, text="failed to get HTTP URL content"), PublishRejected),
])
def test_any_other_answer_is_never_followed_by_an_upload(respx_mock, client, delivery, slot, tenant, photo, dns, answer, error):
    route = respx_mock.post(BASE + "/sendPhoto").mock(side_effect=[answer])
    with pytest.raises(error):
        TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, photo), [photo])
    assert route.call_count == len(respx_mock.calls) == 1


@pytest.mark.parametrize("second,error", [((400, REFUSED), PublishRejected), (httpx.ReadTimeout("lost"), UnknownResult)])
def test_the_upload_is_the_last_attempt(respx_mock, client, delivery, slot, tenant, photo, dns, second, error):
    second = httpx.Response(second[0], json=second[1]) if isinstance(second, tuple) else second
    route = respx_mock.post(BASE + "/sendPhoto").mock(side_effect=[httpx.Response(400, json=REFUSED), second])
    respx_mock.get(host=PUBLIC).respond(200, content=b"x")
    with pytest.raises(error):
        TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, photo), [photo])
    assert route.call_count == 2


def test_a_refusal_of_an_uploaded_file_is_not_retried(respx_mock, client, delivery, slot, tenant, photo, dns, tmp_path):
    photo.source = str(tmp_path / "local.jpg")
    (tmp_path / "local.jpg").write_bytes(b"x")
    route = respx_mock.post(BASE + "/sendPhoto").respond(400, json=REFUSED)
    with pytest.raises(PublishRejected):
        TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, photo), [photo])
    assert route.call_count == 1


@pytest.mark.parametrize("case,why", [
    ("http", "needs an https URL"), ("private", "no public address"), ("mixed", "no public address"),
    ("metadata", "no public address"), ("redirect_private", "no public address"), ("redirect_http", "needs an https URL"),
    ("redirect_loop", "too many redirects"), ("oversize", "over 10 MB"), ("empty", "is empty"), ("404", "HTTP 404"),
    ("timeout", "failed (ReadTimeout)"), ("slow", "took too long"),
])
def test_an_unsafe_or_failed_download_ends_as_the_refusal(respx_mock, client, delivery, slot, tenant, photo, dns, monkeypatch,
                                                          case, why):
    dns.update({"inside.test": ["10.0.0.5"], "both.test": [PUBLIC, "127.0.0.1"], "169.254.169.254": ["169.254.169.254"]})
    photo.source = {"http": "http://media.test/a.jpg", "private": "https://inside.test/a.jpg", "mixed": "https://both.test/a.jpg",
                    "metadata": "https://169.254.169.254/a.jpg"}.get(case, "https://media.test/a.jpg?key=hidden")
    if case == "slow":
        monkeypatch.setattr("content_factory.publishers.telegram.DOWNLOAD_TIMEOUT", -1.0)
    route = respx_mock.post(BASE + "/sendPhoto").respond(400, json=REFUSED)
    respx_mock.get(host=PUBLIC).mock(side_effect=httpx.ReadTimeout("lost") if case == "timeout" else [{
        "redirect_private": httpx.Response(302, headers={"Location": "https://inside.test/b.jpg"}),
        "redirect_http": httpx.Response(302, headers={"Location": "http://media.test/b.jpg"}),
        "redirect_loop": httpx.Response(302, headers={"Location": "/a.jpg"}),
        "oversize": httpx.Response(200, content=b"x" * (10 * 1024 ** 2 + 1)),
        "empty": httpx.Response(200), "404": httpx.Response(404, text="no"),
    }.get(case, httpx.Response(200, content=b"x"))] * 4)
    with pytest.raises(PublishRejected) as error:
        TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, photo), [photo])
    assert "could not take the file by its URL" in str(error.value) and why in str(error.value)
    assert "hidden" not in str(error.value) and "test-token" not in str(error.value)
    assert route.call_count == 1
    assert {call.request.url.host for call in respx_mock.calls} <= {"api.telegram.org", PUBLIC}


def test_a_public_redirect_is_followed_and_every_hop_passes_the_gate(respx_mock, client, delivery, slot, tenant, photo, dns):
    dns["cdn.test"] = ["151.101.1.69"]
    attempts(respx_mock.post(BASE + "/sendPhoto"), (400, REFUSED), (200, {"ok": True, "result": {"message_id": 5}}))
    respx_mock.get(host=PUBLIC).respond(302, headers={"Location": "https://cdn.test/b.jpg"})
    respx_mock.get(host="151.101.1.69").respond(200, content=b"x")
    gates = []
    TelegramPublisher(client, "test-token", "chat", gate=lambda: gates.append(1)).publish(
        delivery, slot, setup(slot, tenant, photo), [photo])
    assert len(gates) == len(respx_mock.calls) == 4


@pytest.mark.parametrize("caption,state", [("short", State.FAILED), ("x" * 1025, State.UNKNOWN)],
                         ids=["media only", "text sent"])
def test_a_failed_recovery_is_final_for_the_tick_and_a_sent_text_is_never_sent_again(
        respx_mock, store, tenant, slot, photo, now, client, monkeypatch, dns, caption, state):
    dns["media.test"] = ["10.0.0.5"]
    tenant.channels[0].publisher = "telegram"
    monkeypatch.setenv(tenant.channels[0].secret_ref, "test-token")
    text = respx_mock.post(BASE + "/sendMessage").respond(200, json={"ok": True, "result": {"message_id": 1}})
    media = respx_mock.post(BASE + "/sendPhoto").respond(400, json=REFUSED)
    store.add_asset(photo)
    slot.caption, slot.media_ids = caption, [photo.id]
    store.add_slot(slot)
    tick(store, tenant, clock=lambda: now, client=client)
    [delivery] = store.deliveries(tenant.slug)
    assert delivery.state == state and "no public address" in delivery.error
    tick(store, tenant, clock=lambda: now, client=client)
    assert text.call_count == (len(caption) > 1024) and media.call_count == 1


@pytest.mark.parametrize("closes_at,sent", [(2, 1), (3, 2)])
def test_a_gate_that_closes_during_the_recovery_stops_it(respx_mock, client, delivery, slot, tenant, photo, dns, closes_at, sent):
    calls = []

    def gate():
        calls.append(1)
        if len(calls) == closes_at:
            raise PolicyBlocked("shabbat_window")
    respx_mock.post(BASE + "/sendPhoto").respond(400, json=REFUSED)
    respx_mock.get(host=PUBLIC).respond(200, content=b"x")
    with pytest.raises(PolicyBlocked):
        TelegramPublisher(client, "test-token", "chat", gate=gate).publish(delivery, slot, setup(slot, tenant, photo), [photo])
    assert len(respx_mock.calls) == sent


# --- what a stored error may hold, and where a download may go ------------------------------------------------------

SOURCE = "https://media.test/my photo.jpg?key=hidden"  # a space: a mask that stops at it would leave the key


@pytest.mark.parametrize("status", [400, 200])
@pytest.mark.parametrize("description", [
    f'failed to get HTTP URL content "{SOURCE}"',
    f"({SOURCE}):EXTERNAL_URL_INVALID",
    f"{SOURCE}:WEBPAGE_CURL_FAILED",
    f"wrong type of the web page content: {SOURCE}&sig=hidden",
    f"wrong type of the web page content: {SOURCE.partition('?')[0]}?tag=two words&key=hidden",
    "EXTERNAL_URL_INVALID media.test/my%20photo.jpg?key=hidden",
    "EXTERNAL_URL_INVALID //user:hidden@media.test:443/my photo.jpg",
    "x" * 160 + " " + SOURCE.replace("https", "HTTPS") + " WEBPAGE_MEDIA_EMPTY",  # the code is past the cut
    "EXTERNAL_URL_INVALID bottest-token/sendPhoto",
    "EXTERNAL_URL_INVALID " + "x" * 140 + " 1234567890:hidden-AbCdEfGhIjKlMnOpQrStUvWx",  # the cut is inside a token
], ids=["quoted", "before a bracket", "before the code", "with a longer query", "with another query", "without the scheme", "with a login", "code past the cut", "our token", "a cut token"])
def test_a_refused_url_is_recognised_and_no_url_or_token_is_kept(respx_mock, store, tenant, slot, photo, now, client,
                                                                 monkeypatch, dns, status, description):
    dns["media.test"] = ["10.0.0.5"]
    tenant.channels[0].publisher = "telegram"
    store.register(tenant)
    monkeypatch.setenv(tenant.channels[0].secret_ref, "test-token")
    respx_mock.post(BASE + "/sendPhoto").respond(status, json={**REFUSED, "description": f"Bad Request: {description}"})
    photo.source = SOURCE
    store.add_asset(photo)
    slot.media_ids = [photo.id]
    store.add_slot(slot)
    lines = []
    tick(store, tenant, clock=lambda: now, client=client, emit=lines.append)
    [delivery] = store.deliveries(tenant.slug)
    assert delivery.state == State.FAILED and "no public address" in delivery.error  # the download was tried
    with store.db:  # `event_log` takes the real clock
        store.db.execute("UPDATE event_log SET at=?", (utc_text(now),))
    report = health.check_slots(store.db, [tenant], now)
    assert report.status is health.Status.FAIL and "failed, " in report.detail
    events = [row[0] for row in store.db.execute("SELECT details FROM event_log WHERE delivery_id=?", (delivery.id,))]
    kept = " ".join([delivery.error, report.detail, *lines, *map(str, events)])
    assert not re.search(r"media\.test|photo\.jpg|hidden|test-token|1234567890", kept, re.IGNORECASE), kept


@pytest.mark.parametrize("code", ["https://media.test/?key=hidden test-token", True])
def test_an_error_code_that_is_not_an_integer_is_not_kept(respx_mock, client, delivery, slot, tenant, code):
    respx_mock.post(BASE + "/sendMessage").respond(200, json={"ok": False, "error_code": code, "description": "refused"})
    with pytest.raises(PublishRejected) as error:
        TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant), [])
    assert str(error.value) == "Telegram error unknown: refused"


@pytest.mark.parametrize("address", [
    "64:ff9b::a00:5", "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe",  # NAT64
    "::ffff:0:a00:5", "::ffff:0:a9fe:a9fe", "::a00:5",          # IPv4-translated, IPv4-compatible
])
def test_an_ipv6_address_with_a_private_ipv4_inside_is_refused(dns, address):
    dns["media.test"] = [address]
    with pytest.raises(PublishRejected, match="no public address"):
        public_address("media.test", 443)


@pytest.mark.parametrize("address", ["64:ff9b::5db8:d70e", "::ffff:0:5db8:d70e", "2606:4700::1111", PUBLIC])
def test_characterisation_a_public_address_of_each_kind_passes(dns, address):
    dns["media.test"] = [address]
    assert public_address("media.test", 443) == address


# --- the size of one post -------------------------------------------------------------------------------------------

MB = 1024 ** 2


def sparse(folder, asset, *sizes):
    """Local copies of this asset with these sizes."""
    copies = []
    for n, size in enumerate(sizes):
        path = folder / f"{asset.kind}-{n}{'.mp4' if asset.kind == 'video' else '.jpg'}"
        with path.open("wb") as file:
            file.truncate(size)
        copies.append(asset.model_copy(update={"id": path.stem, "source": str(path)}))
    return copies


@pytest.mark.parametrize("photos,videos,text,why", [
    ((10 * MB + 1,), (), 5, "photo is over 10 MB"),
    ((), (50 * MB + 1,), 5, "video is over 50 MB"),
    ((5 * MB + 1,), (45 * MB,), 5, "together over 50 MB"),
    ((), (), 16385, "text is over 16384 characters"),
])
def test_publish_refuses_a_post_over_the_limits_before_its_first_request(
        respx_mock, client, delivery, slot, tenant, photo, video, tmp_path, photos, videos, text, why):
    provider = respx_mock.route(host="api.telegram.org").respond(200, json={"ok": True, "result": {"message_id": 1}})
    media = [*sparse(tmp_path, photo, *photos), *sparse(tmp_path, video, *videos)]
    slot.caption = "x" * text
    with pytest.raises(PublishRejected, match=why):
        TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, *media), media)
    assert provider.call_count == 0


def test_characterisation_a_post_exactly_at_the_limits_is_sent(respx_mock, client, delivery, slot, tenant, photo, video, tmp_path):
    media = [*sparse(tmp_path, photo, 10 * MB), *sparse(tmp_path, video, 40 * MB)]
    slot.caption = "x" * 16384
    text = respx_mock.post(BASE + "/sendMessage").respond(200, json={"ok": True, "result": {"message_id": 1}})
    album = respx_mock.post(BASE + "/sendMediaGroup").respond(200, json={"ok": True, "result": [{"message_id": 2}, {"message_id": 3}]})
    result = TelegramPublisher(client, "test-token", "chat").publish(delivery, slot, setup(slot, tenant, *media), media)
    assert result.state == State.PUBLISHED and (text.call_count, album.call_count) == (4, 1)


@pytest.mark.parametrize("local", [False, True], ids=["two URLs", "a local file and a URL"])
def test_downloads_that_make_the_post_too_large_are_not_uploaded(respx_mock, client, delivery, slot, tenant, photo, dns,
                                                                 monkeypatch, tmp_path, local):
    monkeypatch.setattr("content_factory.publishers.telegram.POST_BYTES", 10, raising=False)
    first = sparse(tmp_path, photo, 6)[0] if local else photo.model_copy(update={"id": "first"})
    album = attempts(respx_mock.post(BASE + "/sendMediaGroup"), (400, REFUSED),
                     (200, {"ok": True, "result": [{"message_id": 1}, {"message_id": 2}]}))
    respx_mock.get(host=PUBLIC).respond(200, content=b"x" * 6)
    with pytest.raises(PublishRejected, match="could not take the file by its URL; .* together over"):
        TelegramPublisher(client, "test-token", "chat").publish(
            delivery, slot, setup(slot, tenant, first, photo), [first, photo])
    assert album.call_count == 1


def test_gate_before_every_call(respx_mock, client, delivery, slot, tenant, photo):
    slot.caption = "x" * 1025
    checkpoints = []
    calls = 0
    def gate():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PolicyBlocked("blackout")
    respx_mock.post(BASE + "/sendMessage").respond(200, json={"ok": True, "result": {"message_id": 1}})
    adapter = TelegramPublisher(client, "test-token", "chat", gate=gate, checkpoint=checkpoints.append)
    with pytest.raises(PolicyBlocked):
        adapter.publish(delivery, slot, setup(slot, tenant, photo), [photo])
    assert checkpoints[0].parts[0].external_id == "1"
    assert len(respx_mock.calls) == 1


def test_album_too_large_and_published_never_sent(client, delivery, slot, tenant, photo):
    media = [photo.model_copy(update={"id": str(i)}) for i in range(11)]
    adapter = TelegramPublisher(client, "test-token", "chat")
    with pytest.raises(PublishRejected, match="2-10"):
        adapter.publish(delivery, slot, setup(slot, tenant, *media), media)
    delivery.state = State.PUBLISHED
    with pytest.raises(PublishRejected, match="never resend"):
        adapter.publish(delivery, slot, setup(slot, tenant), [])


def test_partial_album_response_not_hidden_by_long_caption(respx_mock, client, delivery, slot, tenant, photo):
    slot.caption = "x" * 1025
    second = photo.model_copy(update={"id": "second"})
    respx_mock.post(BASE + "/sendMessage").respond(200, json={"ok": True, "result": {"message_id": 1}})
    respx_mock.post(BASE + "/sendMediaGroup").respond(200, json={"ok": True, "result": [{"message_id": 2}]})
    checkpoints = []
    with pytest.raises(UnknownResult, match="different number"):
        TelegramPublisher(client, "test-token", "chat", checkpoint=checkpoints.append).publish(
            delivery, slot, setup(slot, tenant, photo, second), [photo, second])
    assert [p.external_id for c in checkpoints for p in c.parts] == ["1", "2"]


@pytest.mark.parametrize("invalid", [{}, {"message_id": 0}, {"message_id": -1},
                                     {"message_id": True}, {"message_id": 1.5}, {"message_id": "10"}])
def test_malformed_album_still_records_known_message_ids(respx_mock, client, delivery, slot, tenant, photo, invalid):
    second = photo.model_copy(update={"id": "second"})
    route = respx_mock.post(BASE + "/sendMediaGroup").respond(200, json={"ok": True, "result": [{"message_id": 9}, invalid]})
    checkpoints = []
    with pytest.raises(UnknownResult, match="missing message_id"):
        TelegramPublisher(client, "test-token", "chat", checkpoint=checkpoints.append).publish(
            delivery, slot, setup(slot, tenant, photo, second), [photo, second])
    assert checkpoints[0].parts[0].external_id == "9"
    assert delivery.external_ids["message_ids"] == ["9"] and route.call_count == 1
