import json
from datetime import timedelta

import httpx
import pytest

from content_factory.models import State
from content_factory.publishers.base import (
    PublishRejected,
    UnknownResult,
    UnsupportedOperation,
)
from content_factory.publishers.postiz import PostizPublisher

BASE = "https://postiz.test/api/public/v1"


def setup(slot, tenant, *assets, channel_type="tg_channel"):
    channel = tenant.channels[0]
    channel.publisher = "postiz"
    channel.type = channel_type
    slot.media_ids = [a.id for a in assets]
    return channel


def test_upload_create_now_and_reconcile(respx_mock, client, delivery, slot, tenant, photo, now):
    channel = setup(slot, tenant, photo, channel_type="ig")
    upload = respx_mock.post(BASE + "/upload-from-url").respond(200, json={"id": "u1", "path": "https://postiz.test/u.jpg"})
    create = respx_mock.post(BASE + "/posts").respond(200, json=[{"postId": "p1", "integration": channel.external_id}])
    adapter = PostizPublisher(client, "fake-key", "https://postiz.test")
    result = adapter.publish(delivery, slot, channel, [photo])
    assert result.state == State.ACCEPTED
    payload = json.loads(create.calls[0].request.content)
    assert payload["type"] == "now"
    assert payload["posts"][0]["settings"] == {"__type": "instagram", "post_type": "post"}
    assert payload["posts"][0]["value"][0]["image"][0]["id"] == "u1"
    assert create.calls[0].request.headers["Authorization"] == "fake-key"
    assert json.loads(upload.calls[0].request.content)["adjust"] is False
    delivery.created_at = now
    listing = respx_mock.get(BASE + "/posts").respond(200, json={"posts": [
        {"id": "p1", "state": "PUBLISHED", "releaseId": "social1", "releaseURL": "https://social.test/1"}]})
    reconciled = adapter.reconcile(delivery)
    assert reconciled.state == State.PUBLISHED
    assert reconciled.parts[0].external_id == "social1"
    assert listing.calls[0].request.url.params["startDate"].startswith("2026-10-24")


def test_upload_local_mime(respx_mock, client, delivery, slot, tenant, video, tmp_path):
    path = tmp_path / "clip.mp4"
    header = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42"
    path.write_bytes(header)
    video.source = str(path)
    channel = setup(slot, tenant, video)
    upload = respx_mock.post(BASE + "/upload").respond(200, json={"id": "u1", "path": "https://postiz.test/u.mp4"})
    respx_mock.post(BASE + "/posts").respond(200, json=[{"postId": "p1", "integration": channel.external_id}])
    PostizPublisher(client, "key", "https://postiz.test/").publish(delivery, slot, channel, [video])
    assert b"Content-Type: video/mp4" in upload.calls[0].request.content
    assert header in upload.calls[0].request.content


@pytest.mark.parametrize("remote,state", [("QUEUE", State.ACCEPTED), ("PENDING", State.ACCEPTED),
                                         ("ERROR", State.FAILED), ("DRAFT", State.UNKNOWN), ("future-state", State.UNKNOWN)])
def test_state_mapping(respx_mock, client, delivery, remote, state):
    delivery.external_ids = {"post_id": "p1"}
    respx_mock.get(BASE + "/posts").respond(200, json={"posts": [{"id": "p1", "state": remote}]})
    assert PostizPublisher(client, "key", "https://postiz.test").reconcile(delivery).state == state


@pytest.mark.parametrize("posts", [[], [{"id": "p1", "state": "PUBLISHED"}],
                            [{"id": "p1", "state": "PUBLISHED", "releaseId": "  "}]])
def test_missing_release_is_unknown(respx_mock, client, delivery, posts):
    delivery.external_ids = {"post_id": "p1"}
    respx_mock.get(BASE + "/posts").respond(200, json={"posts": posts})
    assert PostizPublisher(client, "key", "https://postiz.test").reconcile(delivery).state == State.UNKNOWN


def test_lost_post_id_does_not_query_or_resend(client, delivery):
    assert PostizPublisher(client, "key", "https://postiz.test").reconcile(delivery).state == State.UNKNOWN


@pytest.mark.parametrize("failure", ["timeout", "error", "malformed"])
def test_create_failures(respx_mock, client, delivery, slot, tenant, failure):
    channel = setup(slot, tenant)
    route = respx_mock.post(BASE + "/posts")
    expected = UnknownResult
    if failure == "timeout":
        route.mock(side_effect=httpx.ReadTimeout("lost"))
    elif failure == "error":
        route.respond(422, json={"error": "invalid"})
        expected = PublishRejected
    else:
        route.respond(200, json={"id": "wrong-shape"})
    with pytest.raises(expected):
        PostizPublisher(client, "key", "https://postiz.test").publish(delivery, slot, channel, [])


