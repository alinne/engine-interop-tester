"""Contract-backed, consumer-only client for the Google Drive diagnostic flow.

The client deliberately owns no OAuth credentials or provider transport.  Engine
is the OAuth and connection authority; this module only calls the generated
Engine route table and keeps the short-lived state/identity bindings needed to
prevent a UI from mixing accounts or collections.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import errno
import ipaddress
import json
import math
import hashlib
import http.client
import os
import re
import select
import socket
import ssl
import subprocess
import sys
import threading
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Mapping


_MAX_RESPONSE_BYTES = 1024 * 1024
# Pin the reviewed auth.whoami path independently of the runtime projection.
# Only the generated operation supplies a request target. A route change requires review.
_WHOAMI_PATH_SHA256 = "6f6a8513949951b51b6ae9941d9afd971f657a3acb3553c32bd52bd4b335cb6d"
_MAX_VERIFIED_READ_BYTES = 64 * 1024 * 1024 * 1024
_VERIFIED_READ_CHUNK_BYTES = 64 * 1024
_VERIFIED_READ_DEADLINE_SECONDS = 600.0
_PROVIDER_ID = "google-drive"
_CONSUMER_HEADER = "X-Linnaeus-Consumer-Id"
_GRAPH_COMPLETED_STATUSES = frozenset(("completed", "succeeded"))
_GRAPH_FAILED_STATUSES = frozenset((
    "completedwithfailures", "failed", "cancelled", "canceled", "queuetimeout",
    "timedout", "lost", "superseded",
))
_GRAPH_ACTIVE_STATUSES = frozenset((
    "planned", "admitted", "queued", "starting", "running", "recovering",
    "waiting", "cancelling", "canceledpending",
))
_FRAME_MEDIA_TYPE = "application/vnd.verified-dicom-frame.v1+json"
_CATALOG_MEDIA_TYPE = "application/vnd.verified-dicom-catalog.v1+json"
_ACTIONS = (
    "readiness", "start", "status", "connections", "collections", "assets",
    # These are optional until the corresponding committed Engine route is
    # projected.  Keeping the action names here lets the diagnostic UI remain
    # useful across Engine contract revisions without inventing a fallback
    # endpoint or silently using the legacy import path.
    "browse", "acquire", "inspect", "verifiedRead", "verify", "materialize", "dicomCatalog", "dicomFrame",
    "release", "delete", "revoke", "graph",
    "graphPrepareBrowse", "graphPrepareAcquire", "graphSubmitBrowse", "graphSubmitAcquire",
    "graphStatus", "graphWatch", "graphCancel",
)
_OPTIONAL_ACTIONS = frozenset(_ACTIONS) - frozenset(("readiness", "start", "status", "connections", "collections", "assets"))
_ACTION_ALIASES = {
    "access": ("verifiedRead", "inspect"),
    "release": ("release", "tombstone"),
}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_SAFE_STATUS_KEYS = {
    "providerId", "state", "status", "isSuccess", "reasonCodes", "expiresAtUtc", "httpStatus",
    "reconciliationRequired", "retryable",
}
_PUBLIC_GRAPH_ADMISSION_REASON_CODES = frozenset((
    "external_media_graph_execute_right_missing",
    "external_media_trust_unavailable",
    "external_media_clock_unavailable",
    "external_media_implementation_unavailable",
    "graph_execution_ticket_invalid_request",
    "graph_execution_ticket_authorization_denied",
    "graph_execution_ticket_evidence_author_unavailable",
    "graph_execution_ticket_plan_not_admitted",
    "external_media_admitted_invocation_conflict",
    "external_media_terminal_replay_unavailable",
    "external_media_reconciliation_required",
))
_PUBLIC_HTTP_TRANSPORT_REASON_CODES = frozenset((
    # These are the fixed codes emitted by the Engine cloud-operation and
    # retained-artifact ProblemDetails routes.  Keep this list exact: the
    # transport body may contain private details and is never projected.
    "cloud_external_media_access_denied",
    "cloud_external_media_operation_failed",
    "media_artifact_caller_unavailable",
))
# Only an explicit refusal of this selection or its access invalidates the
# local choice. A 502, a lost receipt or a timeout does not establish why.
_REJECTED_SELECTION_CODES = frozenset((
    "cloud_download_source_changed", "cloud_download_source_changed_since_selection",
    "cloud_retained_selection_invalid", "cloud_retained_selection_ineligible",
    "cloud_external_media_access_denied",
))
# Engine can include provider-specific detail alongside publication failures.
# Only fixed diagnostics may enter a browser ticket, even if text looks like a code.
_ACQUIRE_FAILURE_CODES = _PUBLIC_HTTP_TRANSPORT_REASON_CODES | _REJECTED_SELECTION_CODES | frozenset((
    "engine_http_error", "engine_response_invalid", "engine_unreachable", "capability_unavailable",
    "engine_request_timeout", "engine_request_interrupted", "connection_binding_changed",
    "cloud_download_checksum_mismatch", "cloud_download_checksum_unavailable", "cloud_download_invalid_checksum",
    "cloud_download_unsupported_checksum", "cloud_download_connection_changed", "cloud_download_connection_unavailable",
    "cloud_download_invalid_response", "cloud_download_metadata_ineligible", "cloud_download_metadata_invalid",
    "cloud_download_metadata_too_large", "cloud_download_metadata_unavailable", "cloud_download_not_verified",
    "cloud_download_provider_mismatch", "cloud_download_publication_not_validated",
    "cloud_drive_resource_key_invalid", "cloud_retained_actor_required",
    "cloud_retained_connection_unavailable", "cloud_retained_publisher_unavailable",
))
# Verify is a consumer-facing acknowledgement, but its reason is still an
# Engine-owned finite vocabulary.  Keep all outcomes emitted by
# MediaArtifactLifecycleService.VerifyAsync and the media-artifact-set
# visibility checks; never relay an arbitrary provider or proxy string.
_MEDIA_ARTIFACT_VERIFY_REASON_CODES = frozenset((
    "media_artifact_integrity_verified",
    "media_artifact_integrity_mismatch",
    "media_artifact_not_found",
    "media_artifact_invalid_state",
    "media_artifact_set_read_before_published",
    "media_artifact_set_operation_not_completed",
))


def _load_reply(data: bytes) -> Any:
    """Successes and refusals must have one interpretation, even in nested records."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    def finite(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError()
        return number

    return json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=finite, parse_float=finite)


def _project_http_error(data: bytes, status: int) -> dict[str, Any]:
    """Expose only bounded transport evidence and fixed public graph errors.

    Engine problem details can contain internal messages, identities, and
    extensions.  Only the numeric response status and the exact admission
    reason codes published by the external-media route may cross into this
    diagnostic UI.  The response body can never turn an HTTP failure into a
    success.
    """
    output: dict[str, Any] = {
        "isSuccess": False,
        "reasonCodes": ["engine_http_error"],
    }
    if type(status) is int and 400 <= status <= 599:
        output["httpStatus"] = status
    try:
        parsed = _load_reply(data)
    except (ValueError, RecursionError):
        return output
    if not isinstance(parsed, dict):
        return output
    # Graph admission problems use reasonCode; cloud route ProblemDetails use
    # errorCode.  Do not fall back between fields when a malformed or
    # conflicting field is present, so an injected alternate code cannot be
    # promoted.
    if "reasonCode" in parsed and "errorCode" in parsed:
        reason_code = None
    elif "reasonCode" in parsed:
        reason_code = parsed["reasonCode"]
    else:
        reason_code = parsed.get("errorCode")
    # A direct 403 can retire a selection. Only the published ProblemDetails
    # shape may carry that verdict. Check it before dropping private fields.
    if status == 403 and reason_code == "cloud_external_media_access_denied":
        if (type(parsed.get("status", status)) is not int or parsed.get("status", status) != status
                or parsed.keys() - {"type", "title", "detail", "status", "instance", "traceId", "errorCode"}):
            return output
    if type(reason_code) is str and (
        reason_code in _PUBLIC_GRAPH_ADMISSION_REASON_CODES
        or reason_code in _PUBLIC_HTTP_TRANSPORT_REASON_CODES
    ):
        output["reasonCodes"] = [reason_code]
        if reason_code == "external_media_reconciliation_required":
            # This route's recovery contract is fixed: callers must reconcile
            # before retrying, regardless of untrusted body extensions.
            output["reconciliationRequired"] = True
            output["retryable"] = False
    return output


class DriveClientError(ValueError):
    """A redacted client failure safe to show in a diagnostic UI."""


class VerifiedReadControl:
    """One read, one absolute deadline. Only byte counts are visible to observers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._deadline: float | None = None
        self._reason: str | None = None
        self._closed = False
        self._socket: socket.socket | None = None
        self._progress = (0, 0)

    @property
    def progress(self) -> tuple[int, int]:
        with self._lock:
            return self._progress

    def cancel(self) -> None:
        self._stop("engine_verified_read_cancelled")

    def _stop(self, reason: str) -> None:
        with self._lock:
            if self._closed or self._reason:
                return
            self._reason = reason
            if self._socket is not None:
                try:
                    # Interrupt a blocked read, including a partial header. Keep TLS
                    # state and final close on the request thread. Never retain a fd.
                    socket.socket.shutdown(self._socket, socket.SHUT_RDWR)
                except OSError:
                    pass

    def _begin(self, seconds: float) -> None:
        with self._lock:
            if self._deadline is not None:
                raise DriveClientError("engine_verified_read_control_used")
            self._deadline = time.monotonic() + seconds

    def _remaining(self) -> float:
        with self._lock:
            assert self._deadline is not None
            budget = self._deadline - time.monotonic()
            if self._reason or budget <= 0:
                self._reason = self._reason or "engine_verified_read_timeout"
                raise DriveClientError(self._reason)
            return budget

    def _limit_body(self, seconds: float) -> threading.Timer:
        """After inline execution, cap the response without extending the original deadline."""
        with self._lock:
            self._deadline = min(self._deadline, time.monotonic() + seconds)
        timer = threading.Timer(self._remaining(), self._stop, ("engine_verified_read_timeout",))
        timer.start()
        return timer

    def _attach(self, sock: socket.socket) -> threading.Timer:
        timer = threading.Timer(self._remaining(), self._stop, ("engine_verified_read_timeout",))
        with self._lock:
            if self._reason:
                raise DriveClientError(self._reason)
            self._socket = sock
        try:
            timer.start()
        except BaseException:
            with self._lock:
                self._socket = None
            raise
        return timer

    def _detach(self, timer: threading.Timer) -> None:
        with self._lock:
            self._socket = None
        timer.cancel()
        timer.join()

    def _record(self, count: int, total: int) -> None:
        with self._lock:
            if not self._reason:
                self._progress = (count, total)

    def _finish(self) -> str | None:
        with self._lock:
            self._closed = True
            if self._deadline is not None and time.monotonic() >= self._deadline:
                self._reason = self._reason or "engine_verified_read_timeout"
            return self._reason


# getaddrinfo cannot be interrupted on a Python thread. An isolated, single-purpose
# child resolves only the configured hostname. It has no access to Engine environment
# variables or inherited sockets, and emits at most 32 numeric stream addresses.
_RESOLVE_HOST = """
import json, socket, sys
host, port = json.load(sys.stdin)
addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
json.dump([[family, address] for family, _, _, _, address in addresses
           if family in (socket.AF_INET, socket.AF_INET6)][:32], sys.stdout)
