"""
Request context, access line and crash logging (logging plan B1, B3, B5).

A pure ASGI middleware (not @app.middleware("http")): the endpoint runs in the same
task, so fields it binds (user_id, report_id) are visible to the access line, and no
extra task or body copy is made per request.

Per HTTP request it:
  1. takes the caller's X-Request-ID if it is safe (D5: 1-64 of [A-Za-z0-9._-]),
     else makes a new one; stores it in request.state.request_id and the log context;
  2. adds X-Request-ID to every reply, 500s included;
  3. logs an unhandled error once, as JSON with the traceback, and answers the same
     500 "Internal Server Error" text Starlette sends (D4: body unchanged);
  4. writes one "app.access" line: method, route TEMPLATE (never the raw path or the
     query string: /v1/auth/user/{email_id} and ?token= carry personal data, D3),
     status, duration and client IP. A 200 from /health is skipped; >= 10 s is a WARNING.
"""
import logging
import re
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse

from middleware.logging_config import reset_log_context, start_log_context

REQUEST_ID_HEADER = "X-Request-ID"
SLOW_REQUEST_MS = 10_000  # D15: reviewed after two weeks of real durations
_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_QUIET_200_PATHS = {"/health"}

access_logger = logging.getLogger("app.access")
error_logger = logging.getLogger("app.error")


def incoming_request_id(scope) -> str:
    """The caller's X-Request-ID when it is safe to log, else ""."""
    for name, value in scope.get("headers") or []:
        if name == b"x-request-id":
            try:
                candidate = value.decode("ascii")
            except UnicodeDecodeError:
                return ""
            return candidate if _SAFE_REQUEST_ID.fullmatch(candidate) else ""
    return ""


def route_template(scope) -> str:
    """The request path with each path parameter put back as {name}; never a raw value.

    Built from scope["path"] + scope["path_params"] (a stable Starlette contract), not
    from FastAPI's route object, whose .path lacks the include_router prefix in some
    versions. /v1/auth/user/a@b.org -> /v1/auth/user/{email_id}. No route matched ->
    "unmatched". A value that can't be located -> the route's own (prefix-less) template.
    """
    route = scope.get("route")
    if route is None:
        return "unmatched"
    fallback = getattr(route, "path", None) or "unmatched"
    segments = (scope.get("path") or "").split("/")
    taken = set()
    params = scope.get("path_params") or {}
    for name, value in sorted(params.items(), key=lambda kv: -len(str(kv[1]))):
        parts = str(value).split("/")  # a {name:path} value may span segments
        width = len(parts)
        for start in range(len(segments) - width, 0, -1):  # params usually sit at the end
            span = range(start, start + width)
            if segments[start:start + width] == parts and not taken.intersection(span):
                segments[start:start + width] = ["{" + name + "}"] + [None] * (width - 1)
                taken.update(span)
                break
        else:
            return fallback
    return "/".join(seg for seg in segments if seg is not None)


class RequestContextMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = incoming_request_id(scope) or uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        token = start_log_context(request_id=request_id)
        started = time.perf_counter()
        reply = {"status": None, "started": False}

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                reply["status"] = message["status"]
                reply["started"] = True
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            error_logger.exception(
                "Unhandled error in %s %s", scope.get("method", ""), route_template(scope),
                extra={"route": route_template(scope)},
            )
            if reply["started"]:
                raise
            await PlainTextResponse(
                "Internal Server Error", status_code=500,
                headers={REQUEST_ID_HEADER: request_id},
            )(scope, receive, send)
            reply["status"] = 500
        finally:
            try:
                self._log_access(scope, reply["status"], started)
            finally:
                reset_log_context(token)

    @staticmethod
    def _log_access(scope, status, started) -> None:
        path = scope.get("path", "")
        if status == 200 and path in _QUIET_200_PATHS:
            return
        duration_ms = int((time.perf_counter() - started) * 1000)
        method = scope.get("method", "")
        route = route_template(scope)
        client = scope.get("client")
        level = logging.WARNING if duration_ms >= SLOW_REQUEST_MS else logging.INFO
        access_logger.log(
            level,
            "%s %s %s %d ms%s", method, route, status, duration_ms,
            " (slow request)" if level == logging.WARNING else "",
            extra={
                "method": method,
                "route": route,
                "status": status,
                "duration_ms": duration_ms,
                "client_ip": client[0] if client else None,  # D14
            },
        )