def test_delete_is_explicitly_unsupported(client, delivery):
    adapter = PostizPublisher(client, "key", "https://postiz.test")
    with pytest.raises(UnsupportedOperation, match="cannot delete"):
        adapter.delete(adapter.part(delivery, "post", "social1"))


@pytest.mark.parametrize("channel_type,kind,settings", [
    ("fb_page", "reel", {}), ("yt", "post", {}), ("tiktok", "post", {"content_posting_method": "UPLOAD"}),
])
def test_provider_settings_fail_fast(client, delivery, slot, tenant, channel_type, kind, settings):
    channel = setup(slot, tenant, channel_type=channel_type)
    channel.settings = settings
    slot.kind = kind
    with pytest.raises(PublishRejected):
        PostizPublisher(client, "key", "https://postiz.test").publish(delivery, slot, channel, [])


@pytest.mark.parametrize("provider,kind,photos,videos", [
    ("ig", "post", 0, 0), ("ig", "post", 10, 1), ("ig", "reel", 1, 0),
    ("tg_channel", "post", 10, 1), ("yt", "post", 0, 2), ("tiktok", "post", 1, 1),
    ("linkedin", "post", 1, 1), ("fb_page", "post", 0, 2), ("fb_page", "story", 0, 0),
])
def test_invalid_media_before_upload(respx_mock, client, delivery, slot, tenant, photo, video,
                                     provider, kind, photos, videos):
    media = [a.model_copy(update={"id": str(i)}) for i, a in enumerate([photo] * photos + [video] * videos)]
    channel = setup(slot, tenant, *media, channel_type=provider)
    channel.settings = {"title": "clip", "type": "public", "content_posting_method": "DIRECT_POST"}
    slot.kind = kind
    with pytest.raises(PublishRejected, match="media"):
        PostizPublisher(client, "", "https://postiz.test").publish(delivery, slot, channel, media)
    assert not respx_mock.calls


def test_partial_error_keeps_evidence(respx_mock, client, delivery):
    delivery.external_ids = {"post_id": "p1"}
    post = {"id": "p1", "state": "ERROR", "releaseId": "r1", "releaseURL": "https://social.test/r1"}
    route = respx_mock.get(BASE + "/posts").respond(200, json={"posts": [post]})
    adapter = PostizPublisher(client, "", "https://postiz.test")
    result = adapter.reconcile(delivery)
    assert result.state == State.UNKNOWN
    assert result.parts[0].external_id == "r1"
    assert result.parts[0].url == post["releaseURL"]
    delivery.external_ids.update(result.external_ids)
    route.respond(200, json={"posts": [{"id": "p1", "state": "ERROR"}]})
    assert adapter.reconcile(delivery).state == State.UNKNOWN


def test_queue_deadline_allows_late_confirmation(respx_mock, client, delivery, now):
    delivery.created_at = now
    delivery.external_ids = {"post_id": "p1"}
    route = respx_mock.get(BASE + "/posts").respond(200, json={"posts": [{"id": "p1", "state": "QUEUE"}]})
    adapter = PostizPublisher(client, "", "https://postiz.test")
    adapter.clock = lambda: now + timedelta(minutes=59)
    assert adapter.reconcile(delivery).state == State.ACCEPTED
    adapter.clock = lambda: now + timedelta(hours=1)
    assert adapter.reconcile(delivery).state == State.UNKNOWN
    route.respond(200, json={"posts": [{"id": "p1", "state": "PUBLISHED", "releaseId": "r1"}]})
    assert adapter.reconcile(delivery).state == State.PUBLISHED


@pytest.mark.parametrize("count,length,valid", [(10, 1024, True), (2, 1025, False), (11, 1, False)])
def test_telegram_album_boundaries(respx_mock, client, delivery, slot, tenant, photo, count, length, valid):
    media = [photo.model_copy(update={"id": str(i)}) for i in range(count)]
    channel = setup(slot, tenant, *media)
    slot.caption = "a" * length
    adapter = PostizPublisher(client, "", "https://postiz.test")
    if not valid:
        with pytest.raises(PublishRejected, match="media"):
            adapter.publish(delivery, slot, channel, media)
        assert not respx_mock.calls
        return
    respx_mock.post(BASE + "/upload-from-url").respond(200, json={"id": "u", "path": "/u"})
    respx_mock.post(BASE + "/posts").respond(200, json=[{"postId": "p", "integration": channel.external_id}])
    assert adapter.publish(delivery, slot, channel, media).state == State.ACCEPTED


