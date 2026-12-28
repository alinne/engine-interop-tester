"""Loopback-only presentation bridge; Engine remains the connection authority."""
from contextlib import contextmanager
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import secrets
import socket
from socketserver import ThreadingMixIn
import threading
import time
from urllib.parse import urlsplit, parse_qs

WEB = Path(__file__).with_name("web")
ACTIONS = frozenset((
    "readiness", "start", "status", "clearLocalSession", "connections", "collections", "assets",
    "browse", "acquire", "inspect", "verifiedRead", "verify", "materialize", "dicomCatalog", "dicomFrame",
    "release", "delete", "revoke", "graph",
    "acquireBegin", "verifiedReadBegin", "dicomCatalogBegin", "dicomFrameBegin",
    "verifiedReadProgress", "verifiedReadCancel",
    "graphPrepareBrowse", "graphPrepareAcquire", "graphSubmitBrowse", "graphSubmitAcquire",
    "graphStatus", "graphWatch", "graphCancel",
))
PAYLOAD_KEYS = frozenset((
    "connectionId", "collectionRef", "assetId", "selectionRef", "opaqueSelectionRef",
    "continuationToken", "view", "locationKind", "locationRef", "driveId", "pageSize",
    "maximumBytes", "maximumDurationSeconds", "publication",
    "retainedArtifactId", "artifactId", "operationRef", "graphInvocationRef",
    "purpose", "relativeOutputPath", "idempotencyKey", "sessionId", "correlationId", "traceparent",
    "graphKind", "graphScopeId", "graphCursor", "explicitRetry", "pageReceipt",
))
_NUMERIC_PAYLOAD_KEYS = frozenset(("pageSize", "maximumBytes", "maximumDurationSeconds"))
_PUBLICATION_KEYS = frozenset((
    "fileName", "role", "kind", "classification", "subjectIds", "allowedPurposes",
    "consentRequiredPurposes", "retentionPolicyId", "retentionClass", "idempotencyKey",
    "sessionId", "correlationId", "traceparent",
))
_OPAQUE_ARTIFACT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}\Z")


def _valid_payload(payload):
    if not isinstance(payload, dict) or set(payload) - PAYLOAD_KEYS:
        return False
    for key, value in payload.items():
        if key == "publication":
            if not isinstance(value, dict) or set(value) - _PUBLICATION_KEYS:
                return False
            for nested_key, nested_value in value.items():
                if nested_key in {"subjectIds", "allowedPurposes", "consentRequiredPurposes"}:
                    if not isinstance(nested_value, list) or len(nested_value) > 32 or any(
                        not isinstance(item, str) or not item or len(item) > 128 for item in nested_value
                    ):
                        return False
                elif nested_key == "retentionPolicyId":
                    if not isinstance(nested_value, str) or not nested_value or len(nested_value) > 256:
                        return False
                elif not isinstance(nested_value, str) or not nested_value or len(nested_value) > 4096:
                    return False
            continue
        if key == "explicitRetry":
            if not isinstance(value, bool):
                return False
            continue
        if key == "graphKind":
            if not isinstance(value, str) or value not in {"browse", "acquire"}:
                return False
            continue
        if key == "graphScopeId":
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value):
                return False
            continue
        if key == "graphCursor":
            if not isinstance(value, dict):
                return False
            try:
                if len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > 1024 * 1024:
                    return False
            except (TypeError, ValueError):
                return False
            continue
        if key in _NUMERIC_PAYLOAD_KEYS:
            if not isinstance(value, (str, int)) or isinstance(value, bool) or len(str(value)) > 32:
                return False
            continue
        if not isinstance(value, str) or len(value) > 4096:
            return False
    return True


_READ_QUERY = frozenset(("verifiedReadProgress", "verifiedReadCancel"))


