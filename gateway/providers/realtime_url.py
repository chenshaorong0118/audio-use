"""Shared URL and transport safeguards for authenticated voice WebSockets."""

import inspect
import logging
import os
import re
import unicodedata
from urllib.parse import unquote, unquote_plus, urlencode, urlsplit

import websockets
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import InvalidHandshake, InvalidStatus

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def has_control_characters(value: str) -> bool:
    return any(unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in value)


def resolve_realtime_url(override: str | None, url_env: str, base_env: str, default: str,
                         http_path: str) -> str:
    value = (os.getenv(url_env) or os.getenv(base_env) or default) if override is None else (override or default)
    if has_control_characters(unquote(value)) or any(c.isspace() for c in value) or "\\" in value:
        raise ValueError("Realtime URL contains whitespace, control characters or a backslash")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("Realtime URL has an invalid host or port") from None
    if parts.scheme not in {"http", "https", "ws", "wss"}:
        raise ValueError("Realtime URL must use HTTPS or WSS (HTTP or WS is allowed on loopback)")
    if not host or "%" in parts.netloc or port == 0 or parts.netloc.endswith(":"):
        raise ValueError("Realtime URL requires a valid host and port")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Realtime URL must not contain embedded credentials")
    if ":" in host and not re.fullmatch(r"\[[0-9a-f:.]+\](?::[0-9]+)?", parts.netloc.lower()):
        raise ValueError("Realtime URL has an invalid IPv6 authority")
    if "#" in value:
        raise ValueError("Realtime URL must not contain a fragment")
    if parts.scheme in {"ws", "http"} and host not in LOOPBACK_HOSTS:
        raise ValueError("Unencrypted realtime URLs are allowed only on loopback")
    path = parts.path
    if parts.scheme in {"http", "https"}:
        path = path.rstrip("/")
        if not path.endswith(http_path):
            suffix = "/realtime" if http_path == "/v1/realtime" and path.endswith("/v1") else http_path
            path += suffix
    return parts._replace(scheme="wss" if parts.scheme in {"https", "wss"} else "ws", path=path).geturl()


def with_query_parameter(url: str, name: str, value: str) -> str:
    parts = urlsplit(url)
    query = [item for item in parts.query.split("&")
             if item and unquote_plus(item.partition("=")[0]) != name]
    return parts._replace(query="&".join([*query, urlencode({name: value})])).geturl()


class RealtimeConnection(ClientConnection):
    async def handshake(self, *args, **kwargs):
        try:
            await super().handshake(*args, **kwargs)
        except InvalidStatus as exc:
            # A redirect could forward a Bearer header or a query key to a different server.
            if 300 <= exc.response.status_code < 400:
                raise InvalidHandshake("Realtime server returned a redirect") from None
            raise


# WebSocket wire debug logs contain request headers and the Gemini query key.
_wire_logger = logging.Logger("callstick.realtime.wire")
_wire_logger.addHandler(logging.NullHandler())
_wire_logger.propagate = False
CONNECT_OPTIONS = {"create_connection": RealtimeConnection, "logger": _wire_logger}
if "proxy" in inspect.signature(websockets.connect).parameters:
    CONNECT_OPTIONS["proxy"] = None


class ProbeError(RuntimeError):
    """A setup failure classified without retaining the server's error text."""

    def __init__(self, payload):
        error = payload if isinstance(payload, dict) else {}
        indicators = [error.get(field) for field in ("code", "status", "type")]
        details = error.get("details")
        if isinstance(details, list):
            indicators.extend(item.get("reason") for item in details if isinstance(item, dict))
        auth_errors = (401, 403, "UNAUTHENTICATED", "PERMISSION_DENIED", "API_KEY_INVALID",
                       "invalid_api_key", "authentication_error", "invalid_authentication")
        self.code = "auth_failed" if any(value in auth_errors for value in indicators) else "protocol_error"
        super().__init__(self.code)