@pytest.mark.parametrize("kind,limit", [("photo", 10 * 1024**2), ("video", 1024**3)])
def test_upload_size_boundaries(respx_mock, client, delivery, slot, tenant, photo, video, kind, limit):
    asset = photo if kind == "photo" else video
    channel = setup(slot, tenant, asset)
    adapter = PostizPublisher(client, "", "https://postiz.test")
    asset.size = limit + 1
    with pytest.raises(PublishRejected, match="size"):
        adapter.publish(delivery, slot, channel, [asset])
    assert not respx_mock.calls
    asset.size = limit
    respx_mock.post(BASE + "/upload-from-url").respond(200, json={"id": "u", "path": "/u"})
    respx_mock.post(BASE + "/posts").respond(200, json=[{"postId": "p", "integration": channel.external_id}])
    assert adapter.publish(delivery, slot, channel, [asset]).state == State.ACCEPTED


@pytest.mark.parametrize("oversized", [True, False])
def test_local_upload_checks_entire_batch_before_http(respx_mock, client, delivery, slot, tenant, photo,
                                                     tmp_path, oversized):
    path = tmp_path / "second.jpg"
    path.write_bytes(b"%PDF-1.7")
    if oversized:
        with path.open("ab") as stream:
            stream.truncate(10 * 1024**2 + 1)
    second = photo.model_copy(update={"id": "second", "source": str(path), "size": 8})
    channel = setup(slot, tenant, photo, second)
    with pytest.raises(PublishRejected, match="size" if oversized else "MIME"):
        PostizPublisher(client, "", "https://postiz.test").publish(delivery, slot, channel, [photo, second])
    assert not respx_mock.calls


@pytest.mark.parametrize("state", ["PUBLISHED", "PROCESSING", "ERROR"])
def test_url_only_survives_later_status_changes(respx_mock, client, delivery, state):
    delivery.external_ids = {"post_id": "p1"}
    adapter = PostizPublisher(client, "", "https://postiz.test")
    url = "https://social.test/r1"
    route = respx_mock.get(BASE + "/posts")
    for response in ({"state": state, "releaseURL": url}, {"state": "QUEUE"}, {"state": "ERROR"}):
        route.respond(200, json={"posts": [{"id": "p1", **response}]})
        result = adapter.reconcile(delivery)
        assert result.state == State.UNKNOWN
        delivery.external_ids.update(result.external_ids)
        assert delivery.external_ids["release_url"] == url
        assert not result.parts


def test_bad_post_entry_is_read_failure(respx_mock, client, delivery):
    delivery.external_ids = {"post_id": "p1"}
    respx_mock.get(BASE + "/posts").respond(200, json={"posts": [None]})
    with pytest.raises(UnknownResult):
        PostizPublisher(client, "", "https://postiz.test").reconcile(delivery)


def test_changed_second_photo_rejected_before_first_upload(respx_mock, client, delivery, slot, tenant, photo,
                                                           tmp_path, store):
    path = tmp_path / "second.jpg"
    path.write_bytes(b"\xff\xd8\xfforiginal")
    second = photo.model_copy(update={"id": "second", "source": str(path)})
    store.add_asset(second)
    path.write_bytes(b"\xff\xd8\xffmodified")
    channel = setup(slot, tenant, photo, second)
    respx_mock.post(BASE + "/upload-from-url").respond(200, json={"id": "u", "path": "/u"})
    with pytest.raises(PublishRejected, match="media changed"):
        PostizPublisher(client, "", "https://postiz.test").publish(delivery, slot, channel, [photo, second])
    assert not respx_mock.calls


@pytest.mark.parametrize("provider", ["ig", "fb_page"])
def test_mixed_story_sequence_preserves_order(respx_mock, client, delivery, slot, tenant, photo, video, provider):
    channel = setup(slot, tenant, photo, video, channel_type=provider)
    slot.kind = "story"
    images = [{"id": "one", "path": "/one.jpg"}, {"id": "two", "path": "/two.mp4"}]
    respx_mock.post(BASE + "/upload-from-url").mock(side_effect=[httpx.Response(200, json=i) for i in images])
    create = respx_mock.post(BASE + "/posts").respond(200, json=[{"postId": "p", "integration": channel.external_id}])
    PostizPublisher(client, "", "https://postiz.test").publish(delivery, slot, channel, [photo, video])
    post = json.loads(create.calls[0].request.content)["posts"][0]
    assert post["settings"]["post_type"] == "story"
    assert post["value"] == [{"content": slot.caption, "image": images}]
