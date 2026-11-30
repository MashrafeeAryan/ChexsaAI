"""Read approved websites in Chexsa's own browser profile."""

from urllib.parse import urlsplit


def source_origin(url):
    """Return the site a check may read, such as ('https', 'example.test', 443)."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("Give a full http or https page URL.")
    if any(char.isspace() or ord(char) < 32 for char in url) or "\\" in url:
        raise ValueError("Give a full http or https page URL.")
    try:
        address = urlsplit(url)
        port = address.port
        host = address.hostname
    except ValueError:
        raise ValueError("Give a valid website address.") from None
    if (
        address.scheme not in ("http", "https")
        or not host or address.username is not None or address.password is not None
        or port == 0
    ):
        raise ValueError("Give a web page URL without embedded credentials.")
    return address.scheme, host.casefold(), port or (443 if address.scheme == "https" else 80)
