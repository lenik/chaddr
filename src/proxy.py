"""HTTP/SOCKS proxy configuration for API and CLI calls."""

from __future__ import annotations

import os
import sys
from typing import Any
from urllib.parse import urlparse


_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)

PROXY_MODE_AUTO = "auto"
PROXY_MODE_ALWAYS = "always"
PROXY_MODES = frozenset({PROXY_MODE_AUTO, PROXY_MODE_ALWAYS})

# Host suffixes that typically need a proxy in mainland China (auto mode).
BLOCKED_HOST_SUFFIXES: tuple[str, ...] = (
    "google.com",
    "googleapis.com",
    "googleusercontent.com",
    "gstatic.com",
    "ggpht.com",
    "gmail.com",
    "googlemail.com",
    "youtube.com",
    "ytimg.com",
    "googlevideo.com",
    "youtu.be",
    "blogger.com",
    "blogspot.com",
    "chrome.com",
    "chromium.org",
    "android.com",
    "withgoogle.com",
    "googleblog.com",
    "googleadservices.com",
    "doubleclick.net",
    "twitter.com",
    "x.com",
    "twimg.com",
    "t.co",
    "facebook.com",
    "fbcdn.net",
    "instagram.com",
    "cdninstagram.com",
    "whatsapp.com",
)


def ensure_boto_importable() -> None:
    """Avoid botocore crashing when pyOpenSSL is incompatible with cryptography.

    botocore imports ``urllib3.contrib.pyopenssl`` only to grab the original
    ``SSLContext``; that import loads OpenSSL.  Newer cryptography (e.g. 46+)
    dropped ``GEN_EMAIL`` from the OpenSSL bindings, which breaks older
    pyOpenSSL with ``AttributeError`` (not ``ImportError``), so botocore's
    fallback never runs.  Stub the module so botocore uses stdlib SSL.
    """
    if "urllib3.contrib.pyopenssl" in sys.modules:
        return
    try:
        import OpenSSL  # noqa: F401
    except ImportError:
        return
    except AttributeError:
        pass
    else:
        return

    import urllib3.contrib  # noqa: F401

    # type(sys) is the module type; avoid "import types" (shadowed by src/types).
    sys.modules["urllib3.contrib.pyopenssl"] = type(sys)("urllib3.contrib.pyopenssl")


def normalize_proxy_mode(mode: str | None) -> str:
    text = (mode or PROXY_MODE_AUTO).strip().lower()
    if text in PROXY_MODES:
        return text
    return PROXY_MODE_AUTO


def _normalize_proxy_url(url: str) -> str:
    parsed = urlparse(url)
    scheme = parsed.scheme or "http"
    if scheme == "socks":
        return f"socks5h://{parsed.netloc}{parsed.path}"
    return url


def host_from_url(url: str | None) -> str | None:
    if not url:
        return None
    host = urlparse(url).hostname
    return host.lower() if host else None


def host_needs_proxy(host: str | None, mode: str | None = PROXY_MODE_AUTO) -> bool:
    """Whether *host* should use the configured proxy under *mode*."""
    normalized = normalize_proxy_mode(mode)
    if normalized == PROXY_MODE_ALWAYS:
        return True
    if not host:
        return False
    name = host.lower().rstrip(".")
    for suffix in BLOCKED_HOST_SUFFIXES:
        if name == suffix or name.endswith("." + suffix):
            return True
    return False


def apply_proxy_env(
    proxy: str | None,
    mode: str | None = PROXY_MODE_AUTO,
) -> dict[str, str | None]:
    """Apply proxy to process env when mode is always; return previous values.

    Auto mode leaves the environment alone so domestic APIs (Aliyun, etc.)
    are not forced through the proxy; callers must use :func:`requests_proxies`
    / :func:`boto_config` with a destination host instead.
    """
    backup = {key: os.environ.get(key) for key in _PROXY_ENV_KEYS}
    if not proxy or normalize_proxy_mode(mode) != PROXY_MODE_ALWAYS:
        return backup

    proxy_url = _normalize_proxy_url(proxy)
    for key in _PROXY_ENV_KEYS:
        os.environ[key] = proxy_url
    return backup


def restore_proxy_env(backup: dict[str, str | None]) -> None:
    for key, value in backup.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def log_proxy_hint(proxy: str | None, mode: str | None = PROXY_MODE_AUTO) -> str:
    if proxy:
        return f"Proxy: {proxy} (mode={normalize_proxy_mode(mode)})"
    return "Proxy: (none)"


def requests_proxies(
    proxy: str | None,
    mode: str | None = PROXY_MODE_AUTO,
    *,
    url: str | None = None,
    host: str | None = None,
) -> dict[str, str] | None:
    """Return requests proxies dict when the destination needs a proxy."""
    if not proxy:
        return None
    target = (host or host_from_url(url) or "").lower() or None
    if not host_needs_proxy(target, mode):
        return None
    proxy_url = _normalize_proxy_url(proxy)
    return {"http": proxy_url, "https": proxy_url}


def boto_config(
    proxy: str | None,
    mode: str | None = PROXY_MODE_AUTO,
    *,
    host: str | None = "ec2.amazonaws.com",
) -> Any | None:
    """botocore Config with proxies when the AWS endpoint needs a proxy."""
    if not proxy or not host_needs_proxy(host, mode):
        return None
    ensure_boto_importable()
    try:
        from botocore.config import Config
    except ImportError:
        return None

    proxy_url = _normalize_proxy_url(proxy)
    return Config(proxies={"http": proxy_url, "https": proxy_url})
