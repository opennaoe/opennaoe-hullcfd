# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Start the loopback-only GUI: python -m shipcfd.gui --workspace PATH."""

from __future__ import annotations

import argparse
import errno
import hmac
import json
import os
import re
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from shipcfd.cluster import MAX_ARCHIVE, ClusterManager
from shipcfd.config import ConfigError
from shipcfd.gui.assets import document
from shipcfd.gui.execution import ExecutionService
from shipcfd.gui.geometry import bow_direction, condition_geometry, mesh_yplus_estimates
from shipcfd.gui.storage import WorkspaceStorage
from shipcfd.gui.uploads import (
    MAX_HULL_UPLOAD,
    resolve_upload,
    save_upload,
    upload_info,
)
from shipcfd.gui.workspace import Conflict, InputError, PreparationWorkspace
from shipcfd.local_jobs import JobError
from shipcfd.native_runtime import NativeRuntime
from shipcfd.post import PostProcessingError
from shipcfd.scope import FULL_NAME
from shipcfd.transfer_storage import require_free_space

MAX_BODY = 12 * 1024 * 1024
REQUEST_IO_TIMEOUT = 5


class Server(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True

    def __init__(self, workspace, port=0, *, runtime=None):
        self.workspace = workspace
        self.token = secrets.token_urlsafe(32)
        self.receive_lock = threading.Lock()
        self.geometry_lock = threading.Lock()
        self.bow_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), Handler)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.authority}"
        try:
            self.execution = ExecutionService(workspace, runtime)
            self.cluster = ClusterManager(self.execution)
            self.storage = WorkspaceStorage(self.execution)
        except Exception:
            self.server_close()
            raise

    def server_close(self):
        if hasattr(self, "execution"):
            self.execution.request_close()
        super().server_close()
        if hasattr(self, "execution"):
            self.execution.close()

    @property
    def launch_url(self):
        return f"{self.origin}/#session={self.token}"


