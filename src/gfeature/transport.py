from __future__ import annotations

from http.client import HTTPException
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode
from dataclasses import dataclass
from typing import Any, BinaryIO, cast

from opentelemetry.propagate import inject

from .config import Config
from .jsonutil import dumps, loads
from .version import VERSION


@dataclass
class Response:
    status: int
    headers: Any
    body: bytes


class Transport:
    def __init__(self, config: Config):
        self._config = config
        self._opener = _without_redirects(config.http_opener)

    def request_json(
        self,
        method: str,
        url: str,
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        *,
        snapshot: bool = False,
    ) -> Response:
        payload = None
        if body is not None:
            payload = dumps(body)
            if len(payload) > self._config.max_payload_bytes:
                raise ValueError(
                    f"request exceeds {self._config.max_payload_bytes} bytes"
                )
        headers = self.headers(extra_headers)
        if payload is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._url(url), data=payload, headers=headers, method=method
        )
        deadline = time.monotonic() + self._config.timeout
        try:
            with self._opener.open(request, timeout=self._config.timeout) as response:
                return Response(
                    status=response.status,
                    headers=response.headers,
                    body=self._response_body(response, response.status, snapshot, deadline),
                )
        except urllib.error.HTTPError as error:
            try:
                return Response(
                    status=error.code,
                    headers=error.headers,
                    body=self._response_body(error, error.code, snapshot, deadline),
                )
            finally:
                error.close()

    def _response_body(self, stream: Any, status: int, snapshot: bool, deadline: float | None = None) -> bytes:
        if not snapshot or status == 200:
            return _bounded_read(stream, self._config.max_payload_bytes, deadline)
        if status == 404:
            try:
                return _bounded_read(stream, min(4096, self._config.max_payload_bytes), deadline)
            except (OSError, ValueError, HTTPException):
                # Keep the authoritative status even if empty-view metadata is unreadable.
                pass
        return b""

    def open_stream(
        self, url: str, extra_headers: dict[str, str] | None = None
    ) -> BinaryIO:
        request = urllib.request.Request(
            self._url(url), headers=self.headers(extra_headers), method="GET"
        )
        try:
            response = self._opener.open(request, timeout=self._config.timeout)
        except urllib.error.HTTPError as error:
            error.close()
            raise
        try:
            status = getattr(response, "status", 200)
            if status < 200 or status >= 300:
                raise RuntimeError(f"SSE endpoint returned HTTP {status}")
            _set_stream_read_timeout(response, max(self._config.timeout, 60.0))
        except Exception:
            response.close()
            raise
        return cast(BinaryIO, response)

    def _url(self, url: str) -> str:
        if not self._config.client_token:
            return url
        query = {}
        if self._config.project:
            query["project"] = self._config.project
        query.update(environment=self._config.environment, to_headless="true")
        return url + "?" + urlencode(query)

    def headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": f"gfeature-python/{VERSION}",
        }
        token = self._config.token_source() if self._config.token_source else (self._config.client_token or self._config.api_key)
        if token:
            if "\r" in token or "\n" in token:
                raise ValueError("authorization token contains a newline")
            headers["X-Token"] = token
        if extra:
            headers.update(extra)
        if not self._config.telemetry.disabled:
            inject(headers)
        return headers


def parse_json(response: Response) -> dict[str, Any]:
    try:
        parsed = loads(response.body)
    except (UnicodeDecodeError, ValueError) as error:
        raise ValueError("response is not valid JSON") from error
    if not isinstance(parsed, dict):
        raise ValueError("response must be a JSON object")
    return parsed


def _bounded_read(stream: Any, limit: int, deadline: float | None = None) -> bytes:
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining > 0:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("response deadline exceeded")
            _set_stream_read_timeout(stream, left)
        chunk = cast(bytes, stream.read(min(remaining, 65536)))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > limit:
        raise ValueError(f"response exceeds {limit} bytes")
    return data


def _set_stream_read_timeout(response: Any, timeout: float) -> None:
    fp = getattr(response, "fp", None)
    raw = getattr(fp, "raw", None)
    socket = getattr(raw, "_sock", None)
    if socket is not None:
        socket.settimeout(timeout)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _without_redirects(opener: urllib.request.OpenerDirector | None) -> urllib.request.OpenerDirector:
    if opener is None:
        return urllib.request.build_opener(_NoRedirectHandler())
    opener_handlers = cast(
        list[urllib.request.BaseHandler], getattr(opener, "handlers", [])
    )
    handlers = [
        handler
        for handler in opener_handlers
        if not isinstance(handler, urllib.request.HTTPRedirectHandler)
    ]
    return urllib.request.build_opener(*handlers, _NoRedirectHandler())
