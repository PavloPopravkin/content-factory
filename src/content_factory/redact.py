"""What a stored reason or a message to a person must not carry: a URL (a media URL can hold a key) and a bot token."""
from collections.abc import Iterable
import re

PRIVATE = r"https?://\S+|\d+:[A-Za-z0-9_-]{20,}"


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """`text` with every URL, every bot token and every one of `secrets` masked. A secret goes with the word it is in:
    what follows a known URL may be its query."""
    exact = [re.escape(secret) + r"\S*" for secret in sorted(secrets, key=len, reverse=True) if secret]
    return re.sub("|".join([*exact, PRIVATE]), "***", text, flags=re.IGNORECASE)