class _Read:
    """The HTTP loop owns the ticket. Only this worker may call the client during a read."""

    def __init__(self, client, payload, action):
        self.action = action
        self.ticket = secrets.token_hex(16)
        self.last_seen = time.monotonic()
        self.expired = False
        self.control = client.new_read_control()
        self.result = {"action": action, "isSuccess": False, "reasonCodes": ["diagnostic_request_failed"]}
        self.worker = threading.Thread(target=self._run, args=(client, payload), daemon=False)

    def _run(self, client, payload):
        try:
            if self.action == "acquire":
                self.result = client.acquire_for_ticket(payload, self.control)
            else:
                self.result = client.execute(self.action, payload, read_control=self.control)
        except Exception:
            # Never include provider, transport or credential details in a worker failure.
            pass

    def joined(self, seconds=0):
        self.worker.join(seconds)
        return not self.worker.is_alive()


class _LoopbackServer(ThreadingMixIn, HTTPServer):
    # Bound even unauthenticated sockets. Only a ticket-matched cancellation
    # may reach the client alongside an inline acquisition.
    current_read = None
    input_seconds = 5
    read_idle_seconds = 15
    expired_ticket = None
    active = None
    cancelling = False
    closing = False

    def __init__(self, address, handler, client):
        self._slots = threading.BoundedSemaphore(6)
        self._gate = threading.Lock()
        self._client = client
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    @contextmanager
    def dispatch(self, action):
        with self._gate:
            if self.closing or self.cancelling:
                slot = None
            elif self.active is None:
                self.active = action
                slot = "primary"
            elif self.active == "graphSubmitAcquire" and action == "graphCancel":
                self.cancelling = True
                slot = "cancel"
            else:
                slot = None
        try:
            yield slot
        finally:
            with self._gate:
                if slot == "primary":
                    self.active = None
                elif slot == "cancel":
                    self.cancelling = False

    def service_actions(self):
        with self._gate:
            if self.active is None and not self.cancelling and not self.closing:
                self.expire_read()

    def expire_read(self):
        read = self.current_read
        now = time.monotonic()
        if self.expired_ticket and now >= self.expired_ticket[1]:
            self.expired_ticket = None
        if read and (read.expired or now - read.last_seen >= self.read_idle_seconds):
            read.expired = True
            read.control.cancel()
            if read.joined():
                # Keep only a short-lived confirmation. Expired reads can never
                # recover a previous account's metadata or a successful result.
                self.expired_ticket = (read.ticket, now + 30, read.action)
                self.current_read = None

    def can_dispatch(self):
        read = self.current_read
        if read and not read.joined():
            return False
        # A later command may change accounts. Forget any undelivered result.
        self.current_read = None
        self.expired_ticket = None
        return True

    def server_close(self):
        with self._gate:
            self.closing = True
        if hasattr(self._client, "stop_transports"):
            self._client.stop_transports()
        read = self.current_read
        if read is not None:
            read.control.cancel()
        # ThreadingMixIn joins both original request handlers before we
        # inspect a possibly just-started read or release its ticket.
        super().server_close()
        self.expired_ticket = None
        if self.current_read:
            self.current_read.control.cancel()
            if not self.current_read.joined(5):
                raise RuntimeError("verified_read_shutdown_unconfirmed")
            self.current_read = None


