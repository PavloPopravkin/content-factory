from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import ipaddress
import json
import math
import mimetypes
from pathlib import Path
import signal
import socket
import subprocess
import threading
import time
from typing import Any, Protocol

import httpx

from ..config import Channel
from ..models import Asset, Delivery, Part, Result, Slot, State
from ..redact import redact

MAX_REDIRECTS = 3
MIN_REQUEST_TIME = 30.0  # seconds; a request that starts with less would likely end `unknown`, so it does not start
NAT64 = ipaddress.ip_network("64:ff9b::/96")
NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


class PublisherError(RuntimeError):
    uncertain = False


class PublishRejected(PublisherError):
    pass


class PublishDeferred(PublisherError):
    def __init__(self, message: str, retry_after: float = 60):
        super().__init__(message)
        self.retry_after = max(1, retry_after) if math.isfinite(retry_after) else 60


class UnknownResult(PublisherError):
    uncertain = True


class PolicyBlocked(PublisherError):
    pass


class UnsupportedOperation(PublisherError):
    pass


class Publisher(Protocol):
    def publish(self, delivery: Delivery, slot: Slot, channel: Channel, media: list[Asset]) -> Result: ...
    def reconcile(self, delivery: Delivery) -> Result: ...
    def delete(self, part: Part) -> None: ...


@contextmanager
def hard_stop(deadline: float) -> Iterator[None]:
    """Interrupt the network call inside at `deadline` (`time.monotonic`) with `httpx.ReadTimeout`.

    An httpx timeout limits one connect, read or write, so a slow peer can stretch a request far past it. Keep the body to
    network and files: the exception can come at any point. Only the main thread gets signals (`cf tick` runs there);
    elsewhere the httpx timeouts remain."""
    if deadline == math.inf or threading.current_thread() is not threading.main_thread():
        yield
        return

    def expired(signum: int, frame: Any) -> None:
        raise httpx.ReadTimeout("deadline of the whole send")
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, max(deadline - time.monotonic(), 0.001))
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class HttpPublisher:
    token = ""
    deadline = math.inf  # `time.monotonic` when the current send must be over; an adapter with a limit sets it

    def __init__(self, client: httpx.Client, *, gate: Callable[[], None] = lambda: None,
                 checkpoint: Callable[[Result], None] = lambda result: None):
        self.client = client
        self.gate = gate
        self.checkpoint = checkpoint

    def reason(self, why: object) -> str:
        """The provider's own words for an error text. It can quote the media URL or the token back."""
        if not why:
            return ""
        text = str(why).replace(self.token, "***") if self.token else str(why)
        return f": {redact(text)[:200]}"  # cut last: half a token would not be recognised

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self.gate()
        left = self.deadline - time.monotonic()
        if left < MIN_REQUEST_TIME:
            raise PublishRejected("no time left in this send; the request was not made")
        kwargs["timeout"] = min(kwargs.get("timeout", 30.0), left)
        try:
            with hard_stop(self.deadline):
                response = self.client.request(method, url, **kwargs)
        except httpx.RequestError as exc:
            # Deliberately omit request URLs and bodies: Telegram URLs contain the bot token.
            raise UnknownResult(f"transport {type(exc).__name__}; verify externally before retry") from None
        try:
            body = response.json()
        except (ValueError, UnicodeError):
            body = None
        error = body.get("error", {}) if isinstance(body, dict) else {}
        graph_throttle = (isinstance(error, dict) and error.get("code") in (4, 17, 32, 613)
                          and httpx.URL(url).host == "graph.facebook.com")
        telegram_throttle = (isinstance(body, dict) and body.get("ok") is False and body.get("error_code") == 429
                             and httpx.URL(url).host == "api.telegram.org")
        if (response.status_code == 429 or graph_throttle or telegram_throttle
                or (400 <= response.status_code < 500 and response.status_code != 408
                    and "Retry-After" in response.headers)):
            delays = [60.0]
            parameters = body.get("parameters", {}) if isinstance(body, dict) else {}
            if isinstance(parameters, dict) and isinstance(parameters.get("retry_after"), (int, float)):
                delays = [float(parameters["retry_after"])]
            header = response.headers.get("Retry-After")
            if header:
                try:
                    delay = float(header)
                except ValueError:
                    try:
                        delay = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
                    except (ValueError, TypeError, OverflowError):
                        delay = 60.0
                delays = [max(delay, delays[0])] if parameters else [delay]
            raise PublishDeferred("provider rate limit; request rejected before acceptance", max(delays))
        if response.status_code >= 500 or response.status_code in (408,):
            raise UnknownResult(f"provider HTTP {response.status_code}; acceptance uncertain")
        if response.is_error:
            # Telegram says in `description` what it refused.
            why = body.get("description") if isinstance(body, dict) and body.get("ok") is False else None
            raise PublishRejected(f"provider HTTP {response.status_code}{self.reason(why)}")
        try:
            return response.json()
        except (ValueError, UnicodeError):
            raise UnknownResult("provider returned invalid JSON") from None

    def download(self, url: str, target: Path, *, limit: int, deadline: float) -> None:
        """Fetch a public https file for an upload, at most `limit` bytes, until `deadline` (`time.monotonic`).

        Every hop passes the gate and goes to the address that was checked, so neither a redirect nor a second DNS answer
        can lead into a private network. Errors name no URL."""
        try:
            hop = httpx.URL(url)
            for _ in range(MAX_REDIRECTS + 1):
                self.gate()
                if time.monotonic() > deadline:
                    raise PublishRejected("media download took too long")
                if hop.scheme != "https" or not hop.host or hop.userinfo:
                    raise PublishRejected("media download needs an https URL without credentials")
                host = hop.raw_host.decode("ascii")
                with hard_stop(deadline):
                    request = self.client.build_request(
                        "GET", hop.copy_with(host=public_address(host, hop.port or 443)), timeout=30.0,
                        headers={"Host": hop.netloc.decode("ascii"), "Accept-Encoding": "identity"},
                        extensions={"sni_hostname": host})
                    response = self.client.send(request, stream=True, follow_redirects=False)
                    try:
                        if response.has_redirect_location:
                            hop = hop.join(response.headers["Location"])
                            continue
                        if response.status_code != 200:
                            raise PublishRejected(f"media download HTTP {response.status_code}")
                        size = 0
                        with target.open("wb") as file:
                            for chunk in response.iter_bytes(65536):
                                size += len(chunk)
                                if size > limit:
                                    raise PublishRejected(f"media download is over {limit // 1024 ** 2} MB")
                                if time.monotonic() > deadline:
                                    raise PublishRejected("media download took too long")
                                file.write(chunk)
                        if not size:
                            raise PublishRejected("media download is empty")
                        return
                    finally:
                        response.close()
            raise PublishRejected("media download has too many redirects")
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            raise PublishRejected(f"media download failed ({type(exc).__name__})") from None

    def save(self, delivery: Delivery, *, ids: dict | None = None,
             parts: list[Part] | None = None, state: State = State.SUBMITTING) -> Result:
        result = Result(state=state, external_ids=ids or {}, parts=parts or [])
        self.checkpoint(result)
        delivery.external_ids.update(result.external_ids)
        delivery.state = state
        return result

    @staticmethod
    def part(delivery: Delivery, kind: str, external_id: str | int, url: str | None = None) -> Part:
        return Part(tenant_slug=delivery.tenant_slug, delivery_id=delivery.id,
                    kind=kind, external_id=str(external_id), url=url)


