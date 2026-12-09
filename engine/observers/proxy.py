"""Proxy observer: records outbound calls made by the app under test.

Runs a lightweight reverse-proxy HTTP server for one manifest outbound
service. Each incoming request is recorded as an OutboundCall and answered
with the mock response configured for that method/path in the manifest —
the app under test never reaches the real third-party service.

Recording and matching are kept separate from the socket server: record()
and diff() are plain methods over OutboundCall data, so they can be tested
without binding a port. The server itself (start/stop) exists for real runs
only.

Calls are paired between base and target by the identity-aware matcher
(engine/matching.py), never by position or literal equality: each call is an
item grouped by service and endpoint (ids in the path become {id}), compared
by its path segments, query and body. A call carrying the run's own new ids
is the same call; a call made differently is one changed call naming the
paths that differ.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterable
from urllib.parse import urlsplit

import structlog
from pydantic import BaseModel, Field

from engine.identity import UUID_RE, Identity, Noise, excused, record_kinds
from engine.manifest import MockResponse, NormalizeConfig, OutboundService
from engine.matching import Item, changed_paths, match_items, noise_candidates, part_noise, star

log = structlog.get_logger(__name__)


class ProxyObserverError(Exception):
    """Raised when the proxy can't be started or a mock response can't be resolved."""


class OutboundCall(BaseModel):
    """A single outbound request recorded by the proxy."""

    method: str
    path: str
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None


class OutboundCallChange(BaseModel):
    """The same call, made differently by each version."""

    base: OutboundCall
    target: OutboundCall
    # "<METHOD> <path template>", ids in the path shown as {id}.
    endpoint: str
    # Relative to the part that changed: "body.amount", "path[2]", "query.page".
    changed_paths: list[str]


class OutboundCallDiff(BaseModel):
    """Recorded outbound calls, partitioned by whether both versions made them, and how."""

    # Calls both versions made, with nothing reportable changed (base's side).
    in_both: list[OutboundCall] = Field(default_factory=list)
    changed: list[OutboundCallChange] = Field(default_factory=list)
    only_in_base: list[OutboundCall] = Field(default_factory=list)
    only_in_target: list[OutboundCall] = Field(default_factory=list)
    # Paired calls (counted in in_both) whose every change was measured noise.
    suppressed: int = 0
    # Set when matching gave up its bounded search: some of these differences
    # may not be real.
    matching_exhausted: bool = False
    # Endpoint groups whose calls ended unpaired on both sides: group ->
    # (base count, target count). Those calls may be one call seen twice.
    unpaired: dict[str, tuple[int, int]] = Field(default_factory=dict)


def _decode_body(raw_body: bytes) -> Any:
    if not raw_body:
        return None
    try:
        return json.loads(raw_body)
    except ValueError:
        return raw_body.decode("utf-8", errors="replace")


def endpoint_of(call: OutboundCall) -> str:
    """"<METHOD> <path template>": the path without its query, UUID segments as {id}."""
    path = call.path.partition("?")[0]
    segments = [s for s in path.split("/") if s]
    return f"{call.method.upper()} /" + "/".join("{id}" if UUID_RE.match(s) else s for s in segments)


def call_items(
    calls: list[OutboundCall], service: str, noise: dict[str, Iterable[str]] | None = None
) -> list[Item]:
    """The outbound adapter: each call is one item, grouped by service and endpoint.

    Calls to different services never pair. A call's parts are its path
    segments, its query and its body, each compared with paths relative to
    the part, so ignore_fields written for a body apply to the request body.
    """
    items: list[Item] = []
    for call in calls:
        path, _, query = call.path.partition("?")
        segments = [s for s in path.split("/") if s]
        group = f"{service} {endpoint_of(call)}"
        items.append(Item(group=group,
                          parts=[("path", segments),
                                 ("query", dict(urllib.parse.parse_qsl(query, keep_blank_values=True))),
                                 ("body", call.body)],
                          compared=["path", "query", "body"],
                          payload=call,
                          noise=part_noise((noise or {}).get(group, ()), ("path", "query", "body"))))
    return items


def call_noise_candidates(runs: list[list[OutboundCall]], service: str, i: Identity) -> dict[str, frozenset[str]]:
    """Per endpoint group, calibration's noise candidates over one version's runs (matching.noise_candidates)."""
    per_group: dict[str, list[list[Any]]] = {}
    for n, run in enumerate(runs):
        for item in call_items(run, service):
            per_group.setdefault(item.group, [[] for _ in runs])[n].append(dict(item.parts))
    out = {group: noise_candidates(values, i) for group, values in per_group.items()}
    return {group: paths for group, paths in out.items() if paths}


def unstable_call_paths(
    runs: list[list[OutboundCall]],
    config: NormalizeConfig,
    *,
    service: str,
    fixed: Iterable[str] = frozenset(),
    flags: dict[str, bool] | None = None,
    unpaired: set[str] | None = None,
) -> dict[str, Noise]:
    """Outbound calibration: per endpoint group, the paths (star form) that varied across identical runs.

    Each group's paths are a Noise carrying the kinds of value this version
    showed at them where they varied. flags["exhausted"] is set when a match
    gave up its bounded search.
    """
    flags = {} if flags is None else flags
    # The pairing pre-pass: calls pair without the paths whose values are not
    # the same multiset in every run; only paired calls' differences count.
    candidates = call_noise_candidates(runs, service, Identity(config, fixed))
    result: dict[str, dict[str, set[str]]] = {}
    for later in runs[1:]:
        i = Identity(config, fixed)
        m = match_items(call_items(runs[0], service, candidates), call_items(later, service, candidates), i)
        flags["exhausted"] = flags.get("exhausted", False) or m.exhausted
        if unpaired is not None:
            unpaired.update(m.unpaired)
        for b, t in m.pairs:
            kinds = result.setdefault(b.group, {})
            for p in changed_paths(b, t, i):
                record_kinds(kinds, star(p), p)
    return {g: Noise(k, [k]) for g, k in result.items() if k}


class ProxyObserver:
    """Records outbound calls to one manifest OutboundService and mocks its responses."""

    def __init__(self, service: OutboundService, host: str = "0.0.0.0", port: int = 0) -> None:
        self.service = service
        self.host = host
        self.port = port
        self.calls: list[OutboundCall] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        if self._server is None:
            raise ProxyObserverError("proxy has not been started")
        return self._server.server_address[:2]  # type: ignore[return-value]

    def start(self) -> None:
        """Bind and start the proxy server in a background thread."""
        if self._server is not None:
            raise ProxyObserverError(f"proxy for service {self.service.name!r} is already running")
        handler = _make_handler(self)
        self._server = ThreadingHTTPServer((self.host, self.port), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        log.info("proxy started", service=self.service.name, address=self._server.server_address)

    def stop(self) -> None:
        """Stop the proxy server. Safe to call more than once."""
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None
        log.info("proxy stopped", service=self.service.name)

    def record(self, method: str, path: str, headers: dict[str, str], body: Any) -> OutboundCall:
        call = OutboundCall(method=method.upper(), path=path, headers=headers, body=body)
        with self._lock:
            self.calls.append(call)
        return call

    def reset(self) -> None:
        """Forget every recorded call, so the next run's recording starts empty."""
        with self._lock:
            self.calls.clear()

    def mock_response_for(self, method: str, path: str) -> MockResponse:
        """Look up the manifest-configured mock response for a method/path.

        Query strings are stripped before matching, since mock_responses
        keys in the manifest are bare paths.
        """
        path_only = urlsplit(path).path
        key = f"{method.upper()} {path_only}"
        mock = self.service.mock_responses.get(key)
        if mock is None:
            raise ProxyObserverError(f"no mock_response configured for {key!r} on service {self.service.name!r}")
        return mock

    @staticmethod
    def diff(
        base_calls: list[OutboundCall],
        target_calls: list[OutboundCall],
        config: NormalizeConfig,
        *,
        service: str,
        fixed: Iterable[str] = frozenset(),
        unstable: dict[str, Noise] | None = None,
    ) -> OutboundCallDiff:
        """Compare the calls one service received from a base run and a target run.

        Pure function over already-recorded calls. Calls pair without trusting
        order or generated ids; the service is one identity scope. A paired
        call whose path, query or body differs is a change naming the paths
        that differ, after setting aside the paths calibration measured as
        unstable for its endpoint (unstable, keyed by the call's group,
        "<service> <METHOD> <path template>"), when the change is of a kind
        calibration observed there. Headers are not compared.

        Calls pair without their endpoint's unstable paths, so two calls that
        differ only in measured noise are the same call. An endpoint whose
        calls end unpaired on both sides is named in unpaired.
        """
        identity = Identity(config, fixed)
        m = match_items(call_items(base_calls, service, unstable), call_items(target_calls, service, unstable), identity)
        result = OutboundCallDiff(
            only_in_base=[item.payload for item in m.left_b],
            only_in_target=[item.payload for item in m.left_t],
            matching_exhausted=m.exhausted,
            unpaired=m.unpaired,
        )
        for b, t in m.pairs:
            noise = (unstable or {}).get(b.group, Noise())
            changed = changed_paths(b, t, identity)
            paths = [str(p) for p in changed if not excused(noise, star(p), p)]
            if not paths:
                result.in_both.append(b.payload)
                result.suppressed += bool(changed)
                continue
            result.changed.append(
                OutboundCallChange(base=b.payload, target=t.payload, endpoint=endpoint_of(b.payload), changed_paths=paths)
            )
        return result


def _make_handler(observer: ProxyObserver) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            log.debug("proxy request", message=format % args)

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(length) if length else b""
            body = _decode_body(raw_body)
            headers = dict(self.headers.items())

            observer.record(self.command, self.path, headers, body)

            try:
                mock = observer.mock_response_for(self.command, self.path)
            except ProxyObserverError as exc:
                payload = str(exc).encode("utf-8")
                self.send_response(502)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            payload = json.dumps(mock.body).encode("utf-8")
            self.send_response(mock.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = _handle
        do_POST = _handle
        do_PUT = _handle
        do_PATCH = _handle
        do_DELETE = _handle

    return _Handler