def make_server(client, port=8765):
    cookie = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def handle(self):
            # A per-read timeout alone cannot stop a trickle of request
            # headers. Allow one bounded request per socket, including its body.
            def stop_input():
                try:
                    self.connection.shutdown(socket.SHUT_RD)
                except OSError:
                    pass
            timer = self.input_deadline = threading.Timer(self.server.input_seconds, stop_input)
            timer.start()
            try:
                super().handle()
            finally:
                timer.cancel()
                timer.join()

        def log_message(self, *args):
            # Provider state, file names and account identifiers never enter access logs.
            pass

        def send_body(self, status, body, content_type="application/json", set_cookie=False, *, new_csrf=None):
            data = json.dumps(body).encode() if content_type == "application/json" else body
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.send_header("Connection", "close")
            if set_cookie:
                self.send_header("Set-Cookie", f"drive_session={cookie}; HttpOnly; SameSite=Strict; Path=/")
            if new_csrf is not None:
                self.send_header("X-Drive-CSRF", new_csrf)
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = True

        def reject(self, status=403, reason="diagnostic_request_denied"):
            self.send_body(status, {"isSuccess": False, "reasonCodes": [reason]})

        def host_allowed(self):
            return self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"]

        def has_cookie(self):
            try:
                parsed = SimpleCookie(self.headers.get("Cookie", ""))
                value = parsed.get("drive_session")
                return value is not None and secrets.compare_digest(value.value, cookie)
            except Exception:
                return False

        def current_session(self):
            supplied = self.headers.get_all("X-Drive-CSRF", [])
            with self.server._gate:
                return (len(supplied) == 1 and supplied[0].isascii()
                        and secrets.compare_digest(supplied[0], csrf))

        def do_GET(self):
            self.input_deadline.cancel()
            if not self.host_allowed():
                return self.reject()
            # Only the fixed OAuth return accepts a cross-site navigation.
            # Its Engine-issued state replaces the Strict cookie here only.
            if urlsplit(self.path).path == "/oauth/callback/google-drive":
                with self.server.dispatch("callback") as slot:
                    if not slot:
                        return self.reject(409, "diagnostic_request_busy")
                    return self.oauth_callback()
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.reject()
            if self.path == "/session":
                if not self.has_cookie():
                    return self.reject()
                # An account switch can strand an old ticket. Observe only
                # worker lifetime, without renewing it or consuming its result.
                with self.server._gate:
                    read = self.server.current_read
                    busy = self.server.active is not None or self.server.cancelling or (read is not None and not read.joined())
                    session = {"csrf": csrf, "readBusy": busy}
                return self.send_body(200, session)
            assets = {"/": ("index.html", "text/html; charset=utf-8"),
                      "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                      "/style.css": ("style.css", "text/css; charset=utf-8")}
            if self.path not in assets:
                return self.reject(404, "diagnostic_route_not_found")
            filename, media_type = assets[self.path]
            self.send_body(200, (WEB / filename).read_bytes(), media_type, set_cookie=self.path == "/")

        def oauth_callback(self):
            if len(self.path) > 16384 or self.headers.get("Sec-Fetch-Mode") not in (None, "navigate"):
                return self.reject(400)
            provider_error = False
            try:
                parsed = parse_qs(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=12)
                # Google may append these informational fields; they confer no
                # authority and are discarded rather than forwarded to Engine.
                allowed = {"state", "code", "error", "error_description", "error_uri", "scope", "authuser", "prompt", "hd", "iss"}
                if set(parsed) - allowed or any(len(values) != 1 or len(values[0]) > 4096 for values in parsed.values()):
                    return self.reject(400)
                # Google's optional issuer identifies this fixed provider; it
                # never selects an endpoint or changes Engine's state binding.
                if "iss" in parsed and parsed["iss"] != ["https://accounts.google.com"]:
                    return self.reject(400)
                query = {key: values[0] for key, values in parsed.items() if key in {"state", "code", "error"}}
                if not self.server.can_dispatch():
                    return self.reject(409, "engine_read_in_progress")
                result = client.complete_callback(query)
                provider_error = "error" in query
                success = not provider_error and result.get("isSuccess") is True
            except Exception:
                success = False
            if success:
                text = b"Google sign-in returned successfully. You can return to the test app and choose Check sign-in result.\n"
            elif provider_error:
                text = b"Google sign-in did not complete. Return to the test app to sign in again.\n"
            else:
                text = (b"Google sign-in could not be confirmed. Return to the original test app tab and choose "
                        b"Check sign-in result before starting a new sign-in.\n")
            self.send_body(200 if success else 400, text, "text/plain; charset=utf-8")

        def read_query(self, action, payload):
            if (not isinstance(payload, dict) or set(payload) != {"readId"}
                    or not isinstance(payload["readId"], str)
                    or not re.fullmatch(r"[0-9a-f]{32}", payload["readId"])):
                return self.reject(400)
            self.server.expire_read()
            read = self.server.current_read
            expired = self.server.expired_ticket
            if expired and secrets.compare_digest(expired[0], payload["readId"]):
                if action == "verifiedReadCancel":
                    return self.send_body(200, {"state": "stopping"})
                self.server.expired_ticket = None
                return self.send_body(200, {"state": "closed", "result": {"action": expired[2],
                                     "isSuccess": False, "reasonCodes": ["verified_read_expired"]}})
            if read is None or not secrets.compare_digest(read.ticket, payload["readId"]):
                return self.reject(404, "verified_read_unknown")
            if read.expired:
                return self.send_body(200, {"state": "stopping"})
            read.last_seen = time.monotonic()
            if action == "verifiedReadCancel":
                read.control.cancel()
                # A stop request is not a receipt for completed cleanup.
                return self.send_body(200, {"state": "stopping"})
            if read.joined():
                self.server.current_read = None
                return self.send_body(200, {"state": "closed", "result": read.result})
            count, total = read.control.progress
            return self.send_body(200, {"state": "pending", "bytesRead": count, "totalBytes": total})

        def begin_read(self, payload, action):
            # Direct acquisition uses the same validated selection and publication
            # builder as synchronous acquire. Reader-only fields do not apply.
            if action != "acquire" and (set(payload) - {"connectionId", "retainedArtifactId", "artifactId", "purpose"}
                    or ("retainedArtifactId" in payload and not payload.get("connectionId", "").strip())
                    or ("artifactId" in payload and "connectionId" not in payload)
                    or ("purpose" in payload and (not payload["purpose"].strip() or len(payload["purpose"]) > 128))):
                return self.reject(400)
            if not hasattr(client, "new_read_control"):
                return self.reject(503, "diagnostic_configuration_required")
            read = _Read(client, payload, action)
            self.server.current_read = read
            try:
                read.worker.start()
            except RuntimeError:
                self.server.current_read = None
                return self.reject(503, "diagnostic_request_failed")
            return self.send_body(200, {"state": "pending", "readId": read.ticket})

        def do_POST(self):
            nonlocal csrf
            expected_origin = f"http://127.0.0.1:{self.server.server_port}"
            if (not self.host_allowed() or not self.has_cookie()
                    or self.headers.get_all("Origin") != [expected_origin]
                    or not self.current_session()):
                return self.reject()
            if self.path != "/action":
                return self.reject(404, "diagnostic_route_not_found")
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                return self.reject(400)
            if length < 0 or length > 16384 or self.headers.get("Transfer-Encoding"):
                return self.reject(413, "diagnostic_request_too_large")
            if self.headers.get_content_type() != "application/json":
                return self.reject(415)
            try:
                raw = self.rfile.read(length)
                self.input_deadline.cancel()
                if len(raw) != length:
                    return self.reject(400)
                request = json.loads(raw)
                if (not isinstance(request, dict) or set(request) - {"action", "payload"}
                        or not isinstance(request.get("action"), str) or request["action"] not in ACTIONS):
                    return self.reject(400, "diagnostic_action_not_allowed")
                payload = request.get("payload", {})
                # Sign-out can complete while this request is reading its body.
                # Recheck under the dispatch slot before touching any state.
                if request["action"] in _READ_QUERY:
                    with self.server.dispatch(request["action"]) as slot:
                        if not self.current_session():
                            return self.reject()
                        if not slot:
                            return self.reject(409, "diagnostic_request_busy")
                        return self.read_query(request["action"], payload)
                if not _valid_payload(payload):
                    return self.reject(400)
                # Browse is metadata-only, and acquisition is always an
                # explicit selected-asset action.  The bridge never starts an
                # acquisition from a list response or a missing selection.
                action = request["action"]
                if action == "clearLocalSession" and payload:
                    return self.reject(400)
                if action in {"acquire", "acquireBegin"} and not (payload.get("selectionRef") or payload.get("opaqueSelectionRef") or payload.get("assetId")):
                    return self.reject(400, "asset_selection_required")
                if action in {"dicomCatalog", "dicomCatalogBegin", "dicomFrame", "dicomFrameBegin"}:
                    if (set(payload) != {"connectionId", "retainedArtifactId"}
                            or not isinstance(payload["connectionId"], str) or not payload["connectionId"].strip()
                            or not isinstance(payload["retainedArtifactId"], str)
                            or not _OPAQUE_ARTIFACT_ID.fullmatch(payload["retainedArtifactId"])):
                        return self.reject(400)
                if action in {"inspect", "verifiedRead", "verifiedReadBegin", "verify", "materialize", "release", "delete"}:
                    references = [payload.get(key) for key in ("retainedArtifactId", "artifactId") if key in payload]
                    if len(references) != 1 or not isinstance(references[0], str) or not _OPAQUE_ARTIFACT_ID.fullmatch(references[0]):
                        return self.reject(400, "retained_artifact_id_required")
                if action == "delete":
                    if not isinstance(payload.get("purpose"), str) or not payload["purpose"]:
                        return self.reject(400, "delete_purpose_required")
                    if not isinstance(payload.get("idempotencyKey"), str) or not payload["idempotencyKey"]:
                        return self.reject(400, "delete_idempotency_key_required")
                if "pageReceipt" in payload and (action != "browse" or not payload.get("continuationToken")
                                                 or not re.fullmatch(r"[a-f0-9]{32}", payload["pageReceipt"])):
                    return self.reject(400)
                if action == "browse":
                    if payload.get("explicitRetry") and "pageReceipt" not in payload:
                        return self.reject(400)
                    location_kind = payload.get("locationKind")
                    if location_kind is not None and location_kind not in {
                        "my_drive_root", "shared_with_me", "shared_drives", "shared_drive", "folder"
                    }:
                        return self.reject(400, "browse_location_invalid")
            except (ValueError, TimeoutError):
                return self.reject(400)
            new_csrf = None
            try:
                with self.server.dispatch(action) as slot:
                    if not self.current_session():
                        return self.reject()
                    if not slot:
                        return self.reject(409, "diagnostic_request_busy")
                    if slot == "cancel":
                        result = client.execute(action, payload, during_submit=True)
                    else:
                        if not self.server.can_dispatch():
                            return self.reject(409, "engine_read_in_progress")
                        if action in {"acquireBegin", "verifiedReadBegin", "dicomCatalogBegin", "dicomFrameBegin"}:
                            return self.begin_read(payload, action.removesuffix("Begin"))
                        if action == "clearLocalSession":
                            # can_dispatch has joined the worker and retired its one-shot result.
                            # This local action must never resolve an Engine operation.
                            replacement = secrets.token_urlsafe(32)
                            client.clear_local_session()
                            with self.server._gate:
                                csrf = new_csrf = replacement
                            result = {"action": action, "isSuccess": True, "reasonCodes": []}
                        else:
                            result = client.execute(action, payload)
            except ValueError as error:
                # DriveClientError is a sanitized, UI-safe validation reason.
                # Preserve it so the browser can correct the request, while
                # keeping arbitrary exception text out of the response.
                reason = str(error)
                if not re.fullmatch(r"[a-z0-9][a-z0-9_:-]{0,127}", reason):
                    reason = "diagnostic_request_failed"
                result = {"isSuccess": False, "reasonCodes": [reason]}
            except Exception:
                result = {"isSuccess": False, "reasonCodes": ["diagnostic_request_failed"]}
            self.send_body(200, result, new_csrf=new_csrf)

    return _LoopbackServer(("127.0.0.1", port), Handler, client)


if __name__ == "__main__":
    from engine_client import Config, DriveClient
    class UnconfiguredClient:
        def execute(self, action, payload):
            return {"isSuccess": False, "reasonCodes": ["diagnostic_configuration_required"]}
    try:
        configuration = Config.from_env()
        client = DriveClient(configuration)
    except ValueError:
        client = UnconfiguredClient()
        print("Engine configuration missing/invalid; UI inspection only. See docs/drive-diagnostics.md.")
    try:
        application = make_server(client)
    except OSError:
        raise SystemExit("Diagnostic port unavailable.") from None
    print("Drive diagnostic: http://127.0.0.1:8765 — Ctrl+C to stop. No live-account qualification is claimed.")
    try:
        application.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        application.server_close()
