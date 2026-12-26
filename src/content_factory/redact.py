"""What a stored reason or a message to a person must not carry: a URL (a media URL can hold a key) and a bot token."""
import re

_PRIVATE = re.compile(r"https?://\S+|\d+:[A-Za-z0-9_-]{20,}", re.IGNORECASE)


def redact(text: str) -> str:
    return _PRIVATE.sub("***", text)