def _reject_constant(value):
    raise InputError(f"Nonfinite JSON value: {value}")


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InputError("Duplicate JSON key")
        result[key] = value
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = "ShipCFDLocal/0.1"

    def setup(self):
        super().setup()
        # Browsers may open speculative connections without sending a request.
        # Every handler is joined at shutdown, including idle connections and
        # incomplete headers/bodies, so none may wait indefinitely on socket I/O.
        # This is an I/O inactivity bound; it does not time-limit CFD operations.
        self.connection.settimeout(REQUEST_IO_TIMEOUT)

    def log_message(self, format, *args):
        # No request bodies, filenames, query strings or session tokens in logs.
        pass

    def _send(self, code, data, *, html=False, nonce=""):
        body = data.encode() if html else json.dumps(data, allow_nan=False).encode()
        self.send_response(code)
        self.send_header(
            "Content-Type", "text/html; charset=utf-8" if html else "application/json"
        )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if html:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; "
                f"script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                "connect-src 'self'; img-src data:; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
            )
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # Closing a tab or cancelling a request is ordinary client behaviour.
            # Header flushes can fail too; never try to send a second status.
            # Keep backend/serialization failures outside this narrow I/O guard.
            self.close_connection = True

    def _download(self, body, mime, filename):
        size = len(body)
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        try:
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # As for file downloads, sending has started. The declared length
            # identifies a truncated attachment; appending an error corrupts it.
            self.close_connection = True

    def _download_file(self, path, mime, filename):
        # Large hulls and cluster packages never become one in-memory response.
        started = False
        try:
            with path.open("rb") as incoming:
                size = path.stat().st_size
                started = True
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(size))
                self.send_header(
                    "Content-Disposition", f'attachment; filename="{filename}"'
                )
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.end_headers()
                while block := incoming.read(64 * 1024):
                    self.wfile.write(block)
        except OSError:
            if not started:
                raise
            # The response may already be partially written. A second status
            # would corrupt it; the declared Content-Length exposes truncation.
            self.close_connection = True

    def _parameters(self, required, optional=()):
        values = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        if (
            not set(required).issubset(values)
            or set(values) - set(required) - set(optional)
            or any(len(v) != 1 for v in values.values())
        ):
            raise InputError("Unsupported request parameters")
        return {k: v[0] for k, v in values.items()}

    def _access(self, *, mutation=False):
        if self.headers.get_all("Host") != [self.server.authority]:
            self._send(403, {"error": "Unrecognized local host"})
            return False
        origins = self.headers.get_all("Origin", [])
        if (origins and origins != [self.server.origin]) or (mutation and not origins):
            self._send(403, {"error": "Unrecognized request origin"})
            return False
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            self._send(403, {"error": "Cross-site request rejected"})
            return False
        if urlsplit(self.path).path != "/":
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not hmac.compare_digest(
                auth[0].encode(), f"Bearer {self.server.token}".encode()
            ):
                self._send(
                    401, {"error": "Reopen the application using its launcher URL"}
                )
                return False
        return True

    def do_GET(self):
        if not self._access():
            return
        path = urlsplit(self.path).path
        if path == "/":
            nonce = secrets.token_hex(16)
            self._send(200, document(demo=False, nonce=nonce), html=True, nonce=nonce)
        elif path == "/api/v1/health":
            # No disk scans or workspace/queue locks on launcher readiness.
            self._send(
                200,
                {
                    "schema": "shipcfd.health/1",
                    "closing": self.server.execution.closing.is_set(),
                },
            )
        elif path == "/api/v1/activity":
            # For Setup, before it asks to close a running application. Lock-free, like health.
            self._send(
                200,
                {
                    "schema": "shipcfd.activity/1",
                    "work": self.server.execution.queue.activity(),
                },
            )
        elif path == "/api/v1/project":
            self._download(
                json.dumps(
                    self.server.execution.projects.state(), allow_nan=False, indent=2
                ).encode(),
                "application/json",
                "OpenNAOE-HullCFD.hullcfd",
            )
        elif path == "/api/v1/project-state":
            try:
                self._send(200, self.server.execution.projects.client_state())
            except (InputError, ValueError, OSError) as exc:
                self._send(400, {"error": str(exc)})
        elif path == "/api/v1/folder-open-status":
            try:
                query = self._parameters(("request_id",))
                self._send(200, self.server.storage.folders.status(query["request_id"]))
            except (InputError, ValueError) as exc:
                self._send(409, {"error": str(exc)})
        elif path == "/api/v1/water-properties":
            try:
                from shipcfd.water_properties import water_properties

                query = self._parameters(("water_type", "temperature_c"))
                self._send(
                    200,
                    water_properties(
                        query["water_type"], float(query["temperature_c"])
                    ),
                )
            except (ValueError, TypeError) as exc:
                self._send(400, {"error": str(exc)})
        elif path in {"/api/v1/hull-upload", "/api/v1/cluster-export"}:
            try:
                if path.endswith("hull-upload"):
                    query = self._parameters(("upload_id",))
                    data = upload_info(self.server.workspace.path, query["upload_id"])
                    file = resolve_upload(
                        self.server.workspace.path, data["upload_id"], data["filename"]
                    )
                    self._download_file(
                        file,
                        "application/octet-stream",
                        "hull" + Path(data["filename"]).suffix.lower(),
                    )
                else:
                    query = self._parameters(("run_id", "export_id"))
                    self._download_file(
                        *self.server.cluster.download(
                            query["run_id"], query["export_id"]
                        )
                    )
            except (
                InputError,
                ConfigError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                self._send(409, {"error": str(exc)})
        elif path == "/api/v1/state":
            try:
                # Publishing an analysis can outlast a browser request. Only clients
                # that opt in can receive a pending reply instead of a full snapshot.
                execution = self.server.execution
                poll = urlsplit(self.path).query == "wait_for_results=0"
                with execution.lock:
                    # Catalogue uses this same RLock. Hold it through the snapshot
                    # so publication cannot start between the probe and the read.
                    if poll and not execution.results.lock.acquire(blocking=False):
                        state = None
                    else:
                        try:
                            prepared = self.server.workspace.state()
                            state = {
                                **prepared,
                                "case_names": self.server.workspace.case_names(),
                                **execution.state(prepared["runs"]),
                            }
                        finally:
                            if poll:
                                execution.results.lock.release()
                if state is None:
                    self._send(202, {"pending": "results"})
                else:
                    self._send(200, state)
            except (
                InputError,
                ConfigError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
                JobError,
            ) as exc:
                self._send(409, {"error": str(exc)})
        elif path in {
            "/api/v1/view-catalogue",
            "/api/v1/view-status",
            "/api/v1/view-data",
        }:
            try:
                manager = self.server.execution.viewer
                query = self._parameters(
                    ("run_id",) if path.endswith("catalogue") else ("view_id",)
                )
                result = (
                    manager.catalogue(query["run_id"])
                    if path.endswith("catalogue")
                    else manager.status(query["view_id"], data=path.endswith("data"))
                )
                self._send(200, result)
            except (
                InputError,
                ConfigError,
                JobError,
                OSError,
                ValueError,
                TypeError,
                KeyError,
            ) as exc:
                self._send(409, {"error": str(exc)})
        elif path in {"/api/v1/result", "/api/v1/download", "/api/v1/history"}:
            try:
                manager = self.server.execution.results
                if path == "/api/v1/result":
                    query = self._parameters(("run_id", "analysis_id"))
                    self._send(
                        200, manager.result(query["run_id"], query["analysis_id"])
                    )
                elif path == "/api/v1/history":
                    query = self._parameters(("run_id",))
                    self._send(200, manager.history(query["run_id"]))
                else:
                    query = self._parameters(("run_id", "kind"), ("analysis_id",))
                    self._download(
                        *manager.download(
                            query["run_id"], query.get("analysis_id"), query["kind"]
                        )
                    )
            except (
                InputError,
                ConfigError,
                JobError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                self._send(409, {"error": str(exc)})
        else:
            self._send(404, {"error": "Not found"})

    def do_POST(self):
        if not self._access(mutation=True):
            return
        path = urlsplit(self.path).path
        if path in {"/api/v1/hull-upload", "/api/v1/cluster-import"}:
            self._stream_upload(path)
            return
        if path not in {
            "/api/v1/prepare",
            "/api/v1/jobs",
            "/api/v1/analysis",
            "/api/v1/close",
            "/api/v1/view",
            "/api/v1/view-cancel",
            "/api/v1/project-save",
            "/api/v1/project-open",
            "/api/v1/solver-settings",
            "/api/v1/continuation-preview",
            "/api/v1/stop-advice",
            "/api/v1/continue-solve",
            "/api/v1/geometry-preview",
            "/api/v1/mesh-estimate",
            "/api/v1/bow-direction",
            "/api/v1/case-delete",
            "/api/v1/case-restore",
            "/api/v1/case-purge",
            "/api/v1/cluster-export",
            "/api/v1/stage-save",
            "/api/v1/review-wsl-memory",
            "/api/v1/wsl-memory-applied",
            "/api/v1/folder-open",
            "/api/v1/folder-open-claim",
            "/api/v1/folder-open-receipt",
        }:
            self._send(404, {"error": "Not found"})
            return
        if self.headers.get("Transfer-Encoding") is not None:
            self._send(400, {"error": "Transfer-Encoding is unsupported"})
            return
        if self.headers.get_content_type() != "application/json":
            self._send(415, {"error": "Expected application/json"})
            return
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) != 1
            or len(lengths[0]) > 8
            or not lengths[0].isascii()
            or not lengths[0].isdigit()
            or not 0 < int(lengths[0]) <= MAX_BODY
        ):
            self._send(413, {"error": "Request body must be between 1 byte and 12 MiB"})
            return
        try:
            data = self.rfile.read(int(lengths[0]))
            if len(data) != int(lengths[0]):
                raise InputError("Incomplete request body")
            request = json.loads(
                data, parse_constant=_reject_constant, object_pairs_hook=_object
            )
            if path == "/api/v1/close":
                # {"only_if_idle": true} is Setup's close after consent to close an idle application:
                # refused, with what is running, if work began meanwhile.
                if request == {"only_if_idle": True}:
                    answer = self.server.execution.request_close_if_idle()
                    if not answer:
                        work = "busy" if answer is None else self.server.execution.queue.activity()
                        self._send(200, {"closing": False, "work": work})
                        return
                elif request != {}:
                    raise InputError("Close expects an empty object")
                else:
                    self.server.execution.request_close()
                try:
                    self._send(200, {"closing": True})
                    self.wfile.flush()
                except OSError:
                    # A disconnected client cannot undo an accepted close.
                    pass
                finally:
                    # Always stop accepting requests, even if the client lost
                    # its acknowledgement. Otherwise the service keeps its
                    # workspace locks forever with closing=True.
                    threading.Thread(target=self.server.shutdown).start()
                return
            if self.server.execution.closing.is_set():
                raise Conflict("Service is closing; saved data is retained")
            if path == "/api/v1/prepare":
                with self.server.execution.lock:
                    result = self.server.workspace.prepare(request)
                    self.server.execution.projects.prepared(request["input"])
                    self.server.storage.sync(result["runs"])
            elif path == "/api/v1/stage-save":
                with self.server.execution.lock:
                    result = self.server.storage.save(request)
            elif path in {"/api/v1/review-wsl-memory", "/api/v1/wsl-memory-applied"}:
                token = os.environ.get("SHIPCFD_WSL_MEMORY_REVIEW", "")
                if not re.fullmatch("[a-f0-9]{32}", token):
                    raise InputError("Windows memory settings are unavailable for this session.")
                if path.endswith("/wsl-memory-applied"):
                    if (not isinstance(request, dict) or set(request) != {"token"}
                            or not isinstance(request["token"], str) or not re.fullmatch("[a-f0-9]{32}", request["token"])
                            or not hmac.compare_digest(request["token"], token)):
                        raise InputError("The Windows launcher could not confirm the change.")
                    os.environ["SHIPCFD_WSL_MEMORY_PENDING"] = "1"
                    self.server.execution.runtime.environment["SHIPCFD_WSL_MEMORY_PENDING"] = "1"
                else:
                    if request != {}:
                        raise InputError("Memory review takes no settings from the browser.")
                    print("OPENNAOE_REVIEW_MEMORY=" + token, flush=True)
                result = {"requested": True}
            elif path == "/api/v1/folder-open":
                result = self.server.storage.open(request)
            elif path == "/api/v1/folder-open-claim":
                result = self.server.storage.folders.claim(request)
            elif path == "/api/v1/folder-open-receipt":
                result = self.server.storage.folders.receipt(request)
            elif path == "/api/v1/project-save":
                result = self.server.execution.projects.save(request)
            elif path == "/api/v1/project-open":
                with self.server.execution.lock:
                    if any(
                        s["status"]
                        in {"running", "queued", "stop_requested", "recovery_required"}
                        for s in self.server.execution.queue.snapshot()
                    ):
                        raise Conflict(
                            "Stop or recover active jobs before opening a project document"
                        )
                    result = self.server.execution.projects.open(request)
            elif path == "/api/v1/solver-settings":
                result = self.server.execution.solver_settings(request)
                self.server.storage.sync(result["runs"])
            elif path == "/api/v1/continuation-preview":
                result = self.server.execution.continuation_preview(request)
            elif path == "/api/v1/stop-advice":
                result = self.server.execution.results.stop_advice(request)
            elif path == "/api/v1/continue-solve":
                result = self.server.execution.continue_saved(request)
                self.server.storage.sync(result["runs"])
            elif path == "/api/v1/geometry-preview":
                if not isinstance(request, dict) or set(request) != {"input"}:
                    raise InputError("Geometry preview expects the current input")
                if not self.server.geometry_lock.acquire(blocking=False):
                    raise Conflict("A geometry check is already running. Wait for it to finish, then check the updated condition.")
                try:
                    result = condition_geometry(request["input"], self.server.workspace.path)
                finally:
                    self.server.geometry_lock.release()
            elif path == "/api/v1/mesh-estimate":
                result = mesh_yplus_estimates(request)
            elif path == "/api/v1/bow-direction":
                if not isinstance(request, dict) or set(request) != {"input"}:
                    raise InputError("Bow detection expects the current input")
                if not self.server.bow_lock.acquire(blocking=False):
                    raise Conflict("A bow check is already running. Wait for it to finish.")
                try:
                    result = bow_direction(request["input"], self.server.workspace.path)
                finally:
                    self.server.bow_lock.release()
            elif path == "/api/v1/case-delete":
                result = self.server.execution.delete_case(request)
            elif path == "/api/v1/case-restore":
                result = self.server.execution.restore_case(request)
            elif path == "/api/v1/case-purge":
                with self.server.storage.lock:
                    result = self.server.execution.purge_case(request)
            elif path == "/api/v1/analysis":
                result = self.server.execution.results.analyse(request)
            elif path == "/api/v1/cluster-export":
                result = self.server.cluster.export(request)
            elif path == "/api/v1/view":
                result = self.server.execution.viewer.start(request)
            elif path == "/api/v1/view-cancel":
                result = self.server.execution.viewer.stop(request)
            else:
                result = self.server.execution.operate(request)
            self._send(200, result)
        except (Conflict, JobError) as exc:
            self._send(409, {"error": str(exc)})
        except (
            InputError,
            ConfigError,
            PostProcessingError,
            ValueError,
            UnicodeError,
        ) as exc:
            self._send(422, {"error": str(exc)})
        except OSError:
            self._send(
                500,
                {
                    "error": "Unable to read or save workspace files. Refresh before retrying."
                },
            )
        except Exception:  # noqa: BLE001 — keep unexpected backend failures out of HTTP traces
            self._send(
                500,
                {"error": "Request failed. Refresh saved job status before retrying."},
            )

    def _stream_upload(self, path):
        """Authenticated raw bodies keep hulls/return ZIPs out of JSON/base64."""
        # Refusals leave the request body unread. Never reuse this connection.
        self.close_connection = True
        if self.headers.get("Transfer-Encoding") is not None:
            self._send(400, {"error": "Transfer-Encoding is unsupported"})
            return
        if self.headers.get_content_type() != "application/octet-stream":
            self._send(415, {"error": "Expected application/octet-stream"})
            return
        maximum = MAX_HULL_UPLOAD if path.endswith("hull-upload") else MAX_ARCHIVE
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(lengths) != 1
            or len(lengths[0]) > 10
            or not lengths[0].isascii()
            or not lengths[0].isdigit()
            or not 0 < int(lengths[0]) <= maximum
        ):
            self._send(
                413,
                {
                    "error": f"Upload must contain 1 byte to {maximum // (1024 * 1024)} MiB"
                },
            )
            return
        if not self.server.receive_lock.acquire(blocking=False):
            self._send(409, {"error": "Another upload is in progress; wait and retry"})
            return
        try:
            if self.server.execution.closing.is_set():
                raise Conflict("Service is closing; saved data is retained")
            require_free_space(self.server.workspace.path, int(lengths[0]))
            if path.endswith("hull-upload"):
                query = self._parameters(("filename",))
                result = save_upload(
                    self.server.workspace.path,
                    query["filename"],
                    self.rfile,
                    int(lengths[0]),
                    cancelled=self.server.execution.closing.is_set,
                )
            else:
                query = self._parameters(("run_id",), ("export_id",))
                result = self.server.cluster.import_stream(
                    query["run_id"],
                    self.rfile,
                    int(lengths[0]),
                    export_id=query.get("export_id"),
                )
        except Conflict as exc:
            self._send(409, {"error": str(exc)})
        except (ConfigError, ValueError, TypeError, KeyError) as exc:
            self._send(422, {"error": str(exc)})
        except TimeoutError:
            self._send(
                408, {"error": "Upload stopped responding; select the file and retry"}
            )
        except OSError:
            self._send(
                500,
                {
                    "error": "Unable to receive or save the file; saved cases are retained"
                },
            )
        else:
            try:
                self._send(200, result)
            except OSError:
                # A published transfer remains successful if its client leaves.
                self.close_connection = True
        finally:
            self.server.receive_lock.release()


