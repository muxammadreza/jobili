from __future__ import annotations


class HttpTransportError(RuntimeError):
    """Base error for shared HTTP transport failures."""


class HttpConnectError(HttpTransportError):
    pass


class HttpTimeoutError(HttpTransportError):
    pass


class HttpResponseTooLarge(HttpTransportError):
    pass
