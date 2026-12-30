"""The HTTP transport behind the interface: payloads, error classes, no token in messages (respx, no network)."""
import httpx
import pytest

from content_factory.bot.telegram_io import Button, FileTooLarge, HttpTelegramIO, Rejected, Uncertain

TOKEN = "123456:SECRET-TOKEN"
API = "https://api.telegram.org"


@pytest.fixture
def io(client):
    return HttpTelegramIO(client, lambda bot_id: TOKEN)


def test_send_message_with_buttons(io, respx_mock):
    route = respx_mock.post(f"{API}/bot{TOKEN}/sendMessage").respond(json={"ok": True, "result": {"message_id": 77}})
    assert io.send_message("7001", 5, "Для кого?", [[Button("Demo", "tc:abc")]]) == 77
    body = route.calls[0].request.content.decode()
    assert '"chat_id":5' in body.replace(" ", "") and '"callback_data":"tc:abc"' in body.replace(" ", "")


def test_answer_callback(io, respx_mock):
    route = respx_mock.post(f"{API}/bot{TOKEN}/answerCallbackQuery").respond(json={"ok": True, "result": True})
    io.answer_callback("7001", "q1")
    assert b"q1" in route.calls[0].request.content


def test_telegram_refusal_is_rejected_with_retry_after(io, respx_mock):
    respx_mock.post(f"{API}/bot{TOKEN}/sendMessage").respond(
        429, json={"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 7}})
    with pytest.raises(Rejected) as excinfo:
        io.send_message("7001", 5, "x")
    assert excinfo.value.retry_after == 7 and excinfo.value.code == 429


@pytest.mark.parametrize("header,body,delay", [(None, None, None), (90, None, 90), (5, 90, 90)])
def test_get_file_rate_limit_without_error_code(io, respx_mock, tmp_path, header, body, delay):
    headers = {"Retry-After": str(header)} if header else {}
    error = {"ok": False, "parameters": {"retry_after": body}} if body else {"ok": False}
    respx_mock.post(f"{API}/bot{TOKEN}/getFile").respond(429, json=error, headers=headers)
    with pytest.raises(Rejected) as caught:
        io.download("7001", "fid", tmp_path / "voice.ogg")
    assert caught.value.code == 429 and caught.value.retry_after == delay


@pytest.mark.parametrize("response", [httpx.Response(502, text="bad gateway"), httpx.Response(200, json={"nope": 1}),
                                      httpx.Response(429, text="proxy", headers={"Retry-After": "6"}),
                                      httpx.Response(200, json={"ok": True, "result": {"no_id": 1}}),
                                      httpx.Response(500, json={"ok": False, "error_code": 500})])
def test_unreadable_or_server_error_answers_are_uncertain(io, respx_mock, response):
    respx_mock.post(f"{API}/bot{TOKEN}/sendMessage").mock(return_value=response)
    with pytest.raises(Uncertain):
        io.send_message("7001", 5, "x")


def test_a_network_error_is_uncertain_and_never_shows_the_token(io, respx_mock):
    respx_mock.post(f"{API}/bot{TOKEN}/sendMessage").mock(side_effect=httpx.ConnectError(f"cannot reach /bot{TOKEN}/"))
    with pytest.raises(Uncertain) as excinfo:
        io.send_message("7001", 5, "x")
    assert TOKEN not in str(excinfo.value) and TOKEN not in repr(excinfo.value.__cause__)


def test_download_writes_the_whole_file_or_nothing(io, respx_mock, tmp_path):
    respx_mock.post(f"{API}/bot{TOKEN}/getFile").respond(json={"ok": True, "result": {"file_path": "photos/a.jpg", "file_size": 5}})
    respx_mock.get(f"{API}/file/bot{TOKEN}/photos/a.jpg").respond(content=b"hello")
    dest = tmp_path / "t" / "a.jpg"
    assert io.download("7001", "fid", dest) == 5 and dest.read_bytes() == b"hello"
    assert not list(dest.parent.glob("*.part"))


def test_download_refuses_a_file_over_the_limit_before_and_while_reading(io, respx_mock, tmp_path):
    respx_mock.post(f"{API}/bot{TOKEN}/getFile").respond(json={"ok": True, "result": {"file_path": "v/a.mp4", "file_size": 50}})
    with pytest.raises(FileTooLarge):
        io.download("7001", "fid", tmp_path / "a.mp4", max_bytes=10)
    respx_mock.post(f"{API}/bot{TOKEN}/getFile").respond(json={"ok": True, "result": {"file_path": "v/b.mp4"}})
    respx_mock.get(f"{API}/file/bot{TOKEN}/v/b.mp4").respond(content=b"x" * 50)
    with pytest.raises(FileTooLarge):
        io.download("7001", "fid", tmp_path / "b.mp4", max_bytes=10)
    assert list(tmp_path.iterdir()) == []                      # no partial file left behind


def test_telegram_says_file_is_too_big(io, respx_mock, tmp_path):
    respx_mock.post(f"{API}/bot{TOKEN}/getFile").respond(
        400, json={"ok": False, "error_code": 400, "description": "Bad Request: file is too big"})
    with pytest.raises(FileTooLarge):
        io.download("7001", "fid", tmp_path / "a.mp4")


@pytest.mark.parametrize("status,error", [(403, Rejected), (404, Rejected), (408, Uncertain),
                                          (429, Rejected), (503, Uncertain)])
def test_file_endpoint_refusals_do_not_disclose_the_url(tmp_path, status, error):
    def handle(request):
        if request.method == "POST":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "private/audio.ogg"}})
        return httpx.Response(status, headers={"Retry-After": "9"}, text=str(request.url))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        io = HttpTelegramIO(client, lambda _: TOKEN)
        with pytest.raises(error) as caught:
            io.download("7001", "fid", tmp_path / "voice.ogg")
    assert str(caught.value) == f"download: HTTP {status}"
    if error is Rejected:
        assert caught.value.code == status
        assert caught.value.retry_after == (9 if status == 429 else None)
    assert not list(tmp_path.iterdir())
