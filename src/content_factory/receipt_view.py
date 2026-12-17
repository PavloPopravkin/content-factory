"""What `cf status` may print of a delivery's `external_ids`.

An imported legacy receipt keeps the whole dictionary the old system wrote, and a publisher keeps its working state
there, so the raw dictionary can hold a credential. The operator needs ids, message ids and public links to follow a
post, nothing more. This is a deny-by-default view: a key is shown only when it names an id, a link or a publisher
stage; a credential-looking key is masked wherever it sits; a link loses its credentials, query and fragment."""
import re
from typing import Any
from urllib.parse import urlsplit

MASK = "***"
# Substrings of a key that mark a credential. A session or a nonce is one too (upload session ids are masked with
# them: the operator follows a post by its ids and links, not by an upload session).
_CREDENTIAL = ("token", "secret", "passw", "cookie", "signature", "credential", "bearer", "oauth", "authoriz",
               "private", "jwt", "session", "nonce")
_CREDENTIAL_WORDS = {"key", "keys", "auth", "pass", "sig"}
# Keys that are not `..._id` but carry a public id, link or publisher stage (publishers/*.py, importers/common.py).
_SHOWN = {"url", "permalink", "file_url", "image_url", "name", "network", "stage", "state", "status", "publish_date",
          "sequence_complete", "promotion_rejected", "upload_phase", "container", "containers", "photo_uploads",
          "video_sessions", "videos", "uploads"}
_ID_KEY = re.compile(r"(^|_)ids?$")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def is_credential_key(key: str) -> bool:
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key)).lower()
    parts = set(re.split(r"[^a-z0-9]+", words))
    squashed = re.sub(r"[^a-z0-9]", "", words)
    return (any(mark in squashed for mark in _CREDENTIAL) or bool(parts & _CREDENTIAL_WORDS)
            or squashed.endswith(("key", "auth")))


def _is_explicit(key: str) -> bool:
    return key.lower() in _SHOWN


def _is_id_key(key: str) -> bool:
    return bool(_ID_KEY.search(re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()))


def _is_shown_key(key: str) -> bool:
    # An explicit public field first (`video_sessions` lists upload ids); an id key only when it is not a credential
    # (`session_id`, `nonce_id`).
    return _is_explicit(key) or (_is_id_key(key) and not is_credential_key(key))


def safe_url(value: str) -> str:
    """The link without user info, query string and fragment."""
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return MASK
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _value(value: Any, id_map: bool = False) -> Any:
    """`id_map`: the value sits under an id key (`video_post_ids`), so its keys are ids, not field names."""
    if isinstance(value, str):
        return safe_url(value) if _SCHEME.match(value) else value
    if isinstance(value, dict):
        # The same deny-by-default rule at every depth: a nested key is shown only when it names an id, a link or a
        # stage; anything else is left out (review round 2: nested fields under other names leaked).
        out = {}
        for k, v in value.items():
            key = str(k)
            if _is_explicit(key) or (id_map and not is_credential_key(key)):
                out[key] = _value(v, id_map or _is_id_key(key))
            elif is_credential_key(key):
                out[key] = MASK
            elif _is_shown_key(key):
                out[key] = _value(v, _is_id_key(key))
        return out
    if isinstance(value, (list, tuple)):
        return [_value(item, id_map) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return MASK


def safe_receipt(external_ids: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """(fields to print, number of top-level fields left out)."""
    shown: dict[str, Any] = {}
    hidden = 0
    for key, value in external_ids.items():
        if _is_explicit(key):
            shown[key] = _value(value)
        elif is_credential_key(key):
            shown[key] = MASK
        elif _is_shown_key(key):
            shown[key] = _value(value, _is_id_key(key))
        else:
            hidden += 1
    return shown, hidden
