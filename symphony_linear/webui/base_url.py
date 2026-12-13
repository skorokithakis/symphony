"""The absolute base URL a response can name this daemon by.

Two features need one: the settings page's Agent API rows, and the one-time
upload URLs the API mints.  It lives in its own module so both call the same
rule rather than keeping two copies that could drift apart on a proxied
deployment.
"""

from __future__ import annotations

from symphony_linear.webui.http_types import Request


def base_url(request: Request) -> str:
    """The absolute base URL for *request*'s daemon.

    ``webui.public_url`` is the operator's own answer, so it wins.  Otherwise
    the address is built from ``Host`` and ``X-Forwarded-Proto``, the headers
    the same-origin check already reads: the daemon usually sits behind a
    TLS-terminating proxy, and it is reachable at whatever address that proxy
    published.  A request carrying no Host (HTTP/1.0 without one) leaves the
    result relative, which is still a working address on this host.
    """
    webui = request.app.config.webui
    public_url = (webui.public_url or "").strip() if webui is not None else ""
    if public_url:
        # Without this, a configured "https://example.com/" would produce
        # "https://example.com//api/v1".
        return public_url.rstrip("/")
    scheme = "https" if _forwarded_https(request) else "http"
    host = request.headers.get("host", "").strip()
    return f"{scheme}://{host}" if host else ""


def _forwarded_https(request: Request) -> bool:
    """Whether a forwarding proxy says the request came in over TLS.

    The same-origin check treats any ``https`` value in the header as TLS, and
    a proxy may append its own value to the client's, so every comma-separated
    token counts.
    """
    values = request.headers.get("x-forwarded-proto", "")
    return any(value.strip().lower() == "https" for value in values.split(","))