def main(argv=None):
    parser = argparse.ArgumentParser(description=f"Open the {FULL_NAME} interface")
    parser.add_argument(
        "--workspace", type=Path, default=Path.home() / "ShipCFD-workspace"
    )
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--enable-native-execution",
        action="store_true",
        help="Run meshing and solving with OpenFOAM v2412 and Open MPI on this computer",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("port must be between 0 and 65535")
    try:
        workspace = PreparationWorkspace(args.workspace)
    except (InputError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Unable to open the workspace: {exc}", file=sys.stderr)
        return 1
    try:
        runtime = NativeRuntime(enabled=args.enable_native_execution)
        with Server(workspace, args.port, runtime=runtime) as server:
            print(f"{FULL_NAME} · Ctrl+C to close", flush=True)
            print(server.launch_url, flush=True)
            if not args.no_browser:
                webbrowser.open(server.launch_url)
            try:
                server.serve_forever(poll_interval=0.2)
            except KeyboardInterrupt:
                print(
                    "Closing after preparations finish and active workers stop.",
                    flush=True,
                )
    except JobError as exc:
        print(
            f"Unable to open the saved job workspace: {exc}. "
            "Saved cases and results are retained. If another Hull Resistance CFD window is open, "
            "close it normally and retry. Otherwise use Show the log in setup; "
            "do not uninstall the saved engine to resolve a workspace error.",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(
                f"Port {args.port} is already in use. Choose another --port or omit --port.",
                file=sys.stderr,
            )
            return 1
        print(f"Unable to start the local application: {exc}", file=sys.stderr)
        return 1
    finally:
        workspace.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
