"""Build a short-lived navigation map from pages Chexsa actually sees."""

import re
from urllib.parse import urlsplit


def page_key(url):
    """Accept simple web paths. Never store credentials, searches or fragments."""
    if not isinstance(url, str) or len(url) > 512 or not url.isascii():
        return None
    if any(char.isspace() or ord(char) < 32 for char in url) or any(c in url for c in "?#\\@"):
        return None
    try:
        address = urlsplit(url)
        if address.scheme not in ("https", "http") or not address.hostname or address.port == 0:
            return None
        if not re.fullmatch(r"/(?:[a-zA-Z0-9_-]{1,48}(?:/[a-zA-Z0-9_-]{1,48}){0,9}/?)?", address.path or "/"):
            return None
        if "//" in address.path:
            return None
        return address.scheme + "://" + address.netloc.lower() + (address.path or "/")
    except ValueError:
        return None


def same_site(source, destination):
    """A change of protocol, host, or port means a different map."""
    return bool(
        page_key(source) and page_key(destination)
        and urlsplit(source).netloc.lower() == urlsplit(destination).netloc.lower()
        and urlsplit(source).scheme == urlsplit(destination).scheme
    )
