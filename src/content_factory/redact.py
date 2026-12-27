"""What a stored reason or a message to a person must not carry: a URL (a media URL can hold a key) and a bot token."""
from collections.abc import Iterable
import re

PRIVATE = r"https?://|\d+:[A-Za-z0-9_-]{20,}"


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """`text` up to its first URL, bot token or one of `secrets`; the rest is "***". A URL that a provider quotes can hold
    spaces and can be changed, so nothing in the text says where it ends."""
    found = re.search("|".join([*map(re.escape, filter(None, secrets)), PRIVATE]), text, flags=re.IGNORECASE)
    return text[:found.start()] + "***" if found else text