"""


def _read_addresses(host, port, budget):
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and "%" not in host:
        return [(socket.AF_INET if ip.version == 4 else socket.AF_INET6, (host, port))]

    budget()
    payload = json.dumps([host, port]).encode("ascii")
    if len(payload) > 4096 or not sys.executable:
        raise OSError("invalid resolver input")
    env = {key: os.environ[key] for key in ("SystemRoot",) if key in os.environ}
    with subprocess.Popen([sys.executable, "-I", "-S", "-B", "-c", _RESOLVE_HOST],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env, close_fds=True) as child:
        try:
            while True:
                try:
                    data, _ = child.communicate(payload, timeout=min(0.05, budget()))
                    break
                except subprocess.TimeoutExpired:
                    # communicate retains the input and the partial read across timeouts.
                    payload = None
        finally:
            if child.poll() is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    # Exit can win the race. Still drain and join this same child.
                    pass
                child.communicate()
        if child.returncode or not data or len(data) > 8192:
            raise OSError("name lookup failed")
    try:
        return [(family, tuple(address)) for family, address in json.loads(data)]
    except (ValueError, TypeError) as exc:
        raise OSError("invalid resolver response") from exc


def _dial_read_socket(address, timeout, source_address, control):
    # DNS, all candidate addresses and the TLS handshake share one setup timeout.
    deadline = time.monotonic() + timeout

    def budget():
        seconds = min(control._remaining(), deadline - time.monotonic())
        if seconds <= 0:
            raise TimeoutError()
        return seconds

    for family, target in _read_addresses(*address, budget):
        budget()
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            if source_address:
                sock.bind(source_address)
            sock.setblocking(False)
            error = sock.connect_ex(target)
            if error in (errno.EINPROGRESS, errno.EALREADY, errno.EWOULDBLOCK, errno.EINTR):
                while True:
                    _, ready, failed = select.select([], [sock], [sock], min(0.05, budget()))
                    if ready or failed:
                        error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        break
            if error:
                raise OSError(error, "connect failed")
            sock.settimeout(budget())
            connected, sock = sock, None
            return connected
        except TimeoutError:
            raise
        except OSError:
            # Try the next address only before sending TLS or any HTTP bytes.
            continue
        finally:
            if sock is not None:
                sock.close()
    budget()
    raise OSError("connection failed")


def _connect_read(connection, control):
    if not callable(getattr(connection, "_create_connection", None)):
        raise OSError("cancellable connection setup unavailable")
    setup_socket = timer = None

    def create_connection(address, timeout, source_address=None):
        nonlocal setup_socket, timer
        raw = _dial_read_socket(address, timeout, source_address, control)
        try:
            # SSLContext.wrap_socket detaches the original socket before the handshake.
            # Retain a shutdown-only view until the standard library finishes wrapping it.
            setup_socket = raw.dup()
            timer = control._attach(setup_socket)
            return raw
        except BaseException:
            raw.close()
            raise

    # Scope the dialer to this request. http.client still owns SNI, CA and host validation.
    connection._create_connection = create_connection
    try:
        connection.connect()
    finally:
        if timer is not None:
            control._detach(timer)
        if setup_socket is not None:
            setup_socket.close()


@dataclass(frozen=True)
class Config:
    base_url: str
    bearer_token: str = field(repr=False)
    product_id: str
    environment_id: str
    tenant_id: str
    workspace_id: str
    consumer_id: str
    user_id: str | None = None
    team_id: str | None = None
    production_id: str | None = None
    certificate_sha256: str | None = None
    catalog_token: str | None = field(default=None, repr=False)
    frame_token: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Config":
        values = os.environ if environ is None else environ

        def required(name: str) -> str:
            value = values.get(name, "").strip()
            if not value:
                raise DriveClientError(f"missing_engine_configuration:{name}")
            return value

        return cls(
            base_url=required("ENGINE_BASE_URL"),
            bearer_token=(values.get("ENGINE_ACCESS_TOKEN", "").strip() or required("ENGINE_BEARER_TOKEN")),
            product_id=required("ENGINE_PRODUCT_ID"),
            environment_id=required("ENGINE_ENVIRONMENT_ID"),
            tenant_id=required("ENGINE_TENANT_ID"),
            workspace_id=required("ENGINE_WORKSPACE_ID"),
            consumer_id=required("ENGINE_CONSUMER_ID"),
            user_id=values.get("ENGINE_USER_ID", "").strip() or None,
            team_id=values.get("ENGINE_TEAM_ID", "").strip() or None,
            production_id=values.get("ENGINE_PRODUCTION_ID", "").strip() or None,
            certificate_sha256=values.get("ENGINE_CERTIFICATE_SHA256", "").strip() or None,
            catalog_token=values.get("ENGINE_DICOM_CATALOG_ACCESS_TOKEN"),
            frame_token=values.get("ENGINE_DICOM_FRAME_ACCESS_TOKEN"),
        )

    def __post_init__(self) -> None:
        parsed = urllib.parse.urlsplit(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise DriveClientError("invalid_engine_base_url")
        if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
            raise DriveClientError("invalid_engine_base_url")
        is_loopback = parsed.hostname.lower().strip("[]") in _LOCAL_HOSTS
        if parsed.scheme == "http" and not is_loopback:
            raise DriveClientError("remote_http_engine_base_forbidden")
        try:
            port = parsed.port
        except ValueError as exc:
            raise DriveClientError("invalid_engine_base_url") from exc
        if port is not None and not 1 <= port <= 65535:
            raise DriveClientError("invalid_engine_base_url")
        if self.certificate_sha256 is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", self.certificate_sha256):
            raise DriveClientError("invalid_engine_certificate_pin")
        if parsed.scheme == "https" and not is_loopback and self.certificate_sha256 is None:
            raise DriveClientError("engine_certificate_pin_required")
        if any(not value for value in (self.bearer_token, self.product_id, self.environment_id, self.tenant_id, self.workspace_id, self.consumer_id)):
            raise DriveClientError("invalid_engine_configuration")
        if not any((self.user_id, self.team_id, self.production_id)):
            raise DriveClientError("owner_scope_required")
        if self.catalog_token is not None or self.frame_token is not None:
            tokens = [self.bearer_token, self.catalog_token]
            if self.frame_token is not None:
                tokens.append(self.frame_token)
            if (self.catalog_token is None or parsed.scheme != "https" or not self.certificate_sha256
                    or any(not isinstance(t, str) or not re.fullmatch(r"[!-~]{1,8192}", t) for t in tokens)
                    or len(set(tokens)) != len(tokens)):
                raise DriveClientError("invalid_engine_reader_configuration")

    @property
    def owner_scope(self) -> dict[str, str]:
        result = {"tenantId": self.tenant_id, "workspaceId": self.workspace_id}
        for key, value in (("userId", self.user_id), ("teamId", self.team_id), ("productionId", self.production_id)):
            if value:
                result[key] = value
        return result


@dataclass(frozen=True)
class _CleanupReceipt:
    """Comparison only, never a readable source. Cleared with the owner view."""
    connection: str | None
    digest: str
    size: int
    revision: int
    state: str


@dataclass(frozen=True)
class _SourceReceipt:
    connection: str
    digest: str
    size: int
    # Terminal graph artifacts have a hash and length but no lifecycle revision.
    revision: int | None = None
    # Only the original publication can attest a revision at acquisition.
    # Pinning a later observation must never increase that level of proof.
    publication_revision: bool = False

    def matches(self, observation: Mapping[str, Any]) -> bool:
        return (self.digest == observation["contentSha256"]
                and self.size == observation["sizeBytes"]
                and (self.revision is None or str(self.revision) == observation["revision"]))


@dataclass
class _BrowseChain:
    """Only the next opaque cursor from the same listing may advance it."""
    graph: bool
    connection: str
    location: dict[str, Any]
    seen: set[str]
    cursor: str | None = None
    receipt: str | None = None

    def advance(self, result: Mapping[str, Any]) -> str | None:
        cursor = result.get("continuationToken", result.get("nextPageToken"))
        if (cursor is not None and (not isinstance(cursor, str) or not cursor.strip() or len(cursor) > 4096)
                or result.get("nextPageToken", cursor) != cursor
                or "hasMore" in result and result["hasMore"] is not bool(cursor)):
            return "engine_response_invalid"
        if cursor is not None:
            if cursor in self.seen:
                return "continuation_token_repeated"
            if len(self.seen) >= 128:
                return "continuation_history_limit"
            self.seen.add(cursor)
        self.cursor = cursor
        return None


class DriveClient:
    """Small consumer for projected Engine Drive routes.

    Optional actions are deliberately capability-gated by ``contracts.json``.
    The tester never synthesizes a route while the Engine source change is
    pending, and it never acquires content as a side effect of browsing.
    """

    def __init__(self, config: Config, contracts_path: str | os.PathLike[str] | None = None, timeout: float = 10.0) -> None:
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise DriveClientError("invalid_engine_timeout")
        self._config = config
        self._read_lock = threading.RLock()
        self._active_read: VerifiedReadControl | None = None
        # One read slot, but materialization and cleanup may overlap. Track
        # only live operations, never a permanent history of artifact IDs.
        self._active_iso: tuple[str, _SourceReceipt] | None = None
        self._artifact_cleanups: dict[object, tuple[int, str]] = {}
        self._artifact_checks: dict[object, tuple[int, str]] = {}
        self._requests: set[VerifiedReadControl] = set()
        self._inline_wait: VerifiedReadControl | None = None
        self._stopping = False
        self._inline_graph = False
        self._graph_sent = False
        self._binding_epoch = 0
        self.timeout = timeout
        self._contracts_path = Path(contracts_path) if contracts_path else Path(__file__).with_name("contracts.json")
        self._signin_epoch = 0
        self._callback_state: str | None = None
        self._state: str | None = None
        self._signed_in_id: str | None = None
        self._connection_ids: set[str] = set()
        self._collection_ids: dict[str, set[str]] = {}
        # Canonical navigation requires a browse selection, not a legacy list
        # identifier. None marks conflicting observations until the next refresh.
        self._browse_locations: dict[tuple[str, str], tuple[str, str | None] | None] = {}
        self._asset_ids: dict[str, set[str]] = {}
        self._selection_refs: dict[str, set[str]] = {}
        self._selection_epochs: dict[str, int] = {}
        self._artifact_ids: dict[str, set[str]] = {}
        # Tenant-scoped IDs have one meaning for the lifetime of this owner view.
        self._source_receipts: dict[str, _SourceReceipt] = {}
        # A repeated publication can confirm the same pin without checking the
        # bytes. Keep failed checks with the retained ID until a bound reread.
        self._iso_rechecks: set[str] = set()
        self._retired: dict[str, _CleanupReceipt] = {}
        # Only one completed retained read can qualify a graph source for
        # the diagnostic. A revision observed before a failed stream cannot.
        self._verified_graph_source: _SourceReceipt | None = None
        self._pending_receipts: dict[str, tuple[str, str]] = {}
        # A graph ticket is short-lived Engine state.  Keep the canonical
        # request and route binding together so a UI cannot mix an invocation
        # with another account, location, or acquisition request.
        self._graph_bindings: dict[str, dict[str, Any]] = {}
        self._browse_chain: _BrowseChain | None = None
        self._browse_retry: _BrowseChain | None = None
        self._browse_attempt: object | None = None

    @property
    def config(self) -> Config:
        # An owner view and its acquisition receipts share one immutable configuration.
        return self._config

    @staticmethod
    def new_read_control() -> VerifiedReadControl:
        return VerifiedReadControl()

    def _forget_signin(self) -> None:
        # Called under _read_lock. Roster refreshes change the browse epoch,
        # but must leave the current consent attempt intact.
        self._signin_epoch += 1
        self._state = self._callback_state = self._signed_in_id = None

    def clear_local_session(self) -> None:
        """Forget this tester's account view without changing Engine or Google."""
        with self._read_lock:
            self._forget_signin()
            self._clear_connection_bindings()

    def stop_transports(self) -> None:
        """Stop local waits before joining handlers. Remote settlement is unknown."""
        with self._read_lock:
            self._stopping = True
            for control in (*self._requests, self._inline_wait, self._active_read):
                if control is not None:
                    control.cancel()

    def _reserve_cancel(self, payload: Mapping[str, Any] | None, *, during_submit: bool,
                        epoch: int) -> tuple[dict[str, Any], dict[str, Any], int]:
        # Check the in-flight request and consume its cancel attempt in the
        # same critical section as submission response publication. Either
        # network reply can arrive first. Only a bound observation can rearm.
        with self._read_lock:
            if epoch != self._binding_epoch:
                raise DriveClientError("connection_binding_changed")
            if during_submit and (self._stopping or not self._graph_sent or not isinstance(payload, Mapping)
                    or set(payload) != {"connectionId", "graphKind", "graphScopeId",
                                        "graphInvocationRef", "idempotencyKey"}
                    or payload["graphKind"] != "acquire"):
                raise DriveClientError("graph_cancel_unavailable")
            body = self._bound_body("graphCancel", payload)
            binding = self._graph_bindings[body["graphKind"]]
            if binding.get("cancelPending") or binding.get("statusTerminal"):
                raise DriveClientError("graph_reconciliation_required")
            if not binding.get("submitted"):
                # Even a lost cancellation reply consumes a prepared ticket.
                # Keep observation available without granting a file receipt.
                binding["cancelBeforeSubmit"] = True
            # A status sent before this attempt cannot acknowledge it, even
            # if a later observation has already allowed another attempt.
            binding["cancelGeneration"] = binding.get("cancelGeneration", 0) + 1
            binding["cancelPending"] = True
            return body, binding, binding["cancelGeneration"]

    def _claim_read(self, control: VerifiedReadControl, epoch: int, seconds: float,
                    artifact: str | None = None) -> str | None:
        with self._read_lock:
            if self._stopping:
                return "engine_request_interrupted"
            if self._active_read is control:
                raise DriveClientError("engine_verified_read_control_used")
            if self._active_read is not None:
                return "engine_read_in_progress"
            if epoch != self._binding_epoch:
                return "engine_verified_read_source_changed"
            if artifact is not None and (artifact in self._retired or (epoch, artifact) in self._artifact_cleanups.values()):
                return "engine_verified_read_source_changed"
            control._begin(seconds)
            self._active_read = control
            if artifact is not None:
                self._artifact_checks[control] = (epoch, artifact)
            return None

    def _close_read(self, control: VerifiedReadControl) -> str | None:
        with self._read_lock:
            # The request owner reaches this point after response, socket and
            # timer settlement. A concurrent account reset only requests stop.
            assert self._active_read is control
            stopped = control._finish()
            self._artifact_checks.pop(control, None)
            self._active_read = None
            return stopped

    def execute(self, action: str, payload: Mapping[str, Any] | None = None, *,
                read_control: VerifiedReadControl | None = None, during_submit: bool = False) -> dict[str, Any]:
        if during_submit and action != "graphCancel":
            raise DriveClientError("graph_cancel_unavailable")
        if read_control is not None and (action not in {"acquire", "verifiedRead", "dicomCatalog", "dicomFrame"}
                                         or type(read_control) is not VerifiedReadControl):
            raise DriveClientError("engine_verified_read_control_invalid")
        with self._read_lock:
            epoch = self._binding_epoch
        if action == "access":
            # The reusable diagnostic UI is metadata-only. Do not turn an
            # ambiguous access request into a binary content read.
            action = "inspect" if self._has_operation("inspect") else "verifiedRead"
        if action not in _ACTIONS:
            if action in {"import", "download", "open"}:
                return {"action": action, "isSuccess": False, "reasonCodes": ["capability_unavailable"]}
            raise DriveClientError("unsupported_drive_action")
        if action in _OPTIONAL_ACTIONS and not self._has_operation(action):
            return {"action": action, "isSuccess": False, "reasonCodes": ["capability_unavailable"]}
        if action in {"start", "status", "connections"}:
            # A saved roster can be refreshed while consent is in progress.
            # Neither an attempt nor its status can authorize those old IDs.
            with self._read_lock:
                if action == "start":
                    self._forget_signin()
                elif action == "status":
                    self._signed_in_id = None
                self._clear_connection_bindings()
                epoch = self._binding_epoch
                attempt = self._state
        operation = self._operation_for_action(action)
        if action in {"release", "delete"}:
            return self._cleanup_artifact(action, operation, payload, epoch)
        if action in {"dicomCatalog", "dicomFrame"}:
            control = read_control or VerifiedReadControl()
            refused = self._claim_read(control, epoch, min(self.timeout, 30.0))
            if refused:
                return {"action": action, "isSuccess": False, "reasonCodes": [refused]}
            catalog = None
            try:
                catalog = self._inspect_iso(action, payload, operation, control)
            finally:
                with self._read_lock:
                    stopped = self._close_read(control)
                    if (not stopped and catalog and catalog.get("isSuccess")
                            and (epoch != self._binding_epoch or not self._iso_source_current())):
                        stopped = "catalog_source_unavailable"
                    self._active_iso = None
                    if stopped or not catalog or not catalog.get("isSuccess"):
                        self._verified_graph_source = None
            if stopped:
                return {"action": action, "isSuccess": False, "reasonCodes": [stopped]}
            return catalog
        body: dict[str, Any] | None = None
        query: dict[str, str] = {}
        listing_epoch = None
        graph_kind = graph_ticket = cancel_generation = None
        if action == "readiness":
            query = {"productId": self.config.product_id, "environmentId": self.config.environment_id, "providerId": _PROVIDER_ID}
        elif action == "start":
            body = {
                "productId": self.config.product_id,
                "environmentId": self.config.environment_id,
                "providerId": _PROVIDER_ID,
                "ownerScope": self.config.owner_scope,
                "requestedByActorId": self.config.user_id,
            }
        elif action == "status":
            if not attempt:
                return {"action": action, "isSuccess": False, "reasonCodes": ["authorization_not_started"]}
            query = {"state": attempt}
        elif action == "connections":
            query = self.config.owner_scope
        elif action == "graphCancel":
            body, graph_ticket, cancel_generation = self._reserve_cancel(
                payload, during_submit=during_submit, epoch=epoch)
            graph_kind = body["graphKind"]
        elif action in {"graphStatus", "graphWatch", "graphSubmitAcquire", "graphSubmitBrowse"}:
            # A new preparation can reuse the same Engine identifiers. Keep the
            # original local ticket across I/O, including handle-only recovery.
            with self._read_lock:
                if epoch != self._binding_epoch:
                    return {"action": action, "isSuccess": False, "reasonCodes": ["connection_binding_changed"]}
                body = self._bound_body(action, payload)
                if action in {"graphStatus", "graphWatch"}:
                    graph_kind = body["graphKind"]
                else:
                    graph_kind = "browse" if action == "graphSubmitBrowse" else "acquire"
                graph_ticket = self._graph_bindings[graph_kind]
                if action == "graphSubmitBrowse":
                    listing_epoch = self._selection_epochs.get(body["connectionId"], 0)
                elif action in {"graphStatus", "graphWatch"}:
                    if not _graph_ticket_consumed(graph_ticket):
                        return {"action": action, "isSuccess": False, "reasonCodes": ["graph_binding_mismatch"]}
                    cancel_generation = graph_ticket.get("cancelGeneration", 0)
        elif action in {"collections", "assets", "browse", "acquire", "graphPrepareBrowse", "graphPrepareAcquire"}:
            # Pin the listing generation while resolving folder/selection references.
            # Otherwise a refusal between validation and dispatch can make old
            # handles appear to belong to the new account.
            with self._read_lock:
                body = self._bound_body(action, payload)
                listing_epoch = self._selection_epochs.get(body["connectionId"], 0)
                if action in {"graphPrepareBrowse", "graphPrepareAcquire"}:
                    graph_kind = "browse" if action == "graphPrepareBrowse" else "acquire"
                    # Pin even the absence of a ticket. A concurrent prepare
                    # or recovery can install a live job while this one waits.
                    graph_ticket = self._graph_bindings.get(graph_kind)
        elif action in {"inspect", "verifiedRead", "verify", "materialize", "revoke"}:
            body = self._bound_body(action, payload)

        # Artifact access is defined as a GET by the Engine contract. Its
        # purpose/correlation metadata belongs in the query, never a JSON
        # body. Keep the bound artifact in route_body so {artifactId} can be
        # resolved without sending opaque IDs as a request payload.
        route_body = body
        if action in {"inspect", "verifiedRead"}:
            supplied = payload if isinstance(payload, Mapping) else {}
            purpose = supplied.get("purpose")
            if purpose is None:
                purpose = "drive-diagnostics.inspect" if action == "inspect" else "drive-diagnostics.read"
            if not isinstance(purpose, str) or not purpose or len(purpose) > 128:
                raise DriveClientError("artifact_access_purpose_invalid")
            query = {"purpose": purpose}
            for key in ("sessionId", "correlationId", "traceparent"):
                value = supplied.get(key)
                if value is not None:
                    if not isinstance(value, str) or not value or len(value) > 256:
                        raise DriveClientError("artifact_access_context_invalid")
                    query[key] = value
            body = None
        request_body = body

        # Artifact routes bind the opaque artifact identifier in the path.  The
        # POST body contains only the caller-owned access/mutation metadata; the
        # private route binding is never sent over the wire.
        if action in {"verify", "materialize"} and isinstance(body, Mapping):
            request_body = {key: value for key, value in body.items() if key != "__routeArtifactId"}
        if action in {"graphPrepareBrowse", "graphPrepareAcquire"} and isinstance(body, Mapping):
            request_body = {key: value for key, value in body.items() if not key.startswith("__graph")}
        if action in {"graphSubmitBrowse", "graphSubmitAcquire"} and isinstance(body, Mapping):
            request_body = {key: value for key, value in body.items() if not key.startswith("__graph")}
        if action == "graphStatus":
            request_body = None
        if action == "graphWatch" and isinstance(body, Mapping):
            request_body = body.get("__graphCursor")
        if action == "graphCancel" and isinstance(body, Mapping):
            request_body = {"idempotencyKey": body["idempotencyKey"]}
        # Connection revocation binds the connection only in the route.  The
        # Engine contract has no JSON request DTO for this endpoint; retaining
        # the bound body here would make the diagnostic client depend on an
        # unrecognized provider-facing payload shape.
        if action == "revoke":
            request_body = None

        selected_connection = route_body.get("connectionId") if isinstance(route_body, Mapping) else None
        if action in {"inspect", "verify"}:
            return self._check_artifact(action, operation, route_body, query if action == "inspect" else request_body,
                                        payload.get("connectionId"), epoch)
        if action == "verifiedRead":
            artifact_id = route_body["__routeArtifactId"]
            receipt = self._source_receipts.get(artifact_id)
            if artifact_id in self._pending_receipts or (
                    supplied.get("retainedArtifactId") is not None and receipt is None):
                return {"action": action, "isSuccess": False,
                        "reasonCodes": ["engine_verified_read_receipt_required"]}
            if (receipt is not None and supplied.get("connectionId") is not None
                    and supplied["connectionId"] != receipt.connection):
                raise DriveClientError("unknown_artifact_reference")
            control = read_control or VerifiedReadControl()
            refused = self._claim_read(control, epoch, _VERIFIED_READ_DEADLINE_SECONDS, artifact_id)
            if refused:
                return {"action": action, "isSuccess": False, "reasonCodes": [refused]}
            verified = None
            result = None
            try:
                control._remaining()
                result, verified = self._read_bound_artifact(route_body, operation, query, receipt, control, epoch)
            except DriveClientError as error:
                if str(error) not in {"engine_unreachable", "engine_verified_read_cancelled",
                                      "engine_verified_read_timeout", "engine_verified_read_source_changed"}:
                    raise
                result = {"action": action, "isSuccess": False, "reasonCodes": [str(error)]}
            finally:
                # Publish eligibility only after cancellation and transport
                # settlement, before another read can acquire this slot.
                with self._read_lock:
                    stopped = self._close_read(control)
                    self._verified_graph_source = None
                    success = result is not None and result.get("isSuccess") is True
                    # A graph read can pin its first revision during inspection.
                    # Compare the final receipt, including an explicit ID with no receipt.
                    replaced = (artifact_id in self._pending_receipts
                                or self._source_receipts.get(artifact_id) is not verified)
                    if not stopped and (epoch != self._binding_epoch or artifact_id in self._retired
                                        or (success and replaced)):
                        stopped = "engine_verified_read_source_changed"
                    if not success or stopped:
                        self._require_source_recheck(artifact_id, receipt, epoch)
                    elif (verified is not None and supplied.get("retainedArtifactId") == artifact_id
                          and "artifactId" not in supplied and supplied.get("connectionId") == verified.connection):
                        self._iso_rechecks.discard(artifact_id)
                        if not verified.publication_revision:
                            self._verified_graph_source = verified
            if stopped:
                return {"action": action, "isSuccess": False, "reasonCodes": [stopped]}
            return result
        if action == "materialize":
            return self._materialize(operation, route_body, request_body, payload, epoch)
        chain = retry_page = attempt_id = submitted_browse = None
        path = self._path(operation["path"], action, route_body)
        if listing_epoch is not None:
            with self._read_lock:
                if epoch != self._binding_epoch:
                    return {"action": action, "isSuccess": False, "reasonCodes": ["connection_binding_changed"]}
                if listing_epoch != self._selection_epochs.get(selected_connection, 0):
                    return {"action": action, "isSuccess": False, "reasonCodes": ["browse_listing_changed"]}
                if action in {"browse", "graphPrepareBrowse"}:
                    chain = self._browse_chain_for(body, payload, graph=action == "graphPrepareBrowse")
                    if action == "browse":
                        # Direct navigation replaces a local preparation, never
                        # a submitted job that still needs status or cancellation.
                        prepared = self._graph_bindings.get("browse")
                        if (prepared and prepared.get("connectionId") == selected_connection
                                and not _graph_ticket_consumed(prepared) and not prepared.get("cancelPending")):
                            del self._graph_bindings["browse"]
                    if action == "browse" and payload.get("pageReceipt") and not payload.get("explicitRetry"):
                        # The browser can lose a reply after this bridge has advanced.
                        # Retain only the input position, never a cached page or grant.
                        retry_page = replace(chain, seen=chain.seen.copy())
                elif action == "graphSubmitBrowse":
                    submitted_browse = self._checked_submission("browse", route_body, request_body, graph_ticket)
                    chain = submitted_browse.get("pages")
                    submitted_browse["submitted"] = True
                    submitted_browse["statusTerminal"] = False
                if action in {"browse", "graphPrepareBrowse", "graphSubmitBrowse"}:
                    self._browse_chain = self._browse_retry = None
                    self._browse_attempt = attempt_id = object()
        if action in {"acquire", "graphSubmitAcquire"}:
            try:
                result = self._submit_acquire(operation["method"], path, query, request_body,
                                              epoch=epoch, listing_epoch=listing_epoch, control=read_control,
                                              graph_ticket=graph_ticket,
                                              graph_route=route_body if action == "graphSubmitAcquire" else None)
            except DriveClientError:
                # A reset can interrupt the transport at any stage, including
                # while waiting for the first header. Never publish its old error.
                with self._read_lock:
                    if epoch == self._binding_epoch:
                        raise
                return {"action": action, "isSuccess": False, "reasonCodes": ["connection_binding_changed"]}
        else:
            try:
                result = self._request(operation["method"], path, query=query, body=request_body, expect_binary=False)
            except DriveClientError as error:
                if (action != "browse" or not chain.cursor
                        or str(error) not in {"engine_unreachable", "engine_request_timeout"}):
                    raise
                with self._read_lock:
                    if epoch != self._binding_epoch:
                        return {"action": action, "isSuccess": False, "reasonCodes": ["connection_binding_changed"]}
                    if (attempt_id is not self._browse_attempt
                            or listing_epoch != self._selection_epochs.get(selected_connection, 0)):
                        return {"action": action, "isSuccess": False, "reasonCodes": ["browse_listing_changed"]}
                    self._browse_retry = retry_page
                    return {"action": action, "isSuccess": False, "reasonCodes": [str(error)],
                            "pageRetryable": retry_page is not None}
        if action in {"start", "status", "connections"}:
            with self._read_lock:
                if epoch != self._binding_epoch:
                    return {"action": action, "isSuccess": False, "reasonCodes": ["connection_binding_changed"]}
                return self._signin_result(action, result, query.get("state"))
        result = self._normalize_published_shape(
            action,
            result,
            request=route_body,
            tenant_id=self.config.tenant_id,
        )
        raw_result = result
        result = self._sanitize(action, result, selected_connection=selected_connection)
        # Transport and DTO validation must not block a sign-in or read cancellation.
        # Publish the verdict and its references in the same critical section as
        # the epoch check, even when a refreshed account reuses a connection ID.
        with self._read_lock:
            if action != "readiness" and epoch != self._binding_epoch:
                return {"action": action, "isSuccess": False, "reasonCodes": ["connection_binding_changed"]}
            superseded = attempt_id is not None and attempt_id is not self._browse_attempt
            # A completed publication still needs its receipt. An old refusal
            # must never retire a newer listing, even with the same connection ID.
            if superseded or (listing_epoch is not None
                              and listing_epoch != self._selection_epochs.get(selected_connection, 0)
                              and not (action == "acquire" and result["isSuccess"])):
                # Only settle the original ticket. A new preparation may reuse
                # its identifiers. Never publish the superseded page or cursor.
                if (submitted_browse is not None and submitted_browse is self._graph_bindings.get("browse")
                        and not submitted_browse.get("statusTerminal")):
                    projected = self._project_graph_result(action, raw_result, result, graph_kind="browse")
                    self._remember_graph_submit(action, projected)
                return {"action": action, "isSuccess": False, "reasonCodes": ["browse_listing_changed"]}
            if graph_kind is not None and graph_ticket is not self._graph_bindings.get(graph_kind):
                return {"action": action, "isSuccess": False, "reasonCodes": ["graph_binding_mismatch"]}
            if graph_ticket is not None and (
                    cancel_generation is not None and cancel_generation != graph_ticket.get("cancelGeneration", 0)
                    or action in {"graphSubmitBrowse", "graphSubmitAcquire"} and graph_ticket.get("statusTerminal")):
                return {"action": action, "isSuccess": False, "reasonCodes": ["graph_binding_mismatch"]}
            applied = self._apply_response(
                action, raw_result, result, route_body=route_body, chain=chain,
                graph_kind=graph_kind,
                requested_cursor=request_body if action == "graphWatch" else None,
            )
            if action == "browse" and applied["isSuccess"]:
                self._browse_retry = retry_page
                if chain.cursor:
                    chain.receipt = secrets.token_hex(16)
                    applied["pageReceipt"] = chain.receipt
            return applied

    def _retire_listing(self, connection: str) -> None:
        """Forget provider navigation, preserving tenant artifacts and submitted job recovery."""
        self._selection_epochs[connection] = self._selection_epochs.get(connection, 0) + 1
        for references in (self._selection_refs, self._asset_ids, self._collection_ids):
            references.pop(connection, None)
        self._browse_locations = {key: value for key, value in self._browse_locations.items()
                                  if key[0] != connection}
        if self._browse_chain and self._browse_chain.connection == connection:
            self._browse_chain = None
        if self._browse_retry and self._browse_retry.connection == connection:
            self._browse_retry = None
        for kind, binding in tuple(self._graph_bindings.items()):
            if (binding.get("connectionId") == connection and not _graph_ticket_consumed(binding)
                    and not binding.get("cancelPending")):
                del self._graph_bindings[kind]

    def _reject_selection(self, request: Mapping[str, Any]) -> None:
        """Retire one choice under the same lock as page publication."""
        connection, selection = request["connectionId"], request["selectionRef"]
        self._selection_refs.get(connection, set()).discard(selection)
        self._selection_epochs[connection] = self._selection_epochs.get(connection, 0) + 1
        binding = self._graph_bindings.get("acquire")
        if (binding and not _graph_ticket_consumed(binding) and not binding.get("cancelPending")
                and binding.get("connectionId") == connection
                and binding.get("requestBody", {}).get("selectionRef") == selection):
            del self._graph_bindings["acquire"]

    def _apply_response(self, action: str, raw_result: Mapping[str, Any], result: dict[str, Any], *,
                        route_body: Mapping[str, Any] | None, chain: _BrowseChain | None,
                        graph_kind: str | None, requested_cursor: Mapping[str, Any] | None) -> dict[str, Any]:
        """Apply a sanitized response to the current owner view under _read_lock. No I/O."""
        selected_connection = route_body.get("connectionId") if route_body is not None else None
        # Only a validated direct operation can identify this binding change.
        # An HTTP failure or a failed graph job has no such provenance.
        status = raw_result.get("httpStatus")
        if (type(status) is int and status == 200 and not result["isSuccess"]
                and ((action == "browse" and result["reasonCodes"] == ["cloud_browse_connection_changed"])
                     or (action == "acquire" and result["reasonCodes"] == ["cloud_download_connection_changed"]))):
            self._retire_listing(selected_connection)
            return {**result, "connectionChanged": True}
        if action in {"graphPrepareBrowse", "graphPrepareAcquire", "graphSubmitBrowse", "graphSubmitAcquire", "graphStatus", "graphWatch", "graphCancel"}:
            result = self._project_graph_result(
                action, raw_result, result, graph_kind=graph_kind,
                requested_cursor=requested_cursor,
            )
        if (action in {"browse", "graphSubmitBrowse", "assets"} and result.get("isSuccess")
                and self._conflicting_handles(result, selected_connection, browse=action != "assets")):
            # The page is owner-bound, but a single opaque handle cannot denote
            # both a file and a folder. Settle the submitted job independently
            # of whether its page can supply local navigation or acquisition.
            if action == "graphSubmitBrowse":
                self._remember_graph_submit(action, result)
            self._retire_listing(selected_connection)
            return {"action": action, "isSuccess": False, "listingRetired": True,
                    "reasonCodes": ["browse_handle_conflict"]}
        if action in {"browse", "graphSubmitBrowse"} and chain is not None and result.get("isSuccess"):
            problem = chain.advance(result)
            if problem:
                if action == "graphSubmitBrowse":
                    self._remember_graph_submit(action, result)
                return {"action": action, "isSuccess": False, "reasonCodes": [problem]}
            self._browse_chain = chain if chain.cursor else None
        if action == "revoke" and result.get("isSuccess"):
            # Revocation is a binding boundary.  Do not let a later UI request
            # reuse cached connection, selection, retained-artifact, or graph
            # handles after the provider connection has been revoked.
            self.clear_local_session()
        elif action == "collections" and result.get("isSuccess"):
            result = {**result, "connectionId": selected_connection}
            self._remember_collections(result, selected_connection)
        elif action in {"assets", "browse"} and result.get("isSuccess"):
            if action == "browse":
                self._remember_collections(result, selected_connection, browse=True)
            self._remember_assets(
                result,
                selected_connection,
                # The canonical browse route can expose the same opaque
                # cloud-selection asset handle as graph browse.  The strict
                # prefix check prevents arbitrary provider IDs from being
                # promoted, while the connection binding keeps account
                # switching isolated.
                allow_cloud_selection_asset_id=action == "browse",
            )
        elif action == "acquire" and not result.get("isSuccess"):
            if _REJECTED_SELECTION_CODES.intersection(result["reasonCodes"]):
                self._reject_selection(route_body)
        elif action == "acquire":
            publication = raw_result["publication"]
            receipt = _SourceReceipt(selected_connection, publication["contentSha256"],
                                     publication["byteSize"], raw_result["__revision"],
                                     publication_revision=True)
            if not self._bind_source(publication["artifactId"], receipt):
                return {"action": action, "isSuccess": False, "reasonCodes": ["engine_response_invalid"]}
        elif action in {"graphPrepareBrowse", "graphPrepareAcquire"} and result.get("isSuccess"):
            if (action == "graphPrepareAcquire"
                    and route_body["selectionRef"] not in self._selection_refs.get(selected_connection, set())):
                return {"action": action, "isSuccess": False, "reasonCodes": ["unknown_selection_reference"]}
            self._remember_graph_prepare(action, result, route_body)
            if action == "graphPrepareBrowse" and "browse" in self._graph_bindings:
                self._graph_bindings["browse"]["pages"] = chain
        elif action in {"graphSubmitBrowse", "graphSubmitAcquire"}:
            self._remember_graph_submit(action, result)
            if (action == "graphSubmitAcquire" and not result.get("isSuccess")
                    and result.get("_graphBindingVerified") is True
                    and _REJECTED_SELECTION_CODES.intersection(result["reasonCodes"])
                    and not self._graph_bindings["acquire"].get("cancelPending")):
                self._reject_selection(route_body)
                result["selectionRejected"] = True
            if action == "graphSubmitBrowse" and result.get("isSuccess"):
                binding = self._graph_bindings.get("browse")
                if binding is not None:
                    connection_id = binding.get("connectionId")
                    # Graph browse output is the Engine-authorized source for
                    # the canonical cloud-selection asset handle. Keep folder
                    # refs as well so the next bounded folder listing can use
                    # the same account binding.
                    self._remember_collections(result, connection_id, browse=True)
                    self._remember_assets(result, connection_id, allow_cloud_selection_asset_id=True)
        result.pop("_graphBindingVerified", None)
        return result

    def complete_callback(self, parameters: Mapping[str, str]) -> dict[str, Any]:
        """Relay one Engine-issued attempt; Engine owns PKCE and token exchange."""
        parameters = dict(parameters)
        if (set(parameters) - {"state", "code", "error"}
                or any(not isinstance(value, str) or not value or len(value) > 4096 for value in parameters.values())
                or not parameters.get("state", "").isascii()
                or ("code" in parameters) == ("error" in parameters)):
            raise DriveClientError("callback_parameters_invalid")
        state = parameters.get("state", "")
        with self._read_lock:
            if not self._callback_state or not secrets.compare_digest(state, self._callback_state):
                raise DriveClientError("callback_state_invalid")
            # Consume once before transport. Status can still reconcile a lost reply.
            self._callback_state = None
            attempt = self._signin_epoch
        operation = self._operation("callback")
        path = operation["path"].replace("{providerId}", _PROVIDER_ID)
        try:
            result = self._request(operation["method"], self._path(path, "callback"),
                                   query=parameters, body=None, callback_text=True)
        except DriveClientError as error:
            # A validated provider denial contains no authorization code.
            # Losing the relay reply cannot change that consent decision.
            if "error" not in parameters or str(error) not in {
                    "engine_request_timeout", "engine_unreachable", "engine_request_interrupted"}:
                raise
            return {"isSuccess": False}
        with self._read_lock:
            return {"isSuccess": attempt == self._signin_epoch and "code" in parameters
                    and result.get("isSuccess") is True}

    @staticmethod
    def _normalize_published_shape(
        action: str,
        result: Mapping[str, Any],
        *,
        expected_artifact_id: str | None = None,
        request: Mapping[str, Any] | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """Normalize published DTOs before their safe consumer projection."""
        normalized = dict(result)
        status = result.get("httpStatus")
        flat_browse = action == "browse" and status is None
        if (action == "assets" or flat_browse) and result.get("isSuccess") is True:
            # Flat compatibility responses can carry explicit selectors too.
            # Check aliases before projection drops non-scalar fields.
            if not all(_valid_file_rows(result.get(key, []), require_identity=False)
                       for key in ("assets", "items")):
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"]}
        if (action in {"collections", "assets"} or flat_browse) and result.get("isSuccess") is True:
            # Legacy lists filter mixed connections and providers by row.
            # No list can grant handles from a different tenant. Check before
            # the public projection removes tenant fields.
            owner = request.get("connectionId") if request else None
            items = result.get("items", [])
            if (not isinstance(owner, str) or not _matches_browse_owner(result, owner, tenant_id)
                    or result.get("incompleteSearch", False) is not False
                    or not isinstance(items, list) or not all(_matches_browse_owner(row, owner, tenant_id) for row in items)):
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"]}
            for key in ("collections", "assets"):
                rows = result.get(key, [])
                if not isinstance(rows, list) or not all(
                        isinstance(row, Mapping) and _matches_retained_tenant(row, tenant_id) for row in rows):
                    return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"]}
        invalid = {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
        # Ticket identifiers alone cannot override a conflicting owner claim.
        if (action in {"browse", "graphPrepareBrowse", "graphSubmitBrowse"} and request
                and not _matches_browse_owner(result, request.get("connectionId"), tenant_id)):
            return invalid
        if action in {"acquire", "graphPrepareAcquire", "graphSubmitAcquire"} and request:
            # A refusal can invalidate an existing selection. Check any explicit
            # provenance before normalization drops it, including on failures.
            for envelope in (result, result.get("publication")):
                if isinstance(envelope, Mapping) and (
                        not _matches_browse_owner(envelope, request.get("connectionId"), tenant_id)
                        or not _matches_acquire_selection(envelope, request.get("selectionRef"))):
                    return invalid
        if action in {"graphPrepareBrowse", "graphPrepareAcquire"}:
            # Only a complete ExternalMediaGraphPrepareResponse can become
            # a launch ticket. Never project handles from a refusal.
            if result.get("isSuccess") is False:
                return {**invalid, "reasonCodes": _failure_reason_codes(result) or invalid["reasonCodes"]}
            if not _valid_graph_prepare(result):
                return invalid
            ticket = {key: result[key] for key in ("invocationRef", "scopeId", "rootJobId", "graphHash", "expiresUtc")}
            return {**ticket, "httpStatus": status, "isSuccess": True, "reasonCodes": []}
        if type(status) is not int or not 200 <= status < 300:
            if action in {"acquire", "inspect", "verify", "release", "delete"} and result.get("isSuccess") is not False:
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"]}
            if (action == "acquire" and _REJECTED_SELECTION_CODES.intersection(_failure_reason_codes(result))
                    and not (type(status) is int and status == 403
                             and result.get("reasonCodes") == ["cloud_external_media_access_denied"])):
                return {"isSuccess": False, "reasonCodes": ["engine_http_error"], "httpStatus": status}
            return normalized
        if action in {"acquire", "inspect", "verify", "release", "delete"} and not _matches_retained_tenant(result, tenant_id):
            return invalid
        if action in {"inspect", "release", "delete"}:
            # The broker returns the projected lifecycle record, including on
            # tombstone/delete. An HTTP success alone cannot retire a source.
            expected_name, expected_value = {
                "inspect": ("Published", 1), "release": ("Tombstoned", 2), "delete": ("Deleted", 3),
            }[action]
            artifact_id = result.get("artifactId")
            size, revision, digest = result.get("sizeBytes"), result.get("revision"), result.get("contentSha256")
            state = result.get("state")
            if (not request or status != 200 or result.get("isSuccess", True) is not True
                    or artifact_id != request.get("__routeArtifactId")
                    or not isinstance(artifact_id, str) or not _valid_opaque_artifact_id(artifact_id)
                    or not (state == expected_name or type(state) is int and state == expected_value)
                    or type(revision) is not int or not 0 < revision < 1 << 63
                    or type(size) is not int or not 0 <= size < 1 << 63
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
                return invalid
            if action != "inspect":
                return {"httpStatus": status, "isSuccess": True, "state": expected_name}
            # JavaScript numbers cannot represent every signed 64-bit revision.
            return {"httpStatus": status, "isSuccess": True, "artifactId": artifact_id,
                    "state": "Published", "revision": str(revision), "sizeBytes": size,
                    "contentSha256": digest.lower()}
        if action == "browse":
            nested = result.get("result")
            if type(result.get("isSuccess")) is not bool or not isinstance(nested, Mapping):
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
            nested_success = nested.get("isSuccess")
            if type(nested_success) is not bool:
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
            if result.get("isSuccess") is not True or nested_success is not True:
                reasons = _reason_codes(nested.get("reasonCodes")) or _reason_codes(result.get("reasonCodes"))
                if "cloud_browse_connection_changed" in reasons:
                    owner = request.get("connectionId") if request else None
                    common = {"connectionId", "tenantId", "providerId", "isSuccess", "reasonCodes"}
                    if (result.keys() - common - {"httpStatus", "result"}
                            or nested.keys() - common - {"assets", "collections", "continuationToken", "hasMore", "incompleteSearch"}
                            or not owner or result.get("connectionId") != owner or result["isSuccess"] or nested_success
                            or nested.get("assets") != [] or nested.get("collections") != []
                            or nested.get("reasonCodes") != ["cloud_browse_connection_changed"]
                            or result.get("reasonCodes", reasons) != reasons
                            or nested.get("incompleteSearch", False) is not False
                            or nested.get("continuationToken") is not None or nested.get("hasMore", False) is not False
                            or not _matches_browse_owner(nested, owner, tenant_id)):
                        return invalid
                return {
                    "isSuccess": False,
                    "reasonCodes": reasons or ["engine_response_invalid"],
                    "httpStatus": status,
                }
            if not request or not _bound_browse_page(result, request.get("connectionId"), tenant_id):
                return invalid
            return {
                "httpStatus": status, "isSuccess": True, "reasonCodes": _reason_codes(nested.get("reasonCodes")),
                "connectionId": request["connectionId"], "collections": nested["collections"], "assets": nested["assets"],
                **{key: nested[key] for key in ("continuationToken", "hasMore", "incompleteSearch") if key in nested},
            }
        if action == "acquire":
            publication = result.get("publication")
            if type(result.get("isSuccess")) is not bool or not isinstance(publication, Mapping):
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
            if result.get("isSuccess") is not True:
                if (publication.get("isSuccess", False) is not False
                        or any(_has_artifact_alias(item) or item.get("record") is not None
                               or any(key in item for key in ("assets", "collections", "result", "output"))
                               for item in (result, publication))):
                    return invalid
                reasons = _reason_codes(result.get("reasonCodes")) or _reason_codes(publication.get("reasonCodes"))
                if "cloud_download_connection_changed" in reasons or _REJECTED_SELECTION_CODES.intersection(reasons):
                    if (status != 200 or any(item.get("reasonCodes", reasons) != reasons for item in (result, publication))
                            or "cloud_download_connection_changed" in reasons and len(reasons) != 1):
                        return invalid
                return {
                    "isSuccess": False,
                    "reasonCodes": reasons or ["engine_response_invalid"],
                    "httpStatus": status,
                }
            record = publication.get("record")
            if not isinstance(record, Mapping):
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
            artifact_id = _canonical_artifact_value(record.get("artifactId"))
            if (not request or not _bound_publication(record, request, tenant_id)
                    or not _matches_retained_tenant(publication, tenant_id)
                    or publication.get("isSuccess", True) is not True
                    or result.get("connectionId", request["connectionId"]) != request["connectionId"]
                    or result.get("providerId", _PROVIDER_ID) != _PROVIDER_ID
                    or any(_has_artifact_alias(item) for item in (result, publication))):
                return invalid
            # Keep only the bounded publication fields the diagnostic app can
            # use; the full lifecycle record remains Engine-owned.
            safe_publication: dict[str, Any] = {"artifactId": artifact_id}
            for source, target in (("contentSha256", "contentSha256"), ("contentType", "contentType"),
                                   ("sizeBytes", "byteSize"), ("reasonCode", "reasonCode")):
                value = record.get(source)
                if value is None:
                    value = publication.get(source)
                if isinstance(value, str) and len(value) <= 512:
                    safe_publication[target] = value
                elif source == "sizeBytes" and type(value) is int and value >= 0:
                    safe_publication[target] = value
            safe_publication["contentSha256"] = record["contentSha256"].lower()
            normalized = {"httpStatus": status, "__revision": record["revision"]}
            normalized["publication"] = safe_publication
            normalized["retainedArtifactId"] = artifact_id
            normalized["isSuccess"] = True
            normalized["reasonCodes"] = _reason_codes(result.get("reasonCodes"))
            return normalized
        if action == "verify" and isinstance(status, int) and 200 <= status < 300:
            # The consumer route returns a verification acknowledgement rather
            # than an operation envelope. A 2xx plus only an artifact id is not
            # proof of existence or integrity; require the published booleans
            # before deriving the app-level success bit.
            artifact_id = _canonical_artifact_value(result.get("artifactId"))
            exists = result.get("exists")
            verified = result.get("verified")
            reason_code = result.get("reasonCode")
            if (
                status != 200
                or not isinstance(artifact_id, str)
                or not _valid_opaque_artifact_id(artifact_id)
                or not isinstance(expected_artifact_id, str)
                or not _valid_opaque_artifact_id(expected_artifact_id)
                or artifact_id != expected_artifact_id
                or type(exists) is not bool
                or type(verified) is not bool
                or not isinstance(reason_code, str)
                or not reason_code
                or len(reason_code) > 128
                or reason_code not in _MEDIA_ARTIFACT_VERIFY_REASON_CODES
                or (
                    (reason_code == "media_artifact_integrity_verified"
                     and (exists is not True or verified is not True))
                    or (reason_code == "media_artifact_integrity_mismatch"
                        and (exists is not True or verified is not False))
                    or (reason_code not in {
                        "media_artifact_integrity_verified",
                        "media_artifact_integrity_mismatch",
                    } and (exists is not False or verified is not False))
                )
            ):
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
            # Some internal Engine projections also include source and
            # observed digests. Validate those fields when present without
            # requiring them from the consumer-safe route response.
            for key in ("expectedSha256", "actualSha256"):
                value = result.get(key)
                if value is not None and (
                    not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value)
                ):
                    return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
            if "isSuccess" in result and result["isSuccess"] is not (exists and verified):
                return invalid
            expected, actual = result.get("expectedSha256"), result.get("actualSha256")
            if expected and actual and verified != (expected.lower() == actual.lower()):
                return invalid
            normalized = {"httpStatus": status, "expectedSha256": expected, "actualSha256": actual}
            normalized["artifactId"] = artifact_id
            normalized["exists"] = exists
            normalized["verified"] = verified
            normalized["reasonCode"] = reason_code
            normalized["isSuccess"] = exists and verified
            normalized["reasonCodes"] = [] if normalized["isSuccess"] else [_reason_codes(reason_code)[0]]
            return normalized
        # Graph lifecycle DTOs are authoritative even if a legacy/proxy
        # response also carries an optimistic isSuccess field.  Do not let an
        # outer success bit bypass validation of the published watch/status/
        # cancel envelope.
        if "isSuccess" in result and action not in {
            "graphSubmitBrowse", "graphSubmitAcquire", "graphStatus", "graphWatch", "graphCancel",
        }:
            return normalized

        if action == "readiness":
            providers = result.get("providers")
            if (
                not isinstance(result.get("productId"), str)
                or not isinstance(result.get("environmentId"), str)
                or not isinstance(result.get("reasonCodes"), list)
                or not isinstance(providers, list)
                or any(not isinstance(item, Mapping) for item in providers)
            ):
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
            google = [item for item in providers if item.get("providerId") == _PROVIDER_ID]
            if len(google) != 1:
                return {**normalized, "isSuccess": False, "reasonCodes": ["google_drive_provider_missing"]}
            report_reasons = _reason_codes(result.get("reasonCodes"))
            if report_reasons:
                return {**normalized, "isSuccess": False, "reasonCodes": report_reasons}
            provider = google[0]
            if not isinstance(provider.get("isConfigured"), bool) or not isinstance(provider.get("isSignInAvailable"), bool):
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
            if provider.get("isConfigured") is True and provider.get("isSignInAvailable") is True:
                return {**normalized, "isSuccess": True, "reasonCodes": []}
            provider_reasons = _reason_codes(provider.get("reasonCodes"))
            return {**normalized, "isSuccess": False, "reasonCodes": provider_reasons or ["google_drive_provider_not_ready"]}

        if action in {"graphWatch", "graphStatus", "graphSubmitBrowse", "graphSubmitAcquire"} and (
                "isSuccess" in result and result["isSuccess"] is not True):
            return invalid
        if action == "graphWatch":
            watch = result.get("watch")
            if (isinstance(result.get("invocationRef"), str)
                    and _validate_published_graph_watch(watch)):
                return {**normalized, "isSuccess": True, "reasonCodes": _reason_codes(result.get("reasonCodes"))}
            return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
        if action in {"graphSubmitBrowse", "graphSubmitAcquire"}:
            required = ("invocationRef", "scopeId", "rootJobId", "graphHash", "status")
            if not all(isinstance(result.get(key), str) and result.get(key) for key in required[:-1]):
                return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
            execution_status = result.get("status")
            completed = execution_status == "Completed" or type(execution_status) is int and execution_status == 0
            known_terminal = (
                isinstance(execution_status, str)
                and execution_status in {"CompletedWithFailures", "Failed", "Cancelled", "QueueTimedOut"}
            ) or (type(execution_status) is int and execution_status in {1, 2, 3, 4})
            if completed:
                return {**normalized, "isSuccess": True, "reasonCodes": _reason_codes(result.get("reasonCodes"))}
            if known_terminal:
                if action == "graphSubmitAcquire" and (
                        status != 200 or "isSuccess" in result or result.get("output") is not None
                        or result.get("record") is not None):
                    return invalid
                reasons = _reason_codes(result.get("reasonCodes")) or ["external_media_graph_not_completed"]
                return {**normalized, "isSuccess": False, "reasonCodes": reasons}
            return {"isSuccess": False, "reasonCodes": ["engine_response_invalid"], "httpStatus": status}
        if action == "graphStatus":
            status_projection = result.get("status")
            if (isinstance(result.get("invocationRef"), str)
                    and _validate_published_graph_status(status_projection)):
                status_value = status_projection.get("status")
                normalized_status = _normalize_graph_status(status_value)
                if normalized_status in _GRAPH_FAILED_STATUSES:
                    return {
                        **normalized,
                        "isSuccess": False,
                        "reasonCodes": _reason_codes(result.get("reasonCodes")) or ["external_media_graph_not_completed"],
                    }
                return {**normalized, "isSuccess": True, "reasonCodes": _reason_codes(result.get("reasonCodes"))}
        return normalized

    def _operation(self, action: str) -> Mapping[str, str]:
        try:
            document = json.loads(self._contracts_path.read_text(encoding="utf-8"))
            operation = document["operations"][action]
            if operation["method"] not in {"GET", "POST"} or not isinstance(operation["path"], str) or not operation["path"].startswith("/"):
                raise ValueError
            return operation
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise DriveClientError("engine_contract_unavailable") from exc

    def _has_operation(self, action: str) -> bool:
        try:
            self._operation_for_action(action)
            return True
        except DriveClientError:
            return False

    def _operation_for_action(self, action: str) -> Mapping[str, str]:
        candidates = (action,) + tuple(_ACTION_ALIASES.get(action, ()))
        for candidate in candidates:
            try:
                return self._operation(candidate)
            except DriveClientError:
                continue
        raise DriveClientError("engine_contract_unavailable")

    def _path(self, template: str, action: str, body: Mapping[str, Any] | None = None) -> str:
        if "{" not in template and "}" not in template:
            return template
        if not isinstance(body, Mapping):
            raise DriveClientError("engine_contract_path_unsupported")
        replacements = {
            "connectionId": body.get("connectionId"),
            "artifactId": body.get("__routeArtifactId") or body.get("retainedArtifactId") or body.get("artifactId"),
            "tenantId": body.get("__graphTenantId") or self.config.tenant_id,
            "scopeId": body.get("__graphScopeId"),
            "invocationRef": body.get("__graphInvocationRef"),
        }
        path = template
        for placeholder, value in replacements.items():
            token = "{" + placeholder + "}"
            if token in path:
                if not isinstance(value, str) or not value:
                    raise DriveClientError("engine_contract_path_unsupported")
                path = path.replace(token, urllib.parse.quote(value, safe=""))
        if "{" in path or "}" in path:
            raise DriveClientError("engine_contract_path_unsupported")
        return path

    def _browse_chain_for(self, body: Mapping[str, Any], payload: Mapping[str, Any], *, graph: bool) -> _BrowseChain:
        location = dict(body["location"])
        token = location.pop("continuationToken", None)
        receipt = payload.get("pageReceipt")
        retry = payload.get("explicitRetry", False)
        if ("pageReceipt" in payload and (not isinstance(receipt, str) or not re.fullmatch(r"[0-9a-f]{32}", receipt))
                or type(retry) is not bool or retry and not receipt
                or (receipt or retry) and (graph or token is None)):
            raise DriveClientError("continuation_token_scope_mismatch")
        if token is None:
            return _BrowseChain(graph, body["connectionId"], location, set())
        chain = self._browse_chain
        # A lost request leaves the current position intact. A lost response
        # permits exactly one fresh Engine read of the preceding position.
        if retry and self._browse_retry and self._browse_retry.receipt == receipt:
            chain = self._browse_retry
        if (chain is None or receipt and receipt != chain.receipt
                or token != chain.cursor or chain.graph != graph
                or chain.connection != body["connectionId"] or chain.location != location):
            raise DriveClientError("continuation_token_scope_mismatch")
        return chain

    def _checked_submission(self, kind: str, route: Mapping[str, Any],
                            body: Mapping[str, Any], ticket: Mapping[str, Any] | None) -> dict[str, Any]:
        """Recheck under _read_lock before consuming a prepared ticket."""
        binding = self._graph_bindings.get(kind)
        owner = body.get("connectionId")
        if (not binding or binding is not ticket or not isinstance(owner, str) or owner not in self._connection_ids
                or binding.get("connectionId") != owner or binding.get("tenantId") != self.config.tenant_id
                or binding.get("scopeId") != route["__graphScopeId"]
                or binding.get("invocationRef") != route["__graphInvocationRef"]
                or binding.get("requestBody") != body):
            raise DriveClientError("graph_binding_mismatch")
        if _graph_ticket_consumed(binding) or binding.get("cancelPending"):
            raise DriveClientError("graph_reconciliation_required")
        return binding

    def _graph_binding_for_payload(self, graph_kind: str, payload: Mapping[str, Any], *,
                                   recover: bool = True) -> dict[str, Any] | None:
        """Use memory when present, or explicitly recover only an opaque ticket handle."""
        binding = self._graph_bindings.get(graph_kind)
        supplied_scope = payload.get("graphScopeId")
        supplied_invocation = payload.get("graphInvocationRef")
        # The browser's account is a local precondition, never a replacement
        # for the connection bound to a prepared request. Handle-only recovery
        # cannot attribute an unknown ticket to the currently selected account.
        if not recover and (not binding or binding.get("recovered")):
            raise DriveClientError("graph_not_prepared")
        if "connectionId" in payload:
            connection = payload["connectionId"]
            handle_only = (recover and supplied_scope is not None and supplied_invocation is not None
                           and (binding is None or binding.get("recovered")))
            if (not isinstance(connection, str) or not connection or connection not in self._connection_ids
                    or not handle_only and (not binding or connection != binding.get("connectionId"))):
                raise DriveClientError("graph_binding_mismatch")
        if supplied_scope is None and supplied_invocation is None:
            return binding
        if not isinstance(supplied_scope, str) or not _valid_graph_scope_id(supplied_scope):
            raise DriveClientError("graph_scope_id_invalid")
        if not isinstance(supplied_invocation, str) or not _valid_graph_invocation_ref(supplied_invocation):
            raise DriveClientError("graph_invocation_ref_invalid")
        if binding is not None and (binding.get("scopeId") != supplied_scope or binding.get("invocationRef") != supplied_invocation):
            raise DriveClientError("graph_binding_mismatch")
        if binding is None:
            binding = {
                "connectionId": None,
                "tenantId": self.config.tenant_id,
                "scopeId": supplied_scope,
                "invocationRef": supplied_invocation,
                "requestBody": {},
                # Recovery is status/watch only until the server reports a
                # terminal observation. It never reconstructs a submit body.
                "submitted": True,
                "statusTerminal": False,
                "recovered": True,
            }
            self._graph_bindings[graph_kind] = binding
        return binding

    def _bound_body(self, action: str, payload: Mapping[str, Any] | None, *,
                    graph_browse: bool = False) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise DriveClientError("request_payload_required")
        connection_id = payload.get("connectionId")
        expected_graph_kind = {
            "graphPrepareBrowse": "browse",
            "graphSubmitBrowse": "browse",
            "graphPrepareAcquire": "acquire",
            "graphSubmitAcquire": "acquire",
        }.get(action)
        graph_kind = expected_graph_kind
        if expected_graph_kind is not None and isinstance(payload.get("graphKind"), str) and payload["graphKind"] != expected_graph_kind:
            raise DriveClientError("graph_kind_mismatch")
        if expected_graph_kind is None and isinstance(payload.get("graphKind"), str):
            graph_kind = payload["graphKind"]
        if action in {"graphStatus", "graphWatch", "graphCancel"}:
            if graph_kind not in {"browse", "acquire"}:
                raise DriveClientError("graph_kind_required")
            binding = self._graph_binding_for_payload(graph_kind, payload, recover=action != "graphCancel")
            if not binding:
                raise DriveClientError("graph_not_prepared")
            if action == "graphCancel":
                idempotency_key = payload.get("idempotencyKey")
                if not isinstance(idempotency_key, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idempotency_key):
                    raise DriveClientError("graph_cancel_idempotency_key_required")
                return {
                    "graphKind": graph_kind,
                    "idempotencyKey": idempotency_key,
                    "__graphTenantId": self.config.tenant_id,
                    "__graphScopeId": binding["scopeId"],
                    "__graphInvocationRef": binding["invocationRef"],
                }
            if action == "graphWatch":
                cursor = payload.get("graphCursor")
                if cursor is None:
                    cursor = binding.get("cursor")
                _validate_graph_cursor(cursor, self.config.tenant_id, binding["scopeId"])
                if not _matches_graph_ticket(cursor, binding) or (
                        "cursor" in binding and not _same_graph_value(cursor, binding["cursor"])):
                    raise DriveClientError("graph_cursor_mismatch")
                return {
                    "graphKind": graph_kind,
                    "__graphCursor": deepcopy(cursor),
                    "__graphTenantId": self.config.tenant_id,
                    "__graphScopeId": binding["scopeId"],
                    "__graphInvocationRef": binding["invocationRef"],
                }
            return {
                "graphKind": graph_kind,
                "__graphTenantId": self.config.tenant_id,
                "__graphScopeId": binding["scopeId"],
                "__graphInvocationRef": binding["invocationRef"],
            }
        if action in {"graphSubmitBrowse", "graphSubmitAcquire"}:
            if graph_kind not in {"browse", "acquire"}:
                raise DriveClientError("graph_kind_required")
            binding = self._graph_binding_for_payload(graph_kind, payload, recover=False)
            if not binding:
                raise DriveClientError("graph_not_prepared")
            if binding.get("cancelPending"):
                raise DriveClientError("graph_reconciliation_required")
            if _graph_ticket_consumed(binding):
                if not binding.get("statusTerminal"):
                    raise DriveClientError("graph_reconciliation_required")
                # The candidate has no generic retry route.  A new prepare is
                # required after reconciliation, which prevents a blind replay
                # of a durable ticket after an unknown network outcome.
                raise DriveClientError("graph_retry_requires_new_prepare")
            return {
                **dict(binding["requestBody"]),
                "__graphTenantId": self.config.tenant_id,
                "__graphScopeId": binding["scopeId"],
                "__graphInvocationRef": binding["invocationRef"],
            }
        if action in {"graphPrepareBrowse", "graphPrepareAcquire"}:
            kind = "browse" if action == "graphPrepareBrowse" else "acquire"
            existing = self._graph_bindings.get(kind)
            if existing and existing.get("statusTerminal") is not True:
                raise DriveClientError("graph_reconciliation_required")
            base_action = "browse" if graph_kind == "browse" else "acquire"
            body = self._bound_body(base_action, payload, graph_browse=kind == "browse")
            return {**body, "__graphKind": graph_kind}
        if graph_kind is not None:
            raise DriveClientError("graph_action_unsupported")

        retained_artifact_id = payload.get("retainedArtifactId")
        explicit_artifact_id = payload.get("artifactId") if retained_artifact_id is None else None
        artifact_id = retained_artifact_id or explicit_artifact_id
        if action in {"inspect", "verifiedRead", "verify", "materialize", "release", "delete"}:
            if "retainedArtifactId" in payload and "artifactId" in payload:
                raise DriveClientError("artifact_id_invalid")
            if not isinstance(artifact_id, str) or not _valid_opaque_artifact_id(artifact_id):
                raise DriveClientError("artifact_id_invalid")
            if action not in {"release", "delete"} and artifact_id in self._retired:
                raise DriveClientError("unknown_artifact_reference")
            # Explicit artifactId is the reload path and is authorized by the
            # Engine owner scope. Only an in-process retainedArtifactId needs a
            # selected connection binding in this diagnostic client.
            if retained_artifact_id is not None:
                if not isinstance(connection_id, str) or connection_id not in self._connection_ids:
                    raise DriveClientError("unknown_connection_reference")
                if artifact_id not in self._artifact_ids.get(connection_id, set()):
                    raise DriveClientError("unknown_artifact_reference")
            body = {"__routeArtifactId": artifact_id}
            if action in {"verify", "materialize", "release", "delete"}:
                purpose = payload.get("purpose")
                if not isinstance(purpose, str) or not purpose or len(purpose) > 128:
                    raise DriveClientError("artifact_access_purpose_invalid")
                body["purpose"] = purpose
            if action == "materialize":
                output_path = payload.get("relativeOutputPath")
                if not isinstance(output_path, str) or not output_path or len(output_path) > 4096:
                    raise DriveClientError("materialize_output_path_invalid")
                body["relativeOutputPath"] = output_path
            if action in {"release", "delete"}:
                key = payload.get("idempotencyKey")
                if not isinstance(key, str) or not key or len(key) > 256:
                    raise DriveClientError("idempotency_key_invalid")
                body["idempotencyKey"] = key
            for key in ("sessionId", "correlationId", "traceparent"):
                value = payload.get(key)
                if value is not None:
                    if not isinstance(value, str) or not value or len(value) > 256:
                        raise DriveClientError("artifact_access_context_invalid")
                    body[key] = value
            return body

        if not isinstance(connection_id, str) or connection_id not in self._connection_ids:
            raise DriveClientError("unknown_connection_reference")
        body: dict[str, Any] = {"connectionId": connection_id, "ownerScope": self.config.owner_scope}
        if action == "collections":
            return body
        if action == "browse":
            # The UI may use friendly labels, but the wire contract is the
            # provider-neutral CloudBrowseRequest nested under Location.
            location_kind = payload.get("locationKind")
            if location_kind is None:
                view = payload.get("view", "my-drive")
                location_kind = {
                    "my-drive": "my_drive_root",
                    "shared-with-me": "shared_with_me",
                    "shared-drives": "shared_drives",
                    "shared-drive-folder": "folder",
                }.get(view)
            if not isinstance(location_kind, str) or location_kind not in {
                "my_drive_root", "shared_with_me", "shared_drives", "shared_drive", "folder"
            }:
                raise DriveClientError("browse_location_invalid")
            location: dict[str, Any] = {"locationKind": location_kind}
            for key in ("locationRef", "driveId"):
                value = payload.get(key)
                if value is not None:
                    if not isinstance(value, str) or not value or len(value) > 4096:
                        raise DriveClientError("browse_location_invalid")
                    location[key] = value
            page_size = payload.get("pageSize")
            if page_size is not None:
                try:
                    page_size = int(page_size)
                except (TypeError, ValueError) as exc:
                    raise DriveClientError("browse_page_size_invalid") from exc
                if not 1 <= page_size <= 1000:
                    raise DriveClientError("browse_page_size_invalid")
                location["pageSize"] = page_size
            continuation = payload.get("continuationToken")
            if continuation is not None:
                if not isinstance(continuation, str) or not continuation.strip() or len(continuation) > 4096:
                    raise DriveClientError("continuation_token_invalid")
                location["continuationToken"] = continuation
            if location_kind in {"folder", "shared_drive"} and not location.get("locationRef"):
                raise DriveClientError("browse_location_reference_required")
            body = {"connectionId": connection_id, "location": location}
            if continuation is not None:
                self._browse_chain_for(body, payload, graph=graph_browse)
            if location_kind in {"folder", "shared_drive"}:
                seen = self._browse_locations.get((connection_id, location["locationRef"]))
                if (not seen or seen[0] != location_kind
                        or "driveId" in location and location["driveId"] != seen[1]):
                    raise DriveClientError("browse_location_invalid")
            elif "locationRef" in location or "driveId" in location:
                raise DriveClientError("browse_location_invalid")
            return body
        if action == "revoke":
            return {"connectionId": connection_id}
        if action == "acquire":
            # Request aliases must all name one observed selector. A provider
            # asset ID seen in a listing grants no acquisition authority.
            aliases = [payload[key] for key in ("selectionRef", "opaqueSelectionRef", "assetId") if key in payload]
            selection_ref = aliases[0] if aliases else None
            if (not isinstance(selection_ref, str) or any(ref != selection_ref for ref in aliases)
                    or selection_ref not in self._selection_refs.get(connection_id, set())):
                raise DriveClientError("unknown_asset_reference" if payload.get("assetId") is not None else "unknown_selection_reference")
            maximum_bytes = payload.get("maximumBytes")
            if maximum_bytes is None:
                raise DriveClientError("maximum_bytes_required")
            try:
                maximum_bytes = int(maximum_bytes)
            except (TypeError, ValueError) as exc:
                raise DriveClientError("maximum_bytes_invalid") from exc
            if maximum_bytes <= 0:
                raise DriveClientError("maximum_bytes_invalid")
            maximum_duration = payload.get("maximumDurationSeconds", 3600)
            try:
                maximum_duration = int(maximum_duration)
            except (TypeError, ValueError) as exc:
                raise DriveClientError("maximum_duration_invalid") from exc
            if not 1 <= maximum_duration <= 3600:
                raise DriveClientError("maximum_duration_invalid")
            artifact_id = payload.get("artifactId")
            if not isinstance(artifact_id, str) or not artifact_id:
                raise DriveClientError("artifact_id_required")
            # Don't publish a source the read and cleanup routes cannot address.
            if not _valid_opaque_artifact_id(artifact_id):
                raise DriveClientError("artifact_id_invalid")
            if artifact_id in self._retired:
                raise DriveClientError("unknown_artifact_reference")
            if artifact_id in self._pending_receipts:
                raise DriveClientError("graph_reconciliation_required")
            publication = payload.get("publication")
            if not isinstance(publication, Mapping):
                raise DriveClientError("publication_required")
            body = {
                "connectionId": connection_id,
                "selectionRef": selection_ref,
                "maximumBytes": maximum_bytes,
                "artifactId": {"value": artifact_id},
                "publication": _validated_publication(publication),
                "maximumDurationSeconds": maximum_duration,
            }
            return body
        collection_ref = payload.get("collectionRef")
        if not isinstance(collection_ref, str) or collection_ref not in self._collection_ids.get(connection_id, set()):
            raise DriveClientError("unknown_collection_reference")
        body["collectionRef"] = collection_ref
        return body

    def _require_source_recheck(self, artifact: str, source: _SourceReceipt | None, epoch: int) -> None:
        """Settle a failed check under the read lock, including concurrent server copies."""
        if epoch != self._binding_epoch or source is None or self._source_receipts.get(artifact) is not source:
            return
        self._iso_rechecks.add(artifact)
        if self._verified_graph_source is source:
            self._verified_graph_source = None
        # An overlapping read may already have received its final matching
        # inspection. It must not clear this failure as it closes.
        active = self._active_read
        if active is not None and self._artifact_checks.get(active) == (epoch, artifact):
            active._stop("engine_verified_read_source_changed")

    def _iso_eligible(self, artifact: str, source: _SourceReceipt) -> bool:
        return (artifact not in self._iso_rechecks
                and (source.publication_revision or self._verified_graph_source is source))

    def _iso_source_current(self) -> bool:
        """Check the original receipt, including the gap after the final Engine response."""
        with self._read_lock:
            if self._active_iso is None:
                return False
            artifact, source = self._active_iso
            owner = source.connection
            return (owner in self._connection_ids and artifact in self._artifact_ids.get(owner, ())
                    and artifact not in self._pending_receipts and artifact not in self._retired
                    and (self._binding_epoch, artifact) not in self._artifact_cleanups.values()
                    and self._source_receipts.get(artifact) is source
                    and self._iso_eligible(artifact, source))

    def _inspect_iso(self, action: str, payload: Mapping[str, Any] | None, operation: Mapping[str, str],
                     control: VerifiedReadControl) -> dict[str, Any]:
        """Ask the authenticated Engine to inspect an ISO. Never acquire on behalf of this action."""
        def refused(reason: str) -> dict[str, Any]:
            return {"action": action, "isSuccess": False, "reasonCodes": [reason]}

        if (not isinstance(payload, Mapping) or set(payload) != {"connectionId", "retainedArtifactId"}
                or not all(isinstance(x, str) and x for x in payload.values())):
            return refused("catalog_publication_required")
        artifact = payload["retainedArtifactId"]
        owner = payload["connectionId"]
        with self._read_lock:
            source = self._source_receipts.get(artifact)
            if (source is None or source.revision is None or not source.size
                    or not self._iso_eligible(artifact, source)
                    or source.connection != owner or not _valid_opaque_artifact_id(artifact)):
                return refused("catalog_publication_required")
            self._active_iso = (artifact, source)
            epoch = self._binding_epoch
        binding = "publicationRevision" if source.publication_revision else "graphContent"
        def valid_route(route, name):
            return (route.get("operationId") == f"media.dicom.verified-{name}.read"
                    and route["method"] == "POST" and route["path"].count("{artifactId}") == 1)

        check = None
        catalog = operation
        if action == "dicomFrame":
            from frame_check import FrameCheck
            if not valid_route(operation, "frame") or not self._has_operation("dicomCatalog"):
                return refused("capability_unavailable")
            catalog = self._operation("dicomCatalog")
        if (not valid_route(catalog, "catalog") or not self._has_operation("inspect")
                or not self.config.certificate_sha256 or urllib.parse.urlsplit(self.config.base_url).scheme != "https"):
            return refused("capability_unavailable")

        try:
            identity = self._operation("whoAmI")
        except DriveClientError:
            return refused("capability_unavailable")
        if (identity.get("operationId") != "auth.whoami" or identity.get("visibility") != "stable"
                or identity["method"] != "GET" or not identity["path"].isascii()
                or hashlib.sha256(identity["path"].encode("ascii")).hexdigest() != _WHOAMI_PATH_SHA256):
            return refused("capability_unavailable")

        route = {"__routeArtifactId": artifact}
        inspect = self._operation("inspect")
        bindings = None
        if self.config.catalog_token is not None:
            from reader_binding import ReaderBindings, reviewed
            if (not reviewed("inspect", inspect) or not reviewed("dicomCatalog", catalog)
                    or action == "dicomFrame" and (not self.config.frame_token or not reviewed(action, operation))):
                return refused("capability_unavailable")
            bindings = ReaderBindings()

        def authenticated(slot: str) -> bool:
            if not self._iso_source_current():
                return False
            # With one credential the original tenant observation covers all calls.
            if bindings is None and slot != "inspect":
                return True
            result = self._request("GET", identity["path"], body=None, query={}, read_control=control,
                                   identity_only=True, **({"identity_slot": slot} if bindings else {}))
            return (result.get("httpStatus") == 200 and result.get("tenantId") == self.config.tenant_id
                    and (bindings is None or bindings.matches(slot, result.get("observation")))
                    and self._iso_source_current())

        def unchanged() -> bool:
            if not self._iso_source_current() or inspect["method"] != "GET":
                return False
            matched = False
            try:
                raw = self._request("GET", self._path(inspect["path"], "inspect", route),
                                    query={"purpose": "drive-diagnostics.inspect"}, body=None, read_control=control)
                if raw.get("httpStatus") == 200:
                    item = self._normalize_published_shape("inspect", raw, request=route,
                                                           tenant_id=self.config.tenant_id)
                    matched = item.get("isSuccess") is True and source.matches(item)
                return matched and self._iso_source_current()
            finally:
                # An interrupted inspection leaves the source unconfirmed.
                # Preserve the transport error and invalidate only this receipt.
                if not matched:
                    with self._read_lock:
                        self._require_source_recheck(artifact, source, epoch)

        if action == "dicomFrame":
            check = FrameCheck(self.config.tenant_id, artifact, source.revision, source.digest)
        try:
            # A retained revision identifies content, not the tenant of the current bearer.
            # Use this client's immutable credentials and the same read slot and deadline.
            if not authenticated("inspect") or not unchanged() or not authenticated("dicomCatalog"):
                return refused("catalog_source_unavailable")
            received = self._request("POST", self._path(catalog["path"], "dicomCatalog", route),
                                     body={"revision": source.revision, "sourceSha256": source.digest},
                                     query={}, catalog_source=(artifact, source), read_control=control,
                                     select_member=check.select if check else None)
            if received.get("isSuccess") is not True:
                return refused("catalog_read_refused")
            if not authenticated("dicomCatalog") or not unchanged():
                return refused("catalog_source_unavailable")
            if check:
                body = check.request()
                if body is None:
                    return refused("frame_member_unavailable")
                if not authenticated("dicomFrame"):
                    return refused("catalog_source_unavailable")
                received = self._request("POST", self._path(operation["path"], action, route),
                                         body=body, query={}, catalog_source=(artifact, source),
                                         read_control=control, frame_check=check)
                if received.get("isSuccess") is not True:
                    return refused("frame_read_refused")
                if (not authenticated("dicomFrame") or not unchanged()
                        or (bindings is not None and not authenticated("inspect"))):
                    return refused("catalog_source_unavailable")
                return {"action": action, "isSuccess": True, "reasonCodes": [],
                        "sourceBinding": binding, "diagnosticOnly": True,
                        "openVerified": False, "frameDeliveryVerified": True, "displayVerified": False}
            if bindings and not authenticated("inspect"):
                return refused("catalog_source_unavailable")
        except DriveClientError:
            return refused("catalog_transport_failed" if check is None else "frame_transport_failed")
        finally:
            if check:
                check.close()
        # No arbitrary response fields, identifiers, member names, UIDs or bytes cross the UI boundary.
        return {"action": "dicomCatalog", "isSuccess": True, "reasonCodes": [],
                "sourceBinding": binding, "diagnosticOnly": True,
                "openVerified": False, "pixelsDecoded": False, "displayVerified": False,
                "reportedMetadataComplete": True,
                **{k: received[k] for k in ("inventoryEntryCount", "memberCount", "instanceCount", "studyCount")}}

    def _medical_response(self, response: http.client.HTTPResponse, connection: http.client.HTTPSConnection,
                          binding: tuple[str, _SourceReceipt], control: VerifiedReadControl,
                          select_member, frame_check) -> dict[str, Any]:
        from catalog_cli import MAX_CATALOG_BYTES, CatalogCliError, summarize_catalog

        refused = {"isSuccess": False}
        media_type, limit = _CATALOG_MEDIA_TYPE, MAX_CATALOG_BYTES
        if frame_check:
            from frame_check import MAX_FRAME_BYTES
            media_type, limit = _FRAME_MEDIA_TYPE, MAX_FRAME_BYTES
            if (response.getheader("Pragma", "").strip().lower() != "no-cache"
                    or response.getheader("X-Content-Type-Options", "").strip().lower() != "nosniff"):
                return refused
        deadline = control._deadline
        length = response.getheader("Content-Length")
        if (response.status != 200 or response.getheader("Content-Type", "").lower() != media_type
                or response.getheader("Cache-Control", "").lower().strip() != "no-store"
                or response.getheader("Content-Range") is not None
                or response.getheader("Transfer-Encoding") is not None
                or response.getheader("Content-Encoding") is not None
                or not length or not re.fullmatch(r"[1-9][0-9]{0,7}", length) or int(length) > limit):
            return refused
        artifact, source = binding
        data = bytearray()
        try:
            # read1 limits a slow peer to one underlying read per deadline check.
            remaining = int(length)
            # One ticket reports one response length. A catalog used to select
            # a frame is preparatory, so only the later frame reports progress.
            report_progress = select_member is None
            if report_progress:
                control._record(0, remaining)
            while remaining:
                budget = control._remaining()
                if connection.sock is not None:
                    connection.sock.settimeout(min(budget, self.timeout))
                block = response.read1(min(remaining, 65536))
                if not block or len(block) > remaining:
                    return refused
                data.extend(block)
                remaining -= len(block)
                if report_progress:
                    control._record(len(data), int(length))
            if time.monotonic() >= deadline or response.read(1):
                return refused
            if frame_check:
                return {"isSuccess": frame_check.verify(data, control._remaining)}
            counts = summarize_catalog(data, artifact, source.revision, source.digest, complete_only=True,
                                       on_complete=select_member)
            return {"isSuccess": True, **counts} if time.monotonic() < deadline else refused
        except CatalogCliError:
            return refused
        finally:
            data.clear()


    def acquire_for_ticket(self, payload: Mapping[str, Any], control: VerifiedReadControl) -> dict[str, Any]:
        """Expose only a completed publication or bounded reasons to the local polling UI."""
        # Reject limits the browser cannot compare exactly before starting a
        # side effect. The publication revision remains an Int64 inside the bridge.
        limit = str(payload.get("maximumBytes", ""))
        if not re.fullmatch(r"[0-9]{1,32}", limit) or not 0 < int(limit) < 1 << 53:
            return {"action": "acquire", "isSuccess": False, "reasonCodes": ["maximum_bytes_invalid"]}
        try:
            result = self.execute("acquire", payload, read_control=control)
        except DriveClientError as error:
            # Local validation and transport errors have a fixed public vocabulary.
            return {"action": "acquire", "isSuccess": False, "reasonCodes": [str(error)]}
        if result.get("isSuccess") is not True:
            reasons = [code for code in result.get("reasonCodes", []) if code in _ACQUIRE_FAILURE_CODES]
            return {"action": "acquire", "isSuccess": False,
                    "reasonCodes": reasons or ["diagnostic_request_failed"],
                    **({"connectionChanged": True} if result.get("connectionChanged") is True else {})}
        record = result["publication"]
        return {"action": "acquire", "isSuccess": True, "reasonCodes": [],
                "retainedArtifactId": result["retainedArtifactId"], "byteSize": record["byteSize"],
                "contentSha256": record["contentSha256"]}

    def _submit_acquire(self, method: str, path: str, query: Mapping[str, str],
                        body: Mapping[str, Any], *, epoch: int, listing_epoch: int | None,
                        graph_ticket: Mapping[str, Any] | None,
                        graph_route: Mapping[str, Any] | None,
                        control: VerifiedReadControl | None) -> dict[str, Any]:
        # Both retained acquisition routes execute inline before sending headers.
        # Only a submitted graph has an Engine cancellation endpoint.
        seconds = body.get("maximumDurationSeconds")
        if type(seconds) is not int or not 1 <= seconds <= 3600:
            raise DriveClientError("maximum_duration_invalid")
        control = control or VerifiedReadControl()
        graph = graph_route is not None
        with self._read_lock:
            if epoch != self._binding_epoch:
                raise DriveClientError("connection_binding_changed")
            if self._stopping or self._inline_wait is not None:
                raise DriveClientError("graph_submit_unavailable" if graph else "acquire_unavailable")
            if not graph and listing_epoch != self._selection_epochs.get(body["connectionId"], 0):
                raise DriveClientError("browse_listing_changed")
            if body["selectionRef"] not in self._selection_refs.get(body["connectionId"], set()):
                raise DriveClientError("unknown_selection_reference")
            # Claim the wait and consume its one-shot ticket together. A local
            # refusal must leave the original graph available for submission.
            if graph:
                binding = self._checked_submission("acquire", graph_route, body, graph_ticket)
                artifact = _canonical_artifact_value(body.get("artifactId"))
                if (not artifact or artifact in self._retired or artifact in self._source_receipts
                        or artifact in self._pending_receipts):
                    raise DriveClientError("graph_binding_mismatch")
            control._begin(self.timeout + seconds)
            if graph:
                # A missing response cannot establish whether Engine published.
                self._pending_receipts[artifact] = (binding["connectionId"], binding["invocationRef"])
                binding["submitted"] = True
                binding["statusTerminal"] = False
            self._inline_wait = control
            self._inline_graph = graph
        try:
            return self._request(method, path, query=query, body=body, expect_binary=False, read_control=control)
        finally:
            with self._read_lock:
                self._inline_wait = None
                self._inline_graph = self._graph_sent = False
                stopped = control._finish()
            if stopped:
                reason = "engine_request_timeout" if stopped == "engine_verified_read_timeout" else "engine_request_interrupted"
                raise DriveClientError(reason) from None

    def _request(self, method: str, path: str, *, query: Mapping[str, str], body: Mapping[str, Any] | None,
                 callback_text: bool = False, expect_binary: bool = False,
                 catalog_source: tuple[str, _SourceReceipt] | None = None,
                 select_member=None, frame_check=None, identity_only: bool = False,
                 identity_slot: str | None = None,
                 read_control: VerifiedReadControl | None = None) -> dict[str, Any]:
        # A socket timeout is an inactivity limit. Slow headers or body
        # fragments must not keep an ordinary JSON or callback request alive.
        own_deadline = read_control is None and not expect_binary
        if own_deadline:
            read_control = VerifiedReadControl()
            read_control._begin(min(self.timeout, 30.0) if catalog_source is not None else self.timeout)
            with self._read_lock:
                if self._stopping:
                    raise DriveClientError("engine_request_interrupted")
                self._requests.add(read_control)
        try:
            return self._exchange(method, path, query=query, body=body, callback_text=callback_text,
                                  expect_binary=expect_binary, catalog_source=catalog_source, identity_only=identity_only,
                                  select_member=select_member, frame_check=frame_check, read_control=read_control,
                                  identity_slot=identity_slot)
        finally:
            if own_deadline:
                with self._read_lock:
                    self._requests.remove(read_control)
                    stopped = read_control._finish()
                if stopped:
                    reason = "engine_request_timeout" if stopped == "engine_verified_read_timeout" else "engine_request_interrupted"
                    raise DriveClientError(reason) from None

    def _reader_credential(self, method, path, identity_slot, catalog_source, frame_check):
        # Only the two diagnostic POSTs and their pinned identity reads can
        # select a dedicated reader. The browser never chooses a slot or URL.
        if identity_slot is not None:
            if (method != "GET" or catalog_source is not None or not path.isascii()
                    or hashlib.sha256(path.encode("ascii")).hexdigest() != _WHOAMI_PATH_SHA256):
                raise DriveClientError("invalid_reader_route")
            slot = identity_slot
        else:
            from reader_binding import reviewed
            slot = "dicomFrame" if frame_check is not None else "dicomCatalog"
            operation = self._operation(slot)
            artifact, source = catalog_source
            active = self._active_iso
            if (method != "POST" or not reviewed(slot, operation) or not _valid_opaque_artifact_id(artifact)
                    or path != self._path(operation["path"], slot, {"__routeArtifactId": artifact})
                    or active is None or active[0] != artifact or active[1] is not source):
                raise DriveClientError("invalid_reader_route")
        token = {"inspect": self.config.bearer_token, "dicomCatalog": self.config.catalog_token,
                 "dicomFrame": self.config.frame_token}.get(slot)
        if not token:
            raise DriveClientError("invalid_reader_route")
        return token

    def _exchange(self, method: str, path: str, *, query: Mapping[str, str], body: Mapping[str, Any] | None,
                 callback_text: bool = False, expect_binary: bool = False,
                 catalog_source: tuple[str, _SourceReceipt] | None = None,
                 select_member=None, frame_check=None, identity_only: bool = False,
                 identity_slot: str | None = None,
                 read_control: VerifiedReadControl | None = None) -> dict[str, Any]:
        watchdog = body_timer = None
        response = None

        def remaining() -> float:
            return min(self.timeout, read_control._remaining()) if read_control else self.timeout

        def constrain_socket() -> None:
            nonlocal watchdog
            if read_control is None:
                return
            budget = remaining()
            sock = getattr(connection, "sock", None)
            if sock is None and catalog_source is not None:
                raise DriveClientError("engine_unreachable")
            if sock is not None:
                if watchdog is None and isinstance(sock, socket.socket):
                    watchdog = read_control._attach(sock)
                sock.settimeout(budget)

        base = self.config.base_url.rstrip("/")
        url = base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else None
        if frame_check:
            from frame_check import MAX_REQUEST_BYTES
            if not encoded or len(encoded) > MAX_REQUEST_BYTES:
                raise DriveClientError("frame_request_invalid")
        parsed = urllib.parse.urlsplit(url)
        connection: http.client.HTTPConnection | http.client.HTTPSConnection | None = None
        try:
            if parsed.scheme == "https":
                context = ssl.create_default_context()
                connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=remaining(),
                                                         context=context)
            else:
                connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=remaining())
            if read_control is not None and hasattr(connection, "connect"):
                _connect_read(connection, read_control)
            elif parsed.scheme == "https":
                connection.connect()
            if parsed.scheme == "https":
                peer_certificate = connection.sock.getpeercert(binary_form=True) if connection.sock is not None else None
                if not peer_certificate:
                    raise DriveClientError("engine_certificate_pin_unavailable")
                expected_pin = (self.config.certificate_sha256 or "").lower()
                if expected_pin and hashlib.sha256(peer_certificate).hexdigest() != expected_pin:
                    raise DriveClientError("engine_certificate_pin_mismatch")
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            token = self.config.bearer_token
            if identity_slot is not None or (catalog_source is not None and self.config.catalog_token is not None):
                if (query or callback_text or expect_binary or identity_only != (identity_slot is not None)
                        or identity_only != (body is None) or not self._iso_source_current()
                        or read_control is None or read_control is not self._active_read):
                    raise DriveClientError("invalid_reader_route")
                token = self._reader_credential(method, path, identity_slot, catalog_source, frame_check)
            headers = {
                "Accept": "text/plain" if callback_text else "application/json",
                "Authorization": f"Bearer {token}",
                _CONSUMER_HEADER: self.config.consumer_id,
            }
            if catalog_source is not None:
                headers["Accept"] = _FRAME_MEDIA_TYPE if frame_check else _CATALOG_MEDIA_TYPE
            if catalog_source is not None or identity_only:
                headers["Cache-Control"] = "no-store"
            if encoded is not None:
                headers["Content-Type"] = "application/json"
            constrain_socket()
            connection.request(method, target, body=encoded, headers=headers)
            constrain_socket()
            with self._read_lock:
                inline = read_control is not None and read_control is self._inline_wait
                if inline:
                    connection.sock.settimeout(read_control._remaining())
                    self._graph_sent = self._inline_graph
            response = connection.getresponse()
            if inline:
                body_timer = read_control._limit_body(self.timeout)
            if catalog_source is not None:
                try:
                    remaining()
                    return self._medical_response(response, connection, catalog_source, read_control,
                                                  select_member, frame_check)
                finally:
                    response.close()
                    response = None
            if 300 <= response.status < 400:
                return {"isSuccess": False, "reasonCodes": ["engine_redirect_forbidden"]}
            if expect_binary:
                if response.status >= 400:
                    return {"isSuccess": False, "reasonCodes": ["engine_http_error"], "httpStatus": response.status}
                return self._read_verified_response(connection, response, read_control)
            return self._read_control_response(response, callback_text, identity_only=identity_only,
                                               identity_slot=identity_slot)
        except DriveClientError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            if read_control is not None and isinstance(exc, TimeoutError):
                read_control._stop("engine_verified_read_timeout")
            raise DriveClientError("engine_unreachable") from exc
        finally:
            if body_timer is not None:
                body_timer.cancel()
                body_timer.join()
            if watchdog is not None:
                read_control._detach(watchdog)
            try:
                if response is not None and hasattr(response, "close"):
                    response.close()
            finally:
                if connection is not None:
                    connection.close()

    def _read_control_response(self, response: http.client.HTTPResponse, callback_text: bool, *,
                               identity_only: bool = False, identity_slot: str | None = None) -> dict[str, Any]:
        # A bounded HTTPResponse.read(n) can return a valid JSON prefix at
        # early EOF without raising IncompleteRead. Check framing before a
        # callback, page, or publication can authorize new local state.
        invalid = {"isSuccess": False, "reasonCodes": ["engine_invalid_response"]}
        oversized = {"isSuccess": False, "reasonCodes": ["engine_response_too_large"]}
        if identity_only and (response.status != 200 or response.getheader("Content-Encoding") is not None
                              or not re.fullmatch(r'application/json(?:\s*;\s*charset=(?:utf-8|"utf-8"))?',
                                                  response.getheader("Content-Type", "").strip().lower())):
            return invalid
        if response.status == 206 or response.getheader("Content-Range") is not None:
            return invalid
        length = response.getheader("Content-Length")
        transfer = response.getheader("Transfer-Encoding")
        if transfer is not None and (length is not None or transfer.lower() != "chunked" or not response.chunked):
            return invalid
        if length is not None:
            # Duplicate fields are comma-joined by http.client. Reject those
            # and non-decimal lengths without converting unbounded integers.
            length = length.strip(" \t")
            if not re.fullmatch(r"[0-9]+", length):
                return invalid
            length = length.lstrip("0") or "0"
            if len(length) > len(str(_MAX_RESPONSE_BYTES)) or int(length) > _MAX_RESPONSE_BYTES:
                return oversized
        data = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(data) > _MAX_RESPONSE_BYTES:
            return oversized
        if length is not None and length != str(len(data)):
            return invalid
        if response.status >= 400:
            return _project_http_error(data, response.status)
        if callback_text:
            # Never relay provider or Engine bodies into the browser or logs.
            valid = (response.status == 200
                     and response.getheader("Content-Type", "").split(";", 1)[0] == "text/plain"
                     and data == b"Cloud sign-in complete\n\nYou can return to the app.\n")
            return {"isSuccess": valid}
        return self._parse_response(data, response.status, identity_only=identity_only, identity_slot=identity_slot)

    def _read_bound_artifact(self, route: Mapping[str, Any], operation: Mapping[str, str],
                             query: Mapping[str, str], receipt: _SourceReceipt | None,
                             control: VerifiedReadControl, epoch: int) -> tuple[dict[str, Any], _SourceReceipt | None]:
        """A discard-only read proves bytes, never a seekable lease or a successful open."""
        def failure(reason: str) -> tuple[dict[str, Any], None]:
            return {"action": "verifiedRead", "isSuccess": False, "reasonCodes": [reason]}, None

        if not self._has_operation("inspect"):
            return failure("capability_unavailable")
        inspect = self._operation("inspect")
        path = self._path(inspect["path"], "inspect", route)

        artifact = route["__routeArtifactId"]

        def current() -> bool:
            with self._read_lock:
                return (control in self._artifact_checks and epoch == self._binding_epoch
                        and artifact not in self._retired and artifact not in self._pending_receipts
                        and self._source_receipts.get(artifact) is receipt)

        def observe() -> dict[str, Any]:
            if not current():
                return {}
            raw = self._request(inspect["method"], path, query=query, body=None, read_control=control)
            if raw.get("httpStatus") != 200:
                return {}
            return self._normalize_published_shape("inspect", raw, request=route, tenant_id=self.config.tenant_id)

        before = observe()
        if before.get("isSuccess") is not True:
            return failure("engine_verified_read_inspection_failed")
        if receipt is not None and not receipt.matches(before):
            return failure("engine_verified_read_source_changed")
        if receipt is not None and receipt.revision is None:
            # The graph pins bytes only. Preserve the first matching observed
            # revision even when the stream fails and the operation is retried.
            observed = _SourceReceipt(receipt.connection, receipt.digest, receipt.size, int(before["revision"]))
            with self._read_lock:
                if not current() or not self._bind_source(before["artifactId"], observed):
                    return failure("engine_verified_read_source_changed")
                receipt = observed
        if not current():
            return failure("engine_verified_read_source_changed")
        if not 0 < before["sizeBytes"] <= _MAX_VERIFIED_READ_BYTES:
            return failure("engine_verified_read_size_invalid")
        control._record(0, before["sizeBytes"])
        result = self._request(operation["method"], self._path(operation["path"], "verifiedRead", route),
                               query=query, body=None, expect_binary=True, read_control=control)
        if result.get("isSuccess") is not True:
            return {"action": "verifiedRead", "isSuccess": False,
                    "reasonCodes": _failure_reason_codes(result) or ["engine_verified_read_refused"]}, None
        if (type(result.get("verifiedBytesRead")) is not int or result["verifiedBytesRead"] != before["sizeBytes"]
                or result.get("contentSha256") != before["contentSha256"]):
            return failure("engine_verified_read_integrity_mismatch")
        try:
            after = observe()
        except DriveClientError:
            return failure("engine_verified_read_inspection_failed")
        if after.get("isSuccess") is not True:
            return failure("engine_verified_read_inspection_failed")
        if after != before or not current():
            return failure("engine_verified_read_source_changed")
        # An explicit reload after restart can diagnose the current bytes.
        # It cannot issue a retained handle or reconstruct acquisition evidence.
        binding = ("inspectionOnly" if receipt is None else
                   "publicationRevision" if receipt.publication_revision else "graphContent")
        diagnostic = {"action": "verifiedRead", "isSuccess": True, "reasonCodes": [],
                      "diagnosticOnly": True, "openVerified": False, "sourceBinding": binding,
                      "acquisitionRevisionVerified": binding == "publicationRevision",
                      "revision": before["revision"], "contentSha256": before["contentSha256"],
                      "verifiedBytesRead": before["sizeBytes"]}
        if receipt is not None:
            diagnostic["artifactId"] = before["artifactId"]
        return diagnostic, receipt

    def _read_verified_response(self, connection: http.client.HTTPConnection | http.client.HTTPSConnection,
                                response: Any, control: VerifiedReadControl | None = None) -> dict[str, Any]:
        content_type = response.getheader("Content-Type", "").split(";", 1)[0]
        if (response.status != 200 or content_type != "application/octet-stream"
                or response.getheader("Content-Range") is not None
                or response.getheader("Transfer-Encoding") is not None
                or response.getheader("Content-Encoding") is not None):
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_refused"]}
        raw_length = response.getheader("Content-Length")
        if not isinstance(raw_length, str) or not re.fullmatch(r"[0-9]+", raw_length.strip()):
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_content_length_required"]}
        digits = raw_length.strip().lstrip("0") or "0"
        if len(digits) > len(str(_MAX_VERIFIED_READ_BYTES)):
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_size_invalid"]}
        declared_length = int(digits)
        if not 0 < declared_length <= _MAX_VERIFIED_READ_BYTES:
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_size_invalid"]}

        if control is not None and declared_length != control.progress[1]:
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_integrity_mismatch"]}
        deadline = control._deadline if control is not None else time.monotonic() + _VERIFIED_READ_DEADLINE_SECONDS
        read = response.read1 if isinstance(response, http.client.HTTPResponse) else response.read
        digest = hashlib.sha256()
        remaining = declared_length
        count = 0
        while remaining:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                return {"isSuccess": False, "reasonCodes": ["engine_verified_read_timeout"]}
            socket = getattr(connection, "sock", None)
            if socket is not None and hasattr(socket, "settimeout"):
                socket.settimeout(min(timeout, self.timeout))
            try:
                if control is not None:
                    control._remaining()
                chunk = read(min(_VERIFIED_READ_CHUNK_BYTES, remaining + 1))
            except TimeoutError:
                return {"isSuccess": False, "reasonCodes": ["engine_verified_read_timeout"]}
            if not isinstance(chunk, bytes):
                return {"isSuccess": False, "reasonCodes": ["engine_verified_read_invalid_body"]}
            if not chunk:
                return {"isSuccess": False, "reasonCodes": ["engine_verified_read_incomplete"]}
            if len(chunk) > remaining:
                return {"isSuccess": False, "reasonCodes": ["engine_verified_read_overrun"]}
            digest.update(chunk)
            count += len(chunk)
            remaining -= len(chunk)
            if control is not None:
                control._record(count, declared_length)

        # A compliant HTTPResponse honors Content-Length, while a test or
        # alternate transport may expose an extra byte.  Reject either case.
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_timeout"]}
        socket = getattr(connection, "sock", None)
        if socket is not None and hasattr(socket, "settimeout"):
            socket.settimeout(min(timeout, self.timeout))
        try:
            extra = response.read(1)
        except TimeoutError:
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_timeout"]}
        if time.monotonic() >= deadline:
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_timeout"]}
        if not isinstance(extra, bytes):
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_invalid_body"]}
        if extra:
            return {"isSuccess": False, "reasonCodes": ["engine_verified_read_overrun"]}
        # The diagnostic harness proves the bounded read without returning
        # patient bytes to the browser or storing them.
        return {"isSuccess": True, "verifiedBytesRead": count, "contentSha256": digest.hexdigest()}

    @staticmethod
    def _parse_response(data: bytes, status: int, *, identity_only: bool = False,
                        identity_slot: str | None = None) -> dict[str, Any]:
        if not data:
            return {"isSuccess": False, "reasonCodes": ["engine_empty_response"], "httpStatus": status}
        try:
            parsed = _load_reply(data)
        except (ValueError, RecursionError):
            return {"isSuccess": False, "reasonCodes": ["engine_invalid_response"], "httpStatus": status}
        if not isinstance(parsed, dict):
            return {"isSuccess": False, "reasonCodes": ["engine_invalid_response"], "httpStatus": status}
        if identity_only:
            # Match the Engine SDK's closed WhoAmI response before adding transport fields.
            # Raw principal, session and role information never leaves this boundary.
            tenant = parsed.get("tenantId")
            if (not parsed.keys() <= {"principal", "role", "scopes", "issuedAtUtc", "expiresAtUtc",
                                      "lastUsedAtUtc", "instanceId", "sessionId", "tenantId"}
                    or not isinstance(tenant, str) or not tenant
                    or re.search(r"[\s\x00-\x1f\x7f-\x9f\ud800-\udfff]", tenant)
                    or len(tenant.encode("utf-8")) > 256):
                return {"isSuccess": False, "reasonCodes": ["engine_invalid_response"]}
            if identity_slot is not None:
                from reader_binding import observe
                return {"httpStatus": status, "tenantId": tenant, "observation": observe(identity_slot, parsed)}
            return {"httpStatus": status, "tenantId": tenant}
        parsed["httpStatus"] = status
        return parsed

    @staticmethod
    def _sanitize(action: str, result: Mapping[str, Any], *, selected_connection: str | None = None) -> dict[str, Any]:
        output: dict[str, Any] = {
            "action": action,
            "isSuccess": result.get("isSuccess") is True,
            "reasonCodes": _failure_reason_codes(result),
        }
        for key in _SAFE_STATUS_KEYS - {"isSuccess", "reasonCodes"}:
            if key in result and isinstance(result[key], (str, int, float, bool)):
                output[key] = result[key]
        if action == "start" and isinstance(result.get("authorizationUrl"), str):
            output["authorizationUrl"] = result["authorizationUrl"]
        for key in ("connections", "collections", "assets"):
            if isinstance(result.get(key), list):
                records = []
                for item in result[key]:
                    if not isinstance(item, Mapping):
                        continue
                    provider_id = item.get("providerId")
                    connection_id = item.get("connectionId")
                    if provider_id is not None and provider_id != _PROVIDER_ID:
                        continue
                    if key != "connections" and selected_connection is not None and connection_id is not None and connection_id != selected_connection:
                        continue
                    records.append(_safe_record(item))
                output[key] = records
        if isinstance(result.get("providers"), list):
            output["providers"] = [_safe_record(item) for item in result["providers"] if isinstance(item, Mapping)]
        for key in ("nextPageToken", "changeCursor", "continuationToken"):
            if isinstance(result.get(key), str) and len(result[key]) <= 4096:
                output[key] = result[key]
        for key in ("receiptId", "operationRef", "retainedArtifactId", "artifactId", "graphInvocationRef", "hasMore", "incompleteSearch"):
            if key in result and type(result[key]) in (str, bool):
                output[key] = result[key]
        if action == "inspect" and output["isSuccess"] and "revision" in result:
            output.update(revision=result["revision"], sizeBytes=result["sizeBytes"])
        verified_bytes = result.get("verifiedBytesRead")
        if type(verified_bytes) is int and verified_bytes >= 0:
            output["verifiedBytesRead"] = verified_bytes
        content_hash = result.get("contentSha256")
        if isinstance(content_hash, str) and re.fullmatch(r"[0-9a-fA-F]{64}", content_hash):
            output["contentSha256"] = content_hash.lower()
        for key in ("receipts", "artifacts", "items"):
            if isinstance(result.get(key), list):
                output[key] = [_safe_record(item) for item in result[key] if isinstance(item, Mapping)]
        if isinstance(result.get("publication"), Mapping):
            output["publication"] = _safe_record(result["publication"])
        if isinstance(result.get("connection"), Mapping):
            output["connection"] = _safe_record(result["connection"])
        if action == "verify":
            for key in ("exists", "verified"):
                if type(result.get(key)) is bool:
                    output[key] = result[key]
            reason_code = result.get("reasonCode")
            if isinstance(reason_code, str) and reason_code and len(reason_code) <= 128:
                output["reasonCode"] = reason_code
            for key in ("expectedSha256", "actualSha256"):
                digest = result.get(key)
                if isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                    output[key] = digest.lower()
        if action in {"graphPrepareBrowse", "graphPrepareAcquire", "graphSubmitBrowse", "graphSubmitAcquire", "graphStatus", "graphWatch", "graphCancel"}:
            _append_safe_graph_fields(output, result)
        return output

    def _signin_result(self, action: str, raw: Mapping[str, Any], requested_state: str | None) -> dict[str, Any]:
        """Keep the authorization receipt separate from authority to browse."""
        failure = {"action": action, "isSuccess": False, "reasonCodes": ["engine_response_invalid"]}
        status = raw.get("httpStatus")
        if type(status) is int:
            failure["httpStatus"] = status
        if raw.get("isSuccess") is False:
            # Only the current attempt may keep the consent link active.
            if (action == "status" and status == 200 and raw.get("providerId") == _PROVIDER_ID
                    and raw.get("state") == requested_state == self._state
                    and raw.get("status") in ("pending", "processing") and raw.get("connection") is None
                    and raw.get("reasonCodes", []) == []):
                return {**failure, "status": raw["status"], "state": requested_state, "reasonCodes": []}
            return {**failure, "reasonCodes": _failure_reason_codes(raw) or ["engine_response_invalid"]}
        if status != 200 or raw.get("reasonCodes", []) != []:
            return failure
        success = {"action": action, "isSuccess": True, "reasonCodes": [], "httpStatus": status}
        if action == "connections":
            rows = raw.get("connections")
            if (not isinstance(rows, list) or raw.get("isSuccess", True) is not True
                    or ("isSuccess" not in raw and not isinstance(raw.get("capturedAtUtc"), str))):
                return failure
            seen = set()
            ready = []
            for row in rows:
                if not isinstance(row, Mapping) or not isinstance(row.get("providerId"), str):
                    return failure
                key = row.get("connectionId")
                # Check uniqueness before filtering. A second, disabled or
                # out-of-scope record must not resolve the same opaque ID.
                if not _connection_key(key) or key in seen:
                    return failure
                seen.add(key)
                if (self._matches_google_owner(row) and row.get("mode") == "user_oauth"
                        and row.get("state") == "ready" and row.get("hasCredentialRef") is True):
                    ready.append(_safe_record(row))
            result = {**success, "connections": ready}
            self._remember_connections(result)
            if self._signed_in_id in self._connection_ids:
                result["signedInConnectionId"] = self._signed_in_id
            return result

        state = raw.get("state")
        if raw.get("isSuccess") is not True or not isinstance(state, str) or not state.isascii() or not 0 < len(state) <= 4096:
            return failure
        if action == "start":
            url = raw.get("authorizationUrl")
            self._validate_authorization_url(url)
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query, keep_blank_values=True)
            if (raw.get("providerId") != _PROVIDER_ID or raw.get("status") != "pending"
                    or params.get("state") != [state]):
                return failure
            self._state = self._callback_state = state
            return {**success, "providerId": _PROVIDER_ID, "state": state, "status": "pending",
                    "authorizationUrl": url}

        connection = raw.get("connection")
        if (state != requested_state or state != self._state or raw.get("providerId") != _PROVIDER_ID
                or raw.get("status") != "connected" or not isinstance(connection, Mapping)
                or not self._matches_google_owner(connection) or not _connection_key(connection.get("connectionId"))
                or connection.get("signInMode") != "user_oauth"):
            return failure
        self._callback_state = None
        self._signed_in_id = connection["connectionId"]
        return {**success, "providerId": _PROVIDER_ID, "state": state, "status": "connected",
                "connection": {"providerId": _PROVIDER_ID, "connectionId": self._signed_in_id}}

    def _matches_google_owner(self, row: Mapping[str, Any]) -> bool:
        scope = row.get("ownerScope")
        return (row.get("providerId") == _PROVIDER_ID and row.get("credentialState") == "configured"
                and isinstance(scope, Mapping)
                and {k: v for k, v in scope.items() if v is not None} == self.config.owner_scope)

    def _remember_connections(self, result: Mapping[str, Any]) -> None:
        refreshed: set[str] = set()
        for item in result.get("connections", []):
            identifier = item.get("connectionId") if isinstance(item, Mapping) else None
            if isinstance(identifier, str) and item.get("providerId") == _PROVIDER_ID:
                refreshed.add(identifier)
        self._connection_ids = refreshed
        self._clear_collection_bindings()

    def _clear_connection_bindings(self) -> None:
        with self._read_lock:
            self._connection_ids.clear()
            self._clear_collection_bindings()

    def _clear_collection_bindings(self) -> None:
        with self._read_lock:
            self._binding_epoch += 1
            if self._inline_wait is not None:
                # Only the original request may release the slot after closing
                # its socket and timers. Remote settlement remains unknown.
                self._graph_sent = False
                self._inline_wait._stop("connection_binding_changed")
            if self._active_read is not None:
                self._active_read._stop("engine_verified_read_source_changed")
            self._reset_collections()

    def _acquisition_for(self, artifact: str) -> dict[str, Any] | None:
        binding = self._graph_bindings.get("acquire")
        if binding is not None:
            target = _canonical_artifact_value(binding.get("requestBody", {}).get("artifactId"))
            if artifact in (target, binding.get("retainedArtifactId")):
                return binding
        return None

    def _cleanup_artifact(self, action: str, operation: Mapping[str, str],
                          payload: Mapping[str, Any] | None, epoch: int) -> dict[str, Any]:
        """Check the original owner and content before retiring a local reference."""
        changed = {"action": action, "isSuccess": False, "reasonCodes": ["engine_verified_read_source_changed"]}
        with self._read_lock:
            if epoch != self._binding_epoch:
                return changed
            route = self._bound_body(action, payload)
            artifact = route["__routeArtifactId"]
            source = self._source_receipts.get(artifact)
            pending = self._pending_receipts.get(artifact)
            ticket = self._acquisition_for(artifact)
            previous = self._retired.get(artifact)
            # An explicit ID can be reloaded without a local record. It cannot
            # override a connection already known in this owner view.
            owners = {owner for owner in (source and source.connection, pending and pending[0],
                                          ticket and ticket.get("connectionId"),
                                          previous and previous.connection) if owner}
            owner = next(iter(owners), None)
            if len(owners) > 1 or (owner and payload.get("connectionId") not in (None, "", owner)):
                raise DriveClientError("unknown_artifact_reference")
            if previous and previous.state == "Deleted" and action == "release":
                return changed

        def current() -> bool:
            return (epoch == self._binding_epoch and self._source_receipts.get(artifact) is source
                    and self._pending_receipts.get(artifact) is pending
                    and self._acquisition_for(artifact) is ticket and self._retired.get(artifact) is previous)

        path = self._path(operation["path"], action, route)
        body = {key: value for key, value in route.items() if key != "__routeArtifactId"}
        with self._read_lock:
            if not current():
                return changed
            # Even a lost response may mean the mutation took effect.
            if source is self._verified_graph_source:
                self._verified_graph_source = None
            if self._active_iso is not None and self._active_iso[0] == artifact:
                self._active_iso = None
            cleanup = object()
            target = (epoch, artifact)
            self._artifact_cleanups[cleanup] = target
            # Removing the cleanup marker after a failed response must never
            # revalidate an older check. Its original caller still owns close.
            for check, binding in tuple(self._artifact_checks.items()):
                if binding == target:
                    del self._artifact_checks[check]
                    if check is self._active_read:
                        self._active_read._stop("engine_verified_read_source_changed")

        def settle(reply, result):
            if not current():
                return changed
            if not result["isSuccess"]:
                return result
            # The public projection omits these validated fields. Compare the
            # original integers here, before any conversion to browser numbers.
            digest, size, revision = reply["contentSha256"].lower(), reply["sizeBytes"], reply["revision"]
            pin = previous or source
            if pin is not None:
                if digest != pin.digest or size != pin.size:
                    return changed
                if previous and previous.state == result["state"]:
                    if revision != previous.revision:
                        return changed
                elif pin.revision is not None and revision <= pin.revision:
                    return changed
            if not self._retire_artifact(artifact, epoch):
                return changed
            self._retired[artifact] = _CleanupReceipt(owner, digest, size, revision, result["state"])
            return result

        try:
            reply = self._request(operation["method"], path, query={}, body=body, expect_binary=False)
            result = self._sanitize(action, self._normalize_published_shape(
                action, reply, request=route, tenant_id=self.config.tenant_id))
            with self._read_lock:
                return settle(reply, result)
        finally:
            with self._read_lock:
                del self._artifact_cleanups[cleanup]

    def _retire_artifact(self, artifact: str, epoch: int) -> bool:
        with self._read_lock:
            # A late response must not erase a newer account's binding. A
            # matching pending graph must not recreate a retired receipt.
            if epoch != self._binding_epoch:
                return False
            if self._source_receipts.pop(artifact, None) is self._verified_graph_source:
                self._verified_graph_source = None
            self._iso_rechecks.discard(artifact)
            self._pending_receipts.pop(artifact, None)
            for references in self._artifact_ids.values():
                references.discard(artifact)
            if self._acquisition_for(artifact) is not None:
                del self._graph_bindings["acquire"]
            return True

    def _reset_collections(self) -> None:
        # A refresh is an account/binding boundary even when a provider reuses
        # the same connection ID.  Never let collection refs cross that boundary.
        self._collection_ids = {}
        self._browse_locations.clear()
        self._asset_ids = {}
        self._selection_refs = {}
        self._selection_epochs.clear()
        self._artifact_ids = {}
        self._source_receipts.clear()
        self._iso_rechecks.clear()
        self._retired.clear()
        self._verified_graph_source = None
        self._pending_receipts.clear()
        self._graph_bindings = {}
        self._browse_chain = None
        self._browse_retry = None
        self._browse_attempt = None

    def _remember_graph_prepare(self, action: str, result: Mapping[str, Any], body: Mapping[str, Any] | None) -> None:
        kind = "browse" if action == "graphPrepareBrowse" else "acquire"
        invocation = result.get("invocationRef")
        scope = result.get("scopeId")
        if not isinstance(invocation, str) or not isinstance(scope, str) or not invocation or not scope:
            return
        if not isinstance(body, Mapping):
            return
        request_body = {key: value for key, value in body.items() if not key.startswith("__graph")}
        self._graph_bindings[kind] = {
            "connectionId": request_body.get("connectionId"),
            "tenantId": self.config.tenant_id,
            "scopeId": scope,
            "invocationRef": invocation,
            "requestBody": request_body,
            "rootJobId": result.get("rootJobId"),
            "graphHash": result.get("graphHash"),
            "submitted": False,
            "statusTerminal": False,
        }

    def _project_graph_result(self, action: str, raw: Mapping[str, Any], output: dict[str, Any], *,
                              graph_kind: str | None = None,
                              requested_cursor: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Project only output bound to the prepared graph's connection.

        Graph responses contain an intentionally broad JsonElement/status tree. The
        diagnostic app receives only provider-neutral browse records or the
        retained artifact identity, never that tree or provider metadata.
        """
        kind = graph_kind if graph_kind in {"browse", "acquire"} else ("browse" if "Browse" in action else "acquire")
        invocation = raw.get("invocationRef") or raw.get("graphInvocationRef")
        # The request selects the ticket. An echoed invocation can validate
        # this selection but must never redirect it to a different ticket.
        binding = self._graph_bindings.get(kind)
        if binding is None:
            if action in {"graphSubmitBrowse", "graphSubmitAcquire", "graphStatus", "graphWatch", "graphCancel"}:
                return self._graph_binding_failure(output)
            return output
        # A transport-level Engine failure has no invocation binding to echo.
        # Preserve its bounded reason/status instead of misdiagnosing the
        # failed request as a provider/tenant mismatch.  The ticket remains
        # unverified so the caller still has to reconcile before retrying.
        http_status = raw.get("httpStatus")
        if (
            action in {"graphSubmitBrowse", "graphSubmitAcquire", "graphStatus", "graphWatch"}
            and output.get("isSuccess") is not True
            and type(http_status) is int
            and 400 <= http_status <= 599
            and not invocation
        ):
            return {"action": action, "httpStatus": http_status, "isSuccess": False,
                    "reasonCodes": output["reasonCodes"], "_graphBindingVerified": False}
        if action in {"graphSubmitBrowse", "graphSubmitAcquire", "graphStatus", "graphWatch"}:
            if (_has_artifact_alias(raw) or raw.get("graphInvocationRef", invocation) != invocation
                    or "publication" in raw or "assets" in raw or "collections" in raw):
                return self._graph_binding_failure(output)
        if action in {"graphSubmitBrowse", "graphSubmitAcquire", "graphStatus", "graphWatch"} and (
                not isinstance(invocation, str) or invocation != binding.get("invocationRef")):
            return self._graph_binding_failure(output)
        if (
            action not in {"graphPrepareBrowse", "graphPrepareAcquire"}
            and isinstance(invocation, str)
            and invocation
            and invocation != binding.get("invocationRef")
        ):
            return self._graph_binding_failure(output)
        if action in {"graphStatus", "graphWatch", "graphCancel"}:
            # Observation routes carry an opaque ticket, not the original
            # request. Check explicit claims against that ticket under the
            # binding lock before a reply can advance a cursor or settle it.
            snapshot = raw.get({"graphStatus": "status", "graphWatch": "watch", "graphCancel": "tree"}[action])
            projection = snapshot.get("projection") if isinstance(snapshot, Mapping) else None
            for envelope in (raw, snapshot, projection):
                if isinstance(envelope, Mapping) and not _matches_graph_claims(envelope, binding, self.config.tenant_id):
                    return self._graph_binding_failure(output)
        if action == "graphCancel":
            # GraphJobExecutionControlResult has no mandatory success flag.
            # Validate the complete tree before indexing it. An acknowledgement
            # conveys no terminal status or authority over a retained artifact.
            if (type(http_status) is not int or http_status != 200
                    or raw.get("isSuccess", True) is not True
                    or not _validate_published_graph_control(raw)
                    or not binding.get("rootJobId")
                    or raw["tree"]["rootJob"].get("jobId") != binding["rootJobId"]):
                return {"action": action, "isSuccess": False, "reasonCodes": ["engine_response_invalid"]}
            return {"action": action, "operation": "cancel", "isSuccess": True,
                    "httpStatus": http_status, "reasonCodes": []}
        if action in {"graphSubmitBrowse", "graphSubmitAcquire", "graphStatus", "graphWatch"}:
            if any(key in raw and raw[key] != binding.get(key) for key in ("scopeId", "rootJobId", "graphHash")):
                return self._graph_binding_failure(output)
        if action in {"graphStatus", "graphWatch"}:
            # A failed transport can include an old success-shaped snapshot.
            # Never use it to close an invocation or release pending custody.
            field = "watch" if action == "graphWatch" else "status"
            snapshot = raw.get(field)
            if (not isinstance(snapshot, Mapping) or not _graph_v1(raw.get("contractVersion"))
                    or not _graph_v1(snapshot.get("contractVersion"))
                    or ("watch" if field == "status" else "status") in raw
                    or type(http_status) is not int or not 200 <= http_status < 300
                    or (output.get("isSuccess") is not True and not (
                        action == "graphStatus" and _normalize_graph_status(snapshot.get("status")) in _GRAPH_FAILED_STATUSES))):
                return self._graph_binding_failure(output)
        if action == "graphStatus":
            if not self._project_graph_status(raw, output, binding, kind):
                return self._graph_binding_failure(output)
            output["_graphBindingVerified"] = True
            return output
        if action == "graphWatch":
            watch = raw.get("watch")
            if not isinstance(watch, Mapping):
                return self._graph_binding_failure(output)
            cursor = watch.get("cursor")
            next_cursor = watch.get("nextCursor")
            try:
                _validate_graph_cursor(cursor, self.config.tenant_id, binding.get("scopeId"))
                _validate_graph_cursor(next_cursor, self.config.tenant_id, binding.get("scopeId"))
            except DriveClientError:
                return self._graph_binding_failure(output)
            changed_jobs = watch.get("changedJobs")
            if not _same_graph_value(cursor, requested_cursor) or not _validate_published_graph_watch(watch):
                return self._graph_binding_failure(output)
            output["graphChangedJobCount"] = min(len(changed_jobs), 4096)
            output["graphStatuses"] = _graph_status_values(watch.get("projection"))[:32]
            status_projection = {
                "status": {"projection": watch.get("projection"), "nextCursor": next_cursor},
            }
            verified = self._project_graph_status(status_projection, output, binding, kind)
            output["_graphBindingVerified"] = verified
            if not verified:
                return self._graph_binding_failure(output)
            output["graphNextCursor"] = next_cursor
            return output
        output["_graphBindingVerified"] = True
        if action not in {"graphSubmitBrowse", "graphSubmitAcquire"} or raw.get("isSuccess") is not True:
            return output
        if action == "graphSubmitAcquire" and (binding.get("cancelPending") or binding.get("cancelGeneration")):
            # Either HTTP reply can arrive first. Only durable observation may
            # authorize the artifact once cancellation has been attempted.
            return {"action": action, "isSuccess": False, "reasonCodes": ["graph_reconciliation_required"]}
        graph_output = raw.get("output")
        if _normalize_graph_status(raw.get("status")) in _GRAPH_ACTIVE_STATUSES:
            return output
        if not isinstance(graph_output, Mapping):
            return self._graph_binding_failure(output)
        if kind == "browse":
            connection_id = binding.get("connectionId")
            # Pagination belongs exclusively to the connection-bound result.
            if (raw.get("incompleteSearch", False) is not False
                    or any(key in raw for key in ("continuationToken", "nextPageToken", "hasMore"))
                    or not _bound_browse_page(graph_output, connection_id, self.config.tenant_id)):
                return self._graph_binding_failure(output)
            page = graph_output["result"]
            collections = [_safe_record(item) for item in page["collections"] if isinstance(item, Mapping)]
            assets = [_safe_record(item) for item in page["assets"] if isinstance(item, Mapping)]
            output["graphOutput"] = {"kind": "browse", "connectionId": connection_id,
                                     "collections": collections, "assets": assets}
            if type(raw.get("status")) is int and raw["status"] == 0:
                output["graphStatuses"] = ["Completed"]
            output["collections"] = collections
            output["assets"] = assets
            cursor = page.get("continuationToken")
            if isinstance(cursor, str) and cursor and len(cursor) <= 4096:
                output["continuationToken"] = cursor
            return output
        artifact_id = graph_output.get("artifactId")
        expected = _canonical_artifact_value(binding["requestBody"].get("artifactId"))
        if (set(graph_output) != {"artifactId"} or not isinstance(artifact_id, str) or artifact_id in self._retired
                or not _valid_opaque_artifact_id(artifact_id) or artifact_id != expected):
            return self._graph_binding_failure(output)
        # A graph submit carries only an ID. A matching terminal status or
        # watch supplies the immutable file hash and size before a binary read.
        connection = binding.get("connectionId")
        if (not isinstance(connection, str) or not connection or artifact_id in self._source_receipts
                or self._pending_receipts.get(artifact_id, (connection, invocation)) != (connection, invocation)):
            return self._graph_binding_failure(output)
        self._pending_receipts[artifact_id] = (connection, invocation)
        output["retainedArtifact"] = {"artifactId": artifact_id}
        output["retainedArtifactId"] = artifact_id
        binding["retainedArtifactId"] = artifact_id
        connection_id = binding.get("connectionId")
        if isinstance(connection_id, str):
            self._artifact_ids.setdefault(connection_id, set()).add(artifact_id)
        return output

    @staticmethod
    def _graph_binding_failure(output: dict[str, Any]) -> dict[str, Any]:
        # A provider/tenant/invocation mismatch is an unsafe response, even if
        # a proxy optimistically marked it successful.  Do not let its opaque
        # artifact identity reach the UI or settle the local graph ticket.
        return {"action": output["action"], "isSuccess": False, "reasonCodes": ["graph_binding_mismatch"],
                "_graphBindingVerified": False}

    def _project_graph_status(self, raw: Mapping[str, Any], output: dict[str, Any],
                              binding: dict[str, Any], kind: str) -> bool:
        """Keep observed handles separate from sources bound by a local acquisition."""
        status = raw.get("status")
        if not isinstance(status, Mapping):
            return False
        status_value = _normalize_graph_status(status.get("status"))
        cursor = status.get("nextCursor")
        scope = cursor.get("scope") if isinstance(cursor, Mapping) else None
        if not isinstance(scope, Mapping):
            return False
        if scope.get("tenantId") != self.config.tenant_id or scope.get("scopeId") != binding.get("scopeId"):
            return False
        try:
            _validate_graph_cursor(cursor, self.config.tenant_id, binding.get("scopeId"))
        except DriveClientError:
            return False
        projection = status.get("projection")
        if (not _validate_published_graph_projection(projection, cursor)
                or not _matches_graph_ticket(cursor, binding)
                or not _continues_graph_observation(binding.get("cursor"), cursor)):
            return False
        # The cursor is the primary continuation boundary, but a projected job
        # snapshot also carries its tenant/scope envelope.  Reject a snapshot
        # whose projection crosses that boundary before considering artifacts.
        if (projection.get("tenantId") != self.config.tenant_id
                or projection.get("scopeId") != binding.get("scopeId")):
            return False
        if ("status" in status and status_value not in
                _GRAPH_FAILED_STATUSES | _GRAPH_COMPLETED_STATUSES | _GRAPH_ACTIVE_STATUSES):
            return False
        job_states = []
        # The UI displays only a sample. Settlement must cover every job
        # joined to the bounded cursor, including a failure after that sample.
        for job in projection["jobs"]:
            state = _normalize_graph_status(job.get("currentState", job.get("state", job.get("status"))))
            if state not in _GRAPH_ACTIVE_STATUSES | _GRAPH_COMPLETED_STATUSES | _GRAPH_FAILED_STATUSES:
                return False
            job_states.append(state)
        if not job_states:
            return False
        active = any(state in _GRAPH_ACTIVE_STATUSES for state in job_states)
        failed = any(state in _GRAPH_FAILED_STATUSES for state in job_states)
        # Neither an outer label nor a single job can settle a contradictory
        # snapshot. Keep the last cursor so that the same ticket can recover.
        if (status_value in _GRAPH_FAILED_STATUSES and (active or not failed)
                or status_value in _GRAPH_COMPLETED_STATUSES and (active or failed)
                or failed and (active or status_value in _GRAPH_ACTIVE_STATUSES)):
            return False
        active = active or status_value in _GRAPH_ACTIVE_STATUSES
        outcome = None if active else ("failed" if failed else "completed")
        if binding.get("statusTerminal") and binding.get("terminalOutcome") != outcome:
            return False

        # Commit only this ticket, after its full inventory and artifact checks.
        # A display sample or another scope's invocation cannot settle it.
        def commit_cursor() -> None:
            binding["cursor"] = deepcopy(cursor)
            binding.pop("cancelPending", None)
            if outcome is not None:
                binding["statusTerminal"] = True
                binding["terminalOutcome"] = outcome

        if failed:
            for key in ("retainedArtifact", "retainedArtifactId", "retainedArtifacts"):
                output.pop(key, None)
            output["isSuccess"] = False
            output["reasonCodes"] = ["external_media_graph_not_completed"]
            output["graphStatuses"] = ["failed"]
            # Only a fully validated terminal observation retires a pending
            # handle. A cancel request alone does not settle an invocation.
            if kind == "acquire":
                artifact_id = (_canonical_artifact_value(binding.get("requestBody", {}).get("artifactId"))
                               or binding.get("retainedArtifactId"))
                pending = self._pending_receipts.get(artifact_id)
                if (pending is not None and artifact_id not in self._source_receipts
                        and pending == (binding.get("connectionId"), binding.get("invocationRef"))):
                    del self._pending_receipts[artifact_id]
                    self._artifact_ids.get(pending[0], set()).discard(artifact_id)
                    binding.pop("retainedArtifactId", None)
            commit_cursor()
            return True
        if active:
            output["graphStatuses"] = ["running"]
            # The status request itself succeeded, but an active job is not a
            # valid source of a retained artifact yet.
            commit_cursor()
            return True
        request = binding.get("requestBody", {})
        expected = _canonical_artifact_value(request.get("artifactId")) or binding.get("retainedArtifactId")
        maximum = request.get("maximumBytes")
        recovered = None
        for job in projection["jobs"]:
            if not isinstance(job.get("artifacts"), list):
                return False
            for artifact in job["artifacts"]:
                if not isinstance(artifact, Mapping):
                    return False
                if artifact.get("payloadSchemaId") != "external-media.retained-handle.v1":
                    continue
                artifact_id = artifact.get("artifactId")
                content_hash = artifact.get("contentHash")
                byte_size = artifact.get("byteSize")
                if (kind != "acquire" or not isinstance(artifact_id, str) or not _valid_opaque_artifact_id(artifact_id)
                        or expected is not None and artifact_id != expected
                        or artifact.get("hashAlgorithm") != "sha256" or not isinstance(content_hash, str)
                        or not re.fullmatch(r"[0-9a-fA-F]{64}", content_hash)
                        or type(byte_size) is not int or byte_size < 0
                        or maximum is not None and byte_size > maximum):
                    return False
                handle = {"artifactId": artifact_id, "contentHash": content_hash.lower(), "byteSize": byte_size}
                if (recovered is not None and recovered != handle
                        or binding.get("observedHandle", handle) != handle):
                    return False
                recovered = handle
        if kind == "acquire" and (recovered is None or not binding.get("submitted")):
            return False
        if recovered is not None:
            if recovered["artifactId"] in self._retired:
                return False
            connection = binding.get("connectionId")
            if isinstance(connection, str) and connection:
                receipt = _SourceReceipt(connection, recovered["contentHash"], recovered["byteSize"])
                if not self._bind_source(recovered["artifactId"], receipt, binding.get("invocationRef")):
                    return False
                output["retainedArtifacts"] = [recovered]
                output["retainedArtifact"] = recovered
                output["retainedArtifactId"] = recovered["artifactId"]
            elif recovered["artifactId"] in self._pending_receipts or recovered["artifactId"] in self._source_receipts:
                return False
            else:
                # A recovered invocation pins future observations but cannot
                # grant the currently selected account a local source receipt.
                output["observedArtifact"] = recovered
            binding["observedHandle"] = dict(recovered)
            binding["retainedArtifactId"] = recovered["artifactId"]
        commit_cursor()
        return True

    def _remember_graph_submit(self, action: str, result: Mapping[str, Any]) -> None:
        if result.get("_graphBindingVerified") is False:
            return
        kind = "browse" if action == "graphSubmitBrowse" else "acquire"
        binding = self._graph_bindings.get(kind)
        if binding is not None:
            # A response or transport failure both consume the one-shot submit
            # attempt.  Status reconciliation is required before preparing a
            # fresh explicit retry.
            binding["submitted"] = True
            # An ID-only acknowledgment must keep its status/watch route
            # available until the corresponding content receipt arrives.
            artifact = _canonical_artifact_value(binding["requestBody"].get("artifactId"))
            if _graph_result_terminal(result) and artifact not in self._pending_receipts:
                binding["statusTerminal"] = True
                binding["terminalOutcome"] = "completed" if result.get("isSuccess") else "failed"

    def _conflicting_handles(self, result: Mapping[str, Any], connection: str, *, browse: bool) -> bool:
        """Check the same selectors we will promote, under the listing lock."""
        folders = {row["collectionId"] for row in result.get("collections", [])
                   if browse and _valid_browse_collection(row)}
        if not folders.isdisjoint(self._selection_refs.get(connection, ())):
            return True
        for row in result.get("assets", result.get("items", [])):
            handle = _file_selector(row, browse=browse)
            if handle and (handle in folders or (connection, handle) in self._browse_locations):
                return True
        return False

    def _remember_collections(self, result: Mapping[str, Any], connection_id: str | None = None, *,
                              browse: bool = False) -> None:
        if connection_id is None:
            connection_id = result.get("connectionId")
        if not isinstance(connection_id, str):
            return
        refs = self._collection_ids.setdefault(connection_id, set())
        for item in result.get("collections", []):
            if isinstance(item, Mapping):
                if not browse:
                    ref = item.get("collectionRef") or item.get("collectionId") or item.get("id")
                    if isinstance(ref, str):
                        refs.add(ref)
                    continue
                if not _valid_browse_collection(item):
                    continue
                ref = item["collectionId"]
                refs.add(ref)
                key = (connection_id, ref)
                observed = (item["kind"], item.get("driveId"))
                # A conflicting observation disables this handle until refresh.
                previous = self._browse_locations.get(key, observed)
                self._browse_locations[key] = observed if previous == observed else None

    def _remember_assets(self, result: Mapping[str, Any], connection_id: str | None, *,
                         allow_cloud_selection_asset_id: bool = False) -> None:
        if not isinstance(connection_id, str):
            return
        refs = self._asset_ids.setdefault(connection_id, set())
        selections = self._selection_refs.setdefault(connection_id, set())
        for item in result.get("assets", []) if isinstance(result.get("assets"), list) else result.get("items", []):
            if isinstance(item, Mapping):
                ref = item.get("assetId")
                if isinstance(ref, str):
                    refs.add(ref)
                selection = _file_selector(item, browse=allow_cloud_selection_asset_id)
                if selection:
                    selections.add(selection)

    def _bind_source(self, artifact_id: str, receipt: _SourceReceipt,
                     invocation: str | None = None) -> bool:
        if artifact_id in self._retired:
            return False
        pending = self._pending_receipts.get(artifact_id)
        if pending is not None and pending != (receipt.connection, invocation):
            return False
        current = self._source_receipts.get(artifact_id)
        if current is not None:
            # Reconciliation can strengthen a content-only pin. It cannot
            # replace an account, a digest, a length or a known revision.
            if (current.connection != receipt.connection or current.digest != receipt.digest
                    or current.size != receipt.size or (current.revision is not None
                    and receipt.revision is not None and current.revision != receipt.revision)):
                return False
            if current.revision is not None and not receipt.publication_revision:
                receipt = current
        self._source_receipts[artifact_id] = receipt
        self._pending_receipts.pop(artifact_id, None)
        self._artifact_ids.setdefault(receipt.connection, set()).add(artifact_id)
        return True

    def _check_artifact(self, action: str, operation: Mapping[str, str], route: Mapping[str, Any],
                        metadata: Mapping[str, str], connection: str | None, epoch: int) -> dict[str, Any]:
        """Check one owner view under one deadline. Never promote metadata to a verified read."""
        artifact = route["__routeArtifactId"]
        changed = "engine_verified_read_source_changed"

        def failure(reason: str) -> dict[str, Any]:
            return {"action": action, "isSuccess": False, "reasonCodes": [reason]}

        control = VerifiedReadControl()
        with self._read_lock:
            source = self._source_receipts.get(artifact)
            pending = self._pending_receipts.get(artifact)
            owner = source.connection if source else pending[0] if pending else None
            if owner and connection not in (None, "", owner):
                raise DriveClientError("unknown_artifact_reference")
            if pending and action == "verify":
                return failure("engine_verified_read_receipt_required")
            refused = self._claim_read(control, epoch, self.timeout, artifact)
            if refused:
                return failure(refused)

        def current() -> bool:
            return (epoch == self._binding_epoch and artifact not in self._retired
                    and self._source_receipts.get(artifact) is source and self._pending_receipts.get(artifact) is pending)

        def send(kind: str, endpoint: Mapping[str, str]) -> dict[str, Any]:
            with self._read_lock:
                if not current():
                    return failure(changed)
            control._remaining()
            reply = self._request(endpoint["method"], self._path(endpoint["path"], kind, route),
                                  query=metadata if kind == "inspect" else {},
                                  body=None if kind == "inspect" else metadata, read_control=control)
            return self._normalize_published_shape(kind, reply, request=route, expected_artifact_id=artifact,
                                                   tenant_id=self.config.tenant_id)

        def check() -> dict[str, Any]:
            # A typed ID without a receipt only diagnoses the current Engine record.
            if source is None:
                return self._sanitize(action, send(action, operation))
            if not self._has_operation("inspect"):
                return failure("capability_unavailable")
            inspect = self._operation("inspect")
            if inspect["method"] != "GET":
                return failure("capability_unavailable")
            before = send("inspect", inspect)
            if before.get("isSuccess") is not True:
                return self._sanitize(action, before)
            if not source.matches(before):
                return failure(changed)
            if action == "inspect":
                return self._sanitize(action, before)

            # MediaArtifactConsumerVerification has no revision, digest or size.
            # Bracket the acknowledgement with matching published records. Even
            # a content-only graph receipt must see one revision throughout.
            ack = send("verify", operation)
            if ack.get("isSuccess") is not True:
                return self._sanitize(action, ack)
            for key in ("expectedSha256", "actualSha256"):
                if ack.get(key) and ack[key].lower() != source.digest:
                    return failure(changed)
            after = send("inspect", inspect)
            if after.get("isSuccess") is not True:
                return self._sanitize(action, after)
            if after != before:
                return failure(changed)
            return self._sanitize(action, ack)

        result = None
        try:
            result = check()
        except DriveClientError as error:
            if str(error) not in {changed, "engine_unreachable", "engine_verified_read_timeout",
                                  "engine_verified_read_cancelled"}:
                raise
            result = failure(str(error))
        finally:
            with self._read_lock:
                stopped = self._close_read(control)
                if stopped or not current():
                    result = failure(stopped or changed)
                if not result or not result.get("isSuccess"):
                    self._require_source_recheck(artifact, source, epoch)
        return result

    def _materialize(self, operation: Mapping[str, str], route: Mapping[str, Any],
                     body: Mapping[str, Any], supplied: Mapping[str, Any], epoch: int) -> dict[str, Any]:
        """A server copy acknowledges content. It cannot create a connection or an opening receipt."""
        artifact = route["__routeArtifactId"]

        def failure(reason: str) -> dict[str, Any]:
            return {"action": "materialize", "isSuccess": False, "reasonCodes": [reason]}

        path = self._path(operation["path"], "materialize", route)
        with self._read_lock:
            if epoch != self._binding_epoch:
                return failure("connection_binding_changed")
            if artifact in self._retired or (epoch, artifact) in self._artifact_cleanups.values():
                return failure("engine_verified_read_source_changed")
            source = self._source_receipts.get(artifact)
            if (artifact in self._pending_receipts
                    or "retainedArtifactId" in supplied and source is None):
                return failure("engine_verified_read_receipt_required")
            if source is not None and supplied.get("connectionId") not in (None, "", source.connection):
                raise DriveClientError("unknown_artifact_reference")
            check = object()
            self._artifact_checks[check] = (epoch, artifact)

        accepted = False
        try:
            reply = self._request(operation["method"], path, query={}, body=body, expect_binary=False)
            with self._read_lock:
                if (check not in self._artifact_checks or epoch != self._binding_epoch
                        or self._source_receipts.get(artifact) is not source
                        or artifact in self._retired or artifact in self._pending_receipts):
                    return failure("engine_verified_read_source_changed")
                status = reply.get("httpStatus")
                if type(status) is int and 400 <= status <= 599 and reply.get("isSuccess") is False:
                    # The transport already removed the ProblemDetails payload.
                    reasons = _reason_codes(reply.get("reasonCodes"))
                    reason = reasons[0] if len(reasons) == 1 and reasons[0] in _PUBLIC_HTTP_TRANSPORT_REASON_CODES else "engine_http_error"
                    return {**failure(reason), "httpStatus": status}
                # MediaArtifactMaterializeRouteResponse has exactly four
                # public fields. Neither a path nor a success flag belongs here.
                digest, size = reply.get("sha256"), reply.get("sizeBytes")
                if (type(status) is not int or status != 200
                        or set(reply) != {"httpStatus", "artifactId", "sha256", "sizeBytes", "reasonCode"}
                        or reply["artifactId"] != artifact or reply["reasonCode"] != "media_artifact_integrity_verified"
                        or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)
                        or type(size) is not int or not 0 <= size < 1 << 63):
                    return failure("engine_response_invalid")
                if source is not None and (digest.lower() != source.digest or size != source.size):
                    return failure("engine_verified_read_source_changed")
                accepted = True
                return {"action": "materialize", "isSuccess": True, "reasonCodes": [], "httpStatus": status,
                        "artifactId": artifact, "contentSha256": digest.lower(), "sizeBytes": str(size),
                        "materialized": True, "openVerified": False}
        finally:
            with self._read_lock:
                self._artifact_checks.pop(check, None)
                if not accepted:
                    self._require_source_recheck(artifact, source, epoch)

    @staticmethod
    def _validate_authorization_url(value: Any) -> None:
        if not isinstance(value, str):
            raise DriveClientError("engine_authorization_url_invalid")
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme != "https" or parsed.hostname != "accounts.google.com" or parsed.username or parsed.password or parsed.fragment:
            raise DriveClientError("engine_authorization_url_invalid")
        if parsed.port not in (None, 443):
            raise DriveClientError("engine_authorization_url_invalid")


def _connection_key(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", value) is not None


def _reason_codes(value: Any) -> list[str]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and len(item) <= 128][:32]
    if isinstance(value, str) and value:
        return [value[:128]]
    return []


def _failure_reason_codes(result: Mapping[str, Any]) -> list[str]:
    """Project an operation envelope's published failure reason without its body.

    Cloud operation routes may return a successful HTTP response whose outer
    envelope is unsuccessful while the published operation DTO carries the
    actionable reason under ``result``.  Read only that bounded reason-code
    field; never copy the nested operation payload into the UI projection.
    """
    reason_codes = _reason_codes(result.get("reasonCodes"))
    if reason_codes or result.get("isSuccess") is not False:
        return reason_codes
    nested = result.get("result")
    if isinstance(nested, Mapping) and nested.get("isSuccess") is False:
        return _reason_codes(nested.get("reasonCodes"))
    return []


def _has_artifact_alias(item: Mapping[str, Any]) -> bool:
    return any(key in item for key in (
        "artifactId", "artifacts", "retainedArtifactId", "retainedArtifact", "retainedArtifacts", "items",
    ))


def _matches_browse_owner(item: Any, connection_id: str, tenant_id: str | None) -> bool:
    return (isinstance(item, Mapping) and item.get("connectionId", connection_id) == connection_id
            and item.get("providerId", _PROVIDER_ID) == _PROVIDER_ID
            and _matches_retained_tenant(item, tenant_id))


def _valid_browse_collection(row: Mapping[str, Any]) -> bool:
    # CloudCollection carries its own typed handle. Only the separate legacy
    # collection list can identify folders by an alias alone.
    ref = row.get("collectionId")
    drive = row.get("driveId")
    return (isinstance(ref, str) and 0 < len(ref) <= 4096 and ref == ref.strip() and ref.isprintable()
            and row.get("kind") in ("folder", "shared_drive")
            and row.get("collectionRef", ref) == ref and row.get("id", ref) == ref
            and (drive is None or isinstance(drive, str) and 0 < len(drive) <= 4096
                 and drive == drive.strip() and drive.isprintable()))


def _matches_acquire_selection(envelope: Mapping[str, Any], selection: Any) -> bool:
    # Use the browse alias rules with the requested selector as the anchor.
    # A provider asset ID can be metadata. A cloud-selection ID names a file.
    if envelope.get("selectionRef", selection) != selection:
        return False
    row = {key: envelope[key] for key in ("opaqueSelectionRef", "assetId") if key in envelope}
    return _valid_file_rows([{"selectionRef": selection, **row}], require_identity=True)


def _valid_file_rows(rows: Any, *, require_identity: bool, folder_ids: Iterable[str] = ()) -> bool:
    """Reject ambiguous handles before exposing any row or advancing the cursor."""
    if not isinstance(rows, list):
        return False
    seen: set[str] = set()
    for ref in folder_ids:
        if ref in seen:
            return False
        seen.add(ref)
    for row in rows:
        if not isinstance(row, Mapping):
            return False
        refs = [row[key] for key in ("selectionRef", "opaqueSelectionRef", "assetId") if key in row]
        if not refs and require_identity:
            return False
        for ref in refs:
            if (not isinstance(ref, str) or not 0 < len(ref) <= 4096 or ref != ref.strip()
                    or not ref.isprintable() or ref in seen
                    or ref.startswith("cloud-selection:") and not _valid_cloud_selection_ref(ref)):
                return False
        # A plain assetId may be metadata alongside an independent selector.
        # An Engine cloud-selection ID is itself a selector and must agree.
        explicit = row.get("selectionRef", row.get("opaqueSelectionRef"))
        if explicit is not None and (row.get("opaqueSelectionRef", explicit) != explicit
                                     or row.get("assetId", "").startswith("cloud-selection:")
                                     and row["assetId"] != explicit):
            return False
        seen.update(refs)
    return True


def _bound_browse_page(envelope: Mapping[str, Any], connection_id: Any, tenant_id: str | None) -> bool:
    """Accept the whole page or none of it. Dropped rows would make a cursor ambiguous."""
    if (not isinstance(connection_id, str) or envelope.get("connectionId") != connection_id
            or envelope.get("isSuccess") is not True or not _matches_browse_owner(envelope, connection_id, tenant_id)):
        return False
    page = envelope.get("result")
    if not isinstance(page, Mapping) or page.get("isSuccess") is not True:
        return False

    cursor = page.get("continuationToken")
    if (not _matches_browse_owner(page, connection_id, tenant_id) or "nextPageToken" in page
            or any(key in envelope for key in ("continuationToken", "nextPageToken", "hasMore"))
            or any(part.get("incompleteSearch", False) is not False for part in (envelope, page))
            or cursor is not None and (not isinstance(cursor, str) or not cursor.strip() or len(cursor) > 4096)
            or "hasMore" in page and page["hasMore"] is not bool(cursor)):
        return False
    return (isinstance(page.get("collections"), list) and isinstance(page.get("assets"), list)
            and all(_matches_browse_owner(row, connection_id, tenant_id) and _valid_browse_collection(row)
                    for row in page["collections"])
            and all(_matches_browse_owner(row, connection_id, tenant_id) for row in page["assets"])
            and _valid_file_rows(page["assets"], require_identity=True,
                                 folder_ids=(row["collectionId"] for row in page["collections"])))


def _matches_retained_tenant(reply: Mapping[str, Any], tenant_id: str | None) -> bool:
    # Consumer records omit tenantId. Check explicit claims before projection
    # drops them. The original acquisition record still requires a tenant.
    return "tenantId" not in reply or (bool(tenant_id) and _canonical_artifact_value(reply["tenantId"]) == tenant_id)


def _bound_publication(record: Mapping[str, Any], request: Mapping[str, Any], tenant_id: str | None) -> bool:
    artifact_id = _canonical_artifact_value(record.get("artifactId"))
    state, size, digest = record.get("state"), record.get("sizeBytes"), record.get("contentSha256")
    if (not isinstance(artifact_id, str) or not _valid_opaque_artifact_id(artifact_id)
            or artifact_id != _canonical_artifact_value(request.get("artifactId"))
            or not tenant_id or _canonical_artifact_value(record.get("tenantId")) != tenant_id
            or not (state == "Published" or type(state) is int and state == 1)
            or type(record.get("revision")) is not int or not 0 < record["revision"] < 1 << 63
            or type(size) is not int or not 0 <= size <= request["maximumBytes"]
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
        return False
    # A replay can return a previous record for identical bytes. Require the
    # direct Drive service's original selection proof before binding a receipt.
    metadata = record.get("metadata")
    return (isinstance(metadata, Mapping)
            and metadata.get("sourceKind") == "external-media"
            and metadata.get("sourceProvider") == _PROVIDER_ID
            and metadata.get("sourceConnectionId") == request["connectionId"]
            and metadata.get("sourceSelectionFingerprint") == hashlib.sha256(request["selectionRef"].encode("utf-8")).hexdigest())


def _valid_opaque_artifact_id(value: str) -> bool:
    """Keep an explicitly re-entered artifact ref path-safe and bounded."""
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", value))


def _canonical_artifact_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping) and set(value) == {"value"} and isinstance(value.get("value"), str):
        return value["value"]
    return None


def _file_selector(row: Mapping[str, Any], *, browse: bool) -> str | None:
    explicit = row.get("selectionRef") or row.get("opaqueSelectionRef")
    if isinstance(explicit, str):
        return explicit
    # Legacy asset IDs describe provider items. Only canonical browse
    # projects an Engine selection in the assetId field.
    ref = row.get("assetId")
    return ref if browse and isinstance(ref, str) and _valid_cloud_selection_ref(ref) else None


def _valid_cloud_selection_ref(value: str) -> bool:
    """Recognize only bounded Engine-issued cloud-selection handles."""
    return bool(re.fullmatch(r"cloud-selection:[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value))


def _valid_graph_prepare(reply: Mapping[str, Any]) -> bool:
    """Check the published ticket shape. Engine owns the expiry decision."""
    if (type(reply.get("httpStatus")) is not int or reply["httpStatus"] != 200
            or reply.get("isSuccess", True) is not True or reply.get("reasonCodes", []) != []
            or _has_artifact_alias(reply) or any(key in reply for key in (
                "output", "publication", "record", "result", "status", "watch", "assets", "collections"))):
        return False
    invocation, scope = reply.get("invocationRef"), reply.get("scopeId")
    root, digest, expiry = reply.get("rootJobId"), reply.get("graphHash"), reply.get("expiresUtc")
    if (not isinstance(invocation, str) or not _valid_graph_invocation_ref(invocation)
            or reply.get("graphInvocationRef", invocation) != invocation
            or not isinstance(scope, str) or not _valid_graph_scope_id(scope)
            or not isinstance(root, str) or not root.strip() or not root.isprintable()
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9A-Fa-f]{64}", digest)
            or not isinstance(expiry, str) or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,7})?(?:Z|\+00:00)", expiry)):
        return False
    try:
        return datetime.fromisoformat(expiry.replace("Z", "+00:00")).replace(tzinfo=None) != datetime.min
    except ValueError:
        return False


def _matches_graph_claims(envelope: Mapping[str, Any], binding: Mapping[str, Any], tenant_id: str) -> bool:
    if not _matches_browse_owner(envelope, binding.get("connectionId"), tenant_id):
        return False
    if any(key in envelope and envelope[key] != binding.get(key)
           for key in ("scopeId", "rootJobId", "graphHash", "invocationRef")):
        return False
    if envelope.get("graphInvocationRef", binding.get("invocationRef")) != binding.get("invocationRef"):
        return False
    if any(key in envelope for key in ("selectionRef", "opaqueSelectionRef", "assetId")):
        return _matches_acquire_selection(envelope, binding.get("requestBody", {}).get("selectionRef"))
    return True


def _valid_graph_scope_id(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value))


def _valid_graph_invocation_ref(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _graph_v1(value: Any) -> bool:
    return type(value) is int and value == 1


def _same_graph_value(left: Any, right: Any) -> bool:
    # JSON object order has no meaning. Unlike Python's dict equality, the
    # wire contract distinguishes booleans, integers and decimal numbers.
    try:
        return (json.dumps(left, sort_keys=True, allow_nan=False, separators=(",", ":"))
                == json.dumps(right, sort_keys=True, allow_nan=False, separators=(",", ":")))
    except (TypeError, ValueError, RecursionError):
        return False


def _matches_graph_ticket(cursor: Mapping[str, Any], binding: Mapping[str, Any]) -> bool:
    """Check the prepared ticket when available. Recovery only has the route."""
    scope = cursor["scope"]
    if "rootJobId" in binding and binding["rootJobId"] != scope["rootJob"]["jobId"]:
        return False
    digest = binding.get("graphHash")
    return "graphHash" not in binding or (
        isinstance(digest, str) and digest.lower() == scope["graphFingerprint"].lower())


def _continues_graph_observation(previous: Mapping[str, Any] | None, cursor: Mapping[str, Any]) -> bool:
    """Status can discover jobs, but cannot forget or rewind known jobs."""
    if previous is None:
        return True
    if not _same_graph_value(previous["scope"], cursor["scope"]):
        return False
    following = {item["job"]["jobId"]: item for item in cursor["jobCursors"]}
    for item in previous["jobCursors"]:
        after = following.get(item["job"]["jobId"])
        if (after is None or after["afterSequence"] < item["afterSequence"]
                or not _same_graph_value(after["job"], item["job"])):
            return False
    return True


def _validate_graph_cursor(value: Any, tenant_id: str, scope_id: Any, *, require_jobs: bool = True) -> None:
    """Validate only the bounded route binding before Engine validates full DTO semantics."""
    if not isinstance(value, Mapping) or not isinstance(scope_id, str):
        raise DriveClientError("graph_cursor_required")
    try:
        serialized = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise DriveClientError("graph_cursor_invalid") from exc
    if len(serialized) > _MAX_RESPONSE_BYTES:
        raise DriveClientError("graph_cursor_too_large")
    cursor_scope = value.get("scope")
    if (not isinstance(cursor_scope, Mapping)
            or cursor_scope.get("tenantId") != tenant_id
            or cursor_scope.get("scopeId") != scope_id):
        raise DriveClientError("graph_cursor_scope_mismatch")
    if not require_jobs and "contractVersion" not in value and "jobCursors" not in value:
        return
    fingerprint = cursor_scope.get("graphFingerprint")
    if (not _graph_v1(value.get("contractVersion")) or not _graph_v1(cursor_scope.get("contractVersion"))
            or not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", fingerprint)
            or any(not isinstance(cursor_scope.get(k), str) or not cursor_scope[k].strip()
                   for k in ("graphSpecId", "correlationId"))):
        raise DriveClientError("graph_cursor_invalid")
    job_cursors = value.get("jobCursors")
    if not isinstance(job_cursors, list) or not 1 <= len(job_cursors) <= 4096:
        raise DriveClientError("graph_cursor_invalid")
    seen: set[str] = set()
    for item in job_cursors:
        if not isinstance(item, Mapping) or not _graph_v1(item.get("schemaVersion")):
            raise DriveClientError("graph_cursor_invalid")
        job = item.get("job")
        job_id = job.get("jobId") if isinstance(job, Mapping) else None
        sequence = item.get("afterSequence")
        if (not isinstance(job_id, str) or not job_id or len(job_id) > 256
                or not _graph_v1(job.get("schemaVersion", 1))
                or job_id in seen or type(sequence) is not int or not 0 <= sequence < 1 << 63):
            raise DriveClientError("graph_cursor_invalid")
        seen.add(job_id)
    if not _same_graph_value(cursor_scope.get("rootJob"), job_cursors[0]["job"]):
        raise DriveClientError("graph_cursor_invalid")


def _validate_published_graph_cursor(value: Any) -> bool:
    """Check the structural cursor guarantees needed before projecting a DTO.

    The Engine remains authoritative for canonical job references and the full
    observation scope.  The app nevertheless must reject an envelope that is
    missing the versioned cursor inventory, rather than treating a scope-only
    cursor as a successful status/watch response.
    """
    if not isinstance(value, Mapping):
        return False
    scope = value.get("scope")
    if not isinstance(scope, Mapping):
        return False
    tenant_id, scope_id = scope.get("tenantId"), scope.get("scopeId")
    if not isinstance(tenant_id, str) or not isinstance(scope_id, str):
        return False
    try:
        _validate_graph_cursor(value, tenant_id, scope_id)
    except DriveClientError:
        return False
    return True


def _validate_published_graph_projection(value: Any, cursor: Mapping[str, Any]) -> bool:
    """Validate the bounded projection/cursor inventory join.

    This mirrors the consumer-visible part of
    ``DistributedAgentJobProjection.Validate``.  Canonical job-reference
    validation stays in Engine; we only require the fields needed to prevent a
    cross-scope or cursor-inventory projection from advancing local state.
    """
    if not isinstance(value, Mapping) or not _graph_v1(value.get("contractVersion")) or value.get("advisoryOnly") is not True:
        return False
    scope = cursor.get("scope") if isinstance(cursor, Mapping) else None
    if not isinstance(scope, Mapping):
        return False
    if any(value.get(key) != scope.get(key) for key in (
            "tenantId", "scopeId", "correlationId", "graphSpecId", "graphFingerprint")):
        return False
    jobs = value.get("jobs")
    cursors = cursor.get("jobCursors")
    if not isinstance(jobs, list) or not isinstance(cursors, list) or len(jobs) != len(cursors):
        return False
    for row, item in zip(jobs, cursors):
        if not isinstance(row, Mapping) or not _graph_v1(row.get("contractVersion")):
            return False
        job = row.get("job")
        cursor_job = item.get("job") if isinstance(item, Mapping) else None
        sequence = row.get("sequence")
        if (not isinstance(job, Mapping) or not _same_graph_value(job, cursor_job)
                or not _same_graph_value(row.get("rootJob"), scope.get("rootJob"))
                or type(sequence) is not int or not 0 <= sequence <= item["afterSequence"]):
            return False
    return True


def _validate_published_graph_status(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    cursor = value.get("nextCursor")
    if not _validate_published_graph_cursor(cursor):
        return False
    return _validate_published_graph_projection(value.get("projection"), cursor)


def _validate_published_graph_watch(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    cursor, next_cursor = value.get("cursor"), value.get("nextCursor")
    if not _validate_published_graph_cursor(cursor) or not _validate_published_graph_cursor(next_cursor):
        return False
    cursor_scope = cursor.get("scope")
    next_scope = next_cursor.get("scope")
    if not _same_graph_value(cursor_scope, next_scope):
        return False
    previous = cursor.get("jobCursors")
    following = next_cursor.get("jobCursors")
    changed = value.get("changedJobs")
    if not isinstance(previous, list) or not isinstance(following, list) or not isinstance(changed, list):
        return False
    if len(previous) != len(following):
        return False
    expected: dict[str, Mapping[str, Any]] = {}
    for before, after in zip(previous, following):
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            return False
        before_job = before.get("job")
        after_job = after.get("job")
        if (not isinstance(before_job, Mapping) or not isinstance(after_job, Mapping)
                or not _same_graph_value(before_job, after_job)
                or type(before.get("afterSequence")) is not int
                or type(after.get("afterSequence")) is not int
                or after["afterSequence"] < before["afterSequence"]):
            return False
        if after["afterSequence"] > before["afterSequence"]:
            expected[after_job["jobId"]] = after_job
    if len(changed) != len(expected):
        return False
    seen: set[str] = set()
    for item in changed:
        if not isinstance(item, Mapping) or not isinstance(item.get("jobId"), str):
            return False
        job_id = item["jobId"]
        if job_id in seen or job_id not in expected or not _same_graph_value(item, expected[job_id]):
            return False
        seen.add(job_id)
    return _validate_published_graph_projection(value.get("projection"), next_cursor)


def _validate_published_graph_control(value: Mapping[str, Any]) -> bool:
    """Validate the safe, published shape of GraphJobExecutionControlResult."""
    if not _graph_v1(value.get("schemaVersion")) or value.get("operation") != "cancel":
        return False
    tree, rows = value.get("tree"), value.get("rows")
    if not isinstance(tree, Mapping) or not isinstance(rows, list):
        return False
    if not _graph_v1(tree.get("schemaVersion")) or not isinstance(tree.get("rootJob"), Mapping):
        return False
    bindings = tree.get("bindings")
    if not isinstance(bindings, list) or not 1 <= len(bindings) <= 4096 or len(rows) != len(bindings):
        return False
    # JobTreeProjection is root-first. Every row must correspond exactly to
    # one unique binding. Do not expose any of that lineage to the browser.
    expected = {}
    for binding in bindings:
        if not isinstance(binding, Mapping) or not isinstance(binding.get("job"), Mapping):
            return False
        key = binding["job"].get("jobId")
        if (not isinstance(key, str) or not key.strip() or key in expected
                or not _same_graph_value(binding.get("rootJob"), tree["rootJob"])):
            return False
        expected[key] = binding
    if not _same_graph_value(bindings[0]["job"], tree["rootJob"]):
        return False
    for row in rows:
        binding = row.get("binding") if isinstance(row, Mapping) else None
        if not isinstance(binding, Mapping) or not isinstance(binding.get("job"), Mapping):
            return False
        key = binding["job"].get("jobId")
        if not isinstance(key, str) or not _same_graph_value(expected.pop(key, None), binding):
            return False
    return not expected


def _validated_publication(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize the caller-owned retained-publication metadata.

    Tenant, actor, storage and provider fields are intentionally not accepted.
    The Engine remains the authority for those values.  Record-struct IDs are
    sent in their canonical ``{value: ...}`` wire form used by the SDK.
    """
    required = {
        "fileName", "role", "kind", "classification", "subjectIds",
        "allowedPurposes", "consentRequiredPurposes", "retentionPolicyId",
        "retentionClass", "idempotencyKey",
    }
    optional = {"sessionId", "correlationId", "traceparent"}
    if set(value) - required - optional or not required.issubset(value):
        raise DriveClientError("publication_metadata_invalid")

    def bounded_string(key: str, maximum: int = 256) -> str:
        candidate = value.get(key)
        if not isinstance(candidate, str) or not candidate or len(candidate) > maximum:
            raise DriveClientError("publication_metadata_invalid")
        return candidate

    def string_list(key: str) -> list[str]:
        candidate = value.get(key)
        if not isinstance(candidate, list) or len(candidate) > 32:
            raise DriveClientError("publication_metadata_invalid")
        if any(not isinstance(item, str) or not item or len(item) > 128 for item in candidate):
            raise DriveClientError("publication_metadata_invalid")
        return list(candidate)

    subjects = string_list("subjectIds")
    policy = value.get("retentionPolicyId")
    if isinstance(policy, str) and policy:
        policy = {"value": policy}
    if not isinstance(policy, Mapping) or set(policy) != {"value"} or not isinstance(policy.get("value"), str) or not policy["value"]:
        raise DriveClientError("publication_metadata_invalid")

    # MediaArtifactKind is an SDK enum without a JSON string converter on the
    # graph broker route.  Keep this diagnostic consumer intentionally narrow:
    # SourceMedia is the only permitted import kind and its canonical wire
    # value is numeric 1.  Do not guess or expand the provider-facing enum.
    kind = value.get("kind")
    if kind == "SourceMedia":
        kind = 1
    elif type(kind) is not int or kind != 1:
        raise DriveClientError("publication_metadata_invalid")

    output: dict[str, Any] = {
        "fileName": bounded_string("fileName", 512),
        "role": bounded_string("role"),
        "kind": kind,
        "classification": bounded_string("classification", 64),
        "subjectIds": [{"value": subject} for subject in subjects],
        "allowedPurposes": string_list("allowedPurposes"),
        "consentRequiredPurposes": string_list("consentRequiredPurposes"),
        "retentionPolicyId": {"value": policy["value"]},
        "retentionClass": bounded_string("retentionClass", 64),
        "idempotencyKey": bounded_string("idempotencyKey", 256),
    }
    for key in optional:
        candidate = value.get(key)
        if candidate is not None:
            if not isinstance(candidate, str) or not candidate or len(candidate) > 256:
                raise DriveClientError("publication_metadata_invalid")
            output[key] = candidate
    return output


def _safe_record(value: Mapping[str, Any]) -> dict[str, Any]:
    scalar_allowed = {
        "connectionId", "providerId", "signInMode", "credentialState", "state", "collectionRef", "collectionId",
        "assetId", "selectionRef", "opaqueSelectionRef", "displayName", "name", "mimeType", "sizeBytes", "modifiedAtUtc", "kind", "isReady",
        "isConfigured", "isSignInAvailable", "version", "sha256Checksum", "md5Checksum",
        "isShortcut", "shortcutEligible", "driveType", "view", "locationKind", "locationRef", "driveId",
        "retainedArtifactId", "artifactId", "contentSha256", "contentType", "state", "reasonCode",
        "contentHash", "byteSize", "payloadSchemaId",
        "receiptId", "operationRef", "graphInvocationRef", "status", "isSuccess", "verified", "materialized",
    }
    output = {
        key: value[key]
        for key in scalar_allowed
        if key in value and type(value[key]) in (str, int, float, bool)
    }
    capability = value.get("canDownload")
    if not (type(capability) is bool
            or (isinstance(capability, str) and capability.casefold() in {"true", "false"})):
        metadata = value.get("metadata")
        capability = metadata.get("driveCanDownload") if isinstance(metadata, Mapping) else None
    if type(capability) is bool:
        output["canDownload"] = capability
    elif isinstance(capability, str) and capability.casefold() in {"true", "false"}:
        output["canDownload"] = capability.casefold() == "true"
    for key in ("artifactId", "retainedArtifactId"):
        candidate = value.get(key)
        if isinstance(candidate, Mapping) and set(candidate) == {"value"} and isinstance(candidate.get("value"), str):
            output[key] = candidate["value"]
    for key in ("requiredScopes", "reasonCodes"):
        candidate = value.get(key)
        if (
            isinstance(candidate, list)
            and len(candidate) <= 32
            and all(isinstance(item, str) and len(item) <= 128 for item in candidate)
        ):
            output[key] = list(candidate)
    return output


def _append_safe_graph_fields(output: dict[str, Any], result: Mapping[str, Any]) -> None:
    """Project graph lifecycle DTOs without exposing job-tree/provider detail."""
    for key in ("invocationRef", "scopeId", "rootJobId", "graphHash", "expiresUtc", "contractVersion"):
        value = result.get(key)
        if type(value) in (str, int):
            output[key] = value
    status = result.get("status")
    if isinstance(status, Mapping):
        statuses = _graph_status_values(status)
        if statuses:
            output["graphStatuses"] = statuses[:32]
    elif isinstance(status, str) and len(status) <= 64:
        output["graphStatuses"] = [status]
    for key in ("operation", "operationRef"):
        value = result.get(key)
        if isinstance(value, str) and len(value) <= 128:
            output[key] = value
    status = result.get("status")
    watch = result.get("watch")
    for container in (status, watch):
        if not isinstance(container, Mapping):
            continue
        cursor = container.get("nextCursor")
        if isinstance(cursor, Mapping):
            # A scope-only cursor can look route-bound while dropping the job
            # sequence that makes continuation safe.  Expose only the
            # published, versioned cursor inventory to the browser projection.
            if _validate_published_graph_cursor(cursor):
                output["graphNextCursor"] = cursor


def _graph_status_values(value: Any, *, depth: int = 0) -> list[str]:
    if depth > 8:
        return []
    values: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in {"status", "state", "outcome", "currentState"} and isinstance(item, str) and len(item) <= 64:
                values.append(item)
            elif isinstance(item, (Mapping, list)):
                values.extend(_graph_status_values(item, depth=depth + 1))
    elif isinstance(value, list):
        for item in value[:128]:
            values.extend(_graph_status_values(item, depth=depth + 1))
    return values


def _normalize_graph_status(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    return value.casefold().replace("_", "").replace("-", "")


def _graph_ticket_consumed(binding: Mapping[str, Any]) -> bool:
    return bool(binding.get("submitted") or binding.get("cancelBeforeSubmit"))


def _graph_result_terminal(result: Mapping[str, Any]) -> bool:
    terminal = {
        "completed", "completedwithfailures", "succeeded", "failed", "cancelled",
        "canceled", "queuetimeout", "timedout", "lost", "superseded",
    }
    projected = result.get("graphStatuses")
    values = projected if isinstance(projected, list) else _graph_status_values(result)
    statuses = [normalized for value in values if (normalized := _normalize_graph_status(value))]
    if not statuses:
        return False
    return all(value in terminal for value in statuses)