def validate_slot_context(slot: Slot, channel: Channel, media: list[Asset]) -> None:
    """The slot, its channel and its media belong together; checked before any byte leaves the process."""
    if (channel.id not in slot.channel_ids or any(a.tenant_slug != slot.tenant_slug for a in media)
            or [a.id for a in media] != slot.for_channel(channel.id).media_ids):
        raise PublishRejected("tenant, slot, channel or media context mismatch")


def validate_context(delivery: Delivery, slot: Slot, channel: Channel, media: list[Asset]) -> None:
    if delivery.state != State.SUBMITTING:
        raise PublishRejected("only a submitting delivery can publish; never resend an existing result")
    if (delivery.tenant_slug != slot.tenant_slug or delivery.slot_id != slot.id
            or delivery.channel_id != channel.id):
        raise PublishRejected("tenant, slot, channel or media context mismatch")
    validate_slot_context(slot, channel, media)


def remote_url(asset: Asset) -> str:
    url = httpx.URL(asset.source)
    if url.scheme not in ("http", "https") or not url.host or url.username or url.password:
        raise PublishRejected("this provider requires an HTTP(S) media URL without credentials")
    return str(url)


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """An IPv6 address that carries an IPv4 one leads to it (NAT64, 6to4, IPv4-mapped), so both must be public."""
    if address.version == 6:
        if address in NAT64_LOCAL:  # RFC 8215: never global, and where the IPv4 sits is the operator's choice
            return False
        inner = address.ipv4_mapped or address.sixtofour
        if address in NAT64:
            inner = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if inner is not None and not _is_public(inner):
            return False
    return address.is_global and not address.is_multicast


def public_address(host: str, port: int) -> str:
    """An address of `host` to connect to, IPv4 first. One private address among its answers refuses the host."""
    found = [ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    if not found or not all(map(_is_public, found)):
        raise PublishRejected("media host has no public address")
    return str(min(found, key=lambda a: a.version))


def media_file(stack: ExitStack, asset: Asset) -> tuple:
    path = Path(asset.source)
    file = stack.enter_context(path.open("rb"))
    if asset.sha256 is not None:
        actual = hashlib.file_digest(file, "sha256").hexdigest()
        if actual != asset.sha256 or (asset.size is not None and path.stat().st_size != asset.size):
            raise PublishRejected("media changed since approval/ingest")
        file.seek(0)
    return (path.name, file, mimetypes.guess_type(path.name)[0] or "application/octet-stream")


def video_metadata(asset: Asset) -> dict[str, int]:
    values = {k: v for k, v in asset.model_dump().items() if k in ("width", "height", "duration") and v}
    if len(values) < 3 and not asset.source.startswith(("http://", "https://")):
        try:
            output = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=width,height:format=duration", "-of", "json", asset.source],
                capture_output=True, text=True, timeout=10, check=True,
            )
            data = json.loads(output.stdout)
            stream = data.get("streams", [{}])[0]
            for key in ("width", "height"):
                if stream.get(key):
                    values.setdefault(key, stream[key])
            if data.get("format", {}).get("duration"):
                values.setdefault("duration", float(data["format"]["duration"]))
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            pass
    return {k: max(1, math.ceil(float(v))) for k, v in values.items()}
