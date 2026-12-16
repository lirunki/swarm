"""Loopback-by-default HTTP/WebSocket application. One controller per SWARM_HOME."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit
from uuid import UUID

from anyio import CancelScope
from fastapi import (
    BackgroundTasks,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .agent_archives import AgentArchives, ArchiveRequest, ResurrectRequest
from .agent_limits import (
    AgentLimitsConflict,
    AgentLimitsCorrupt,
    AgentLimitsError,
)
from .auth import MAX_LOGIN_BODY, AuthFailure, BrowserAccess, BrowserAuthMiddleware, loopback
from .browser_registry import BrowserRegistry, BrowserRegistryConflict, BrowserRegistryUncertain
from .browser_settings import (
    BrowserSettings,
    BrowserSettingsConflict,
    BrowserSettingsCorrupt,
    BrowserSettingsError,
)
from .controller import Controller
from .discovery import browse_folders, discover_models
from .edgemcp_browser import ScreenshotUnavailable
from .family_migration import (
    FamilyMigrationRequest,
    FamilyMigrations,
    MigrationBegin,
    MigrationChunk,
)
from .federation import MAX_RPC_REQUEST, FederationConfig
from .files import FileRequest, FileUnavailable
from .grouping import GroupingConflict, GroupingCorrupt, GroupingError
from .history_archive import (
    MAX_PAGE_BYTES,
    ArchiveConflictError,
    HistoryArchiver,
    HistoryArchiveRequest,
    retrieve_history,
)
from .importers.grok import GrokImportRequest, GrokSessions
from .messaging import MessageRequest
from .meta_compact import MetaCompactor, MetaCompactRequest, require_not_busy
from .model_config_sharing import (
    MAX_PACKAGE_BYTES,
    ModelConfigConflict,
    ModelConfigError,
    ModelConfigSharing,
    ModelConfigUnavailable,
)
from .models import AgentPatch, CreateAgent, Status, TmuxActionRequest, WakeRequest
from .orchestration import ChildMessage, ChildStop, Orchestrator, OwnershipError, SpawnRequest
from .processes import Processes
from .products import ProductRequest, Products
from .relay_settings import RelayConnectRequest, RelaySettings, RemoteProcedureServingRequest
from .remote_browser import BrowserError, RemoteBrowser
from .restarts import RestartAction, RestartRequest, require_not_restarting
from .session_edit import SessionDeleteRequest, SessionEditor
from .sessions import AdoptRequest, Sessions
from .starred_tabs import StarredTabsConflict, StarredTabsCorrupt, StarredTabsError
from .store import Store
from .stored_procedures import ProcedureConflict, ProcedureError, StoredProcedures
from .tasks import MAX_TASK_BODY, TaskNotFound, Tasks
from .terminal import bridge
from .tool_inputs import RevertToolInputsRequest, ToolInputCompactor
from .tool_outputs import ToolOutputRepair
from .uploads import MAX_CHUNK_BODY, UploadChunk, UploadRequest, Uploads

log = logging.getLogger(__name__)
client_log = logging.getLogger("uvicorn.error")
STATIC = Path(__file__).parent / "static"


class ClientIPAllowlistMiddleware:
    """Filter by direct peer IP and log newly observed peer endpoints."""

    def __init__(self, app, allowed_ips: list[str]):
        self.app = app
        self.allowed_ips = {ipaddress.ip_address(value) for value in allowed_ips}
        self._logged_peers: set[tuple[str, int | None]] = set()
        self._peer_order: deque[tuple[str, int | None]] = deque()

    async def __call__(self, scope, receive, send):
        if scope["type"] in {"http", "websocket"}:
            client = scope.get("client")
            try:
                address = ipaddress.ip_address(client[0]) if client else None
            except ValueError:
                address = None
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            raw_port = (
                client[1] if client and len(client) > 1 and isinstance(client[1], int) else None
            )
            peer = (str(address) if address else "unknown", raw_port)
            peer_label = f"[{peer[0]}]:{peer[1]}" if ":" in peer[0] else f"{peer[0]}:{peer[1]}"
            if peer not in self._logged_peers:
                if len(self._peer_order) >= 1024:
                    self._logged_peers.discard(self._peer_order.popleft())
                self._peer_order.append(peer)
                self._logged_peers.add(peer)
                if address in self.allowed_ips:
                    client_log.info("Accepted new IP-allowlisted client %s", peer_label)
                else:
                    client_log.warning("Rejected new client %s: IP is not allowlisted", peer_label)
            if address not in self.allowed_ips:
                if scope["type"] == "websocket":
                    await send(
                        {
                            "type": "websocket.close",
                            "code": 1008,
                            "reason": "client IP is not allowed",
                        }
                    )
                else:
                    body = b"client IP is not allowed"
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 403,
                            "headers": [
                                (b"content-type", b"text/plain; charset=utf-8"),
                                (b"content-length", str(len(body)).encode()),
                            ],
                        }
                    )
                    await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def same_origin(headers) -> bool:
    origin = headers.get("origin")
    if not origin:
        return True  # local CLI clients do not set Origin
    parsed = urlsplit(origin)
    return parsed.scheme in {"http", "https"} and parsed.netloc == headers.get("host")


def update_checkout() -> dict[str, str]:
    """Fast-forward the checkout that supplies the running Swarm package."""
    root = Path(__file__).resolve().parents[2]
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=root, text=True, capture_output=True, timeout=30
    )
    if status.returncode != 0:
        raise RuntimeError(status.stderr.strip() or "Could not inspect the Swarm checkout")
    if status.stdout.strip():
        raise RuntimeError("Swarm checkout has uncommitted changes; update refused")
    pull = subprocess.run(
        ["git", "pull", "--ff-only"], cwd=root, text=True, capture_output=True, timeout=120
    )
    if pull.returncode != 0:
        raise RuntimeError(pull.stderr.strip() or pull.stdout.strip() or "git pull --ff-only failed")
    return {"updated": True, "output": (pull.stdout.strip() or "Already up to date.")[-4000:]}


def restart_process() -> None:
    """Replace this controller process after its HTTP response has been sent."""
    time.sleep(0.35)
    argv = list(sys.argv)
    script = Path(argv[0])
    if script.name == "__main__.py" and script.parent.name == "swarm":
        command = [sys.executable, "-m", "swarm", *argv[1:]]
    else:
        command = [sys.executable, *argv]
    os.execv(sys.executable, command)


def create_app(
    home: Path,
    pi: str = "pi",
    recover: bool = True,
    session_roots: list[Path] | None = None,
    allowed_hosts: list[str] | None = None,
    grok_session_roots: list[Path] | None = None,
    api_url: str = "http://127.0.0.1:8787",
    restart_action: Callable[[], None] = restart_process,
    federation_config: FederationConfig | None = None,
    password_file: Path | None = None,
    allowed_client_ips: list[str] | None = None,
) -> FastAPI:
    store = Store(home)
    tasks = Tasks(store.home)
    procedures = StoredProcedures(store.home)
    model_configs = ModelConfigSharing(store.home)
    access = BrowserAccess(store.home, password_file)
    processes = Processes(store, pi, api_url)
    processes.api_token_file = access.service_file if access.required else None
    controller = Controller(store, processes)
    orchestration = Orchestrator(controller)
    products = Products(controller)
    uploads = Uploads(controller)
    meta_compactor = MetaCompactor(controller, pi)
    tool_input_compactor = ToolInputCompactor(meta_compactor)
    output_repair = ToolOutputRepair(meta_compactor)
    history_archiver = HistoryArchiver(meta_compactor)
    session_editor = SessionEditor(meta_compactor)
    agent_archives = AgentArchives(meta_compactor)
    family_migrations = FamilyMigrations(controller)
    migration_tasks: dict[str, asyncio.Task] = {}

    def cleanup_archived_agent(agent_id: str) -> None:
        # The verified ZIP owns any selected bytes before this callback runs. Cleanup is
        # deliberately outside archive/controller locks and never changes job success.
        products.collect()
        uploads.forget(agent_id)
        controller.files.forget(agent_id)

    agent_archives.set_cleanup(cleanup_archived_agent)
    agent_archives.set_pending_upload(uploads.pending)
    browser_settings = BrowserSettings(store.home)
    remote_browser = RemoteBrowser(store.home, browser_settings)
    browser_registry = BrowserRegistry(store.home, browser_settings, legacy_manager=remote_browser)
    browser_settings_lock = asyncio.Lock()
    sessions = Sessions(store, session_roots)
    grok = GrokSessions(store, grok_session_roots)
    listeners: set[asyncio.Queue] = set()
    relay_settings = RelaySettings(
        store, api_url, lambda: controller.state, federation_config, access=access
    )
    federation = relay_settings.client

    async def broadcast() -> None:
        for queue in list(listeners):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(controller.state)
        if federation and relay_settings.enabled:
            federation.queue_state()

    async def monitor() -> None:
        while True:
            try:
                changed = await asyncio.to_thread(controller.tick)
                coordinated = await asyncio.to_thread(orchestration.tick)
                if changed or coordinated:
                    await broadcast()
            except Exception:
                log.exception("Registry monitor failed; retrying on next tick")
            await asyncio.sleep(0.75)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with store.controller_lock():
            await asyncio.to_thread(access.start)
            repaired_parents = await asyncio.to_thread(controller.repair_missing_parents)
            if repaired_parents:
                log.info("Removed %d missing agent parent link(s) at startup", repaired_parents)
            await asyncio.to_thread(products.collect)
            try:
                await asyncio.to_thread(uploads.cleanup, True)
            except (OSError, ValueError, RuntimeError):
                log.exception("Could not clean expired upload sessions")
            await asyncio.to_thread(controller.restarts.recover)
            await asyncio.to_thread(orchestration.recover)
            await asyncio.to_thread(tool_input_compactor.recover)
            await asyncio.to_thread(output_repair.recover)
            await asyncio.to_thread(meta_compactor.recover)
            await asyncio.to_thread(history_archiver.recover)
            await asyncio.to_thread(agent_archives.recover)
            if recover:
                await asyncio.to_thread(controller.recover)
            else:
                await asyncio.to_thread(controller.refresh)
            await asyncio.to_thread(family_migrations.recover)
            task = asyncio.create_task(monitor())
            relay_settings.start()
            try:
                yield
            finally:
                await relay_settings.close()
                task.cancel()
                for migration_task in migration_tasks.values():
                    migration_task.cancel()
                await asyncio.gather(task, *migration_tasks.values(), return_exceptions=True)
                await asyncio.to_thread(app.state.browser_registry.close)
                await asyncio.to_thread(app.state.remote_browser.close)
                await asyncio.to_thread(meta_compactor.close)
                agent_archives.close()
                # Stopping the web application deliberately does NOT stop any agent.

    app = FastAPI(title="Swarm", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.controller = controller
    app.state.access = access
    app.state.orchestration = orchestration
    app.state.products = products
    app.state.uploads = uploads
    app.state.family_migrations = family_migrations
    app.state.migration_tasks = migration_tasks
    app.state.meta_compactor = meta_compactor
    app.state.tool_input_compactor = tool_input_compactor
    app.state.output_repair = output_repair
    app.state.agent_archives = agent_archives
    app.state.history_archiver = history_archiver
    app.state.session_editor = session_editor
    app.state.remote_browser = remote_browser
    app.state.browser_registry = browser_registry
    app.state.browser_settings = browser_settings
    app.state.model_configs = model_configs
    app.state.sessions = sessions
    app.state.grok_sessions = grok
    app.state.federation = federation
    app.state.relay_settings = relay_settings
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=allowed_hosts or ["127.0.0.1", "localhost", "[::1]"]
    )

    app.add_middleware(BrowserAuthMiddleware, access=access)
    if allowed_client_ips:
        app.add_middleware(ClientIPAllowlistMiddleware, allowed_ips=allowed_client_ips)

    @app.middleware("http")
    async def secure_local_access(request: Request, call_next):
        if not same_origin(request.headers):
            return JSONResponse({"detail": "cross-origin access is forbidden"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(AuthFailure)
    async def authentication_failure(request, exc):
        return JSONResponse(
            {"detail": str(exc)}, status_code=exc.status, headers={"Cache-Control": "no-store"}
        )

    async def auth_body(request: Request):
        value = bytearray()
        async for block in request.stream():
            if len(value) + len(block) > MAX_LOGIN_BODY:
                raise AuthFailure("Authentication request is too large", 413)
            value.extend(block)
        try:
            body = json.loads(value)
            if not isinstance(body, dict):
                raise ValueError()
            return body
        except (ValueError, TypeError):
            raise AuthFailure("Invalid authentication request", 400) from None

    @app.get("/api/auth/status")
    def auth_status():
        return {"required": access.required}

    @app.post("/api/auth/login")
    async def auth_login(request: Request):
        body = await auth_body(request)
        if set(body) != {"password"} or not isinstance(body["password"], str):
            raise AuthFailure("Invalid authentication request", 400)
        return await asyncio.to_thread(access.login, body["password"])

    @app.get("/api/auth/check")
    def auth_check():
        return {"authenticated": True}

    @app.delete("/api/auth/session")
    def auth_logout(request: Request):
        access.logout(request.headers.get("authorization", ""))
        return {"signed_out": True}

    @app.post("/api/auth/ticket")
    async def auth_ticket(request: Request):
        body = await auth_body(request)
        if set(body) != {"path"} or not isinstance(body["path"], str):
            raise AuthFailure("Invalid access ticket request", 400)
        ticket = access.ticket(
            body["path"],
            request.headers.get("authorization", ""),
            request.headers.get("x-swarm-authorization", ""),
            loopback(request.scope) and "origin" not in request.headers,
        )
        return {"ticket": ticket}

    @app.exception_handler(FileNotFoundError)
    async def not_found(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(OwnershipError)
    async def ownership_error(request: Request, exc: OwnershipError):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(AgentLimitsError)
    async def agent_limits_bad_request(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(AgentLimitsConflict)
    async def agent_limits_conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(AgentLimitsCorrupt)
    async def agent_limits_corrupt(request, exc):
        return JSONResponse(
            {"detail": "Saved agent limits could not be read safely"}, status_code=409
        )

    @app.exception_handler(StarredTabsError)
    async def starred_tabs_bad_request(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(StarredTabsConflict)
    async def starred_tabs_conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(StarredTabsCorrupt)
    async def starred_tabs_corrupt(request, exc):
        return JSONResponse(
            {"detail": "Saved starred tabs could not be read safely"}, status_code=409
        )

    @app.exception_handler(GroupingError)
    async def grouping_bad_request(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(GroupingConflict)
    async def grouping_conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ArchiveConflictError)
    async def archive_conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(GroupingCorrupt)
    async def grouping_corrupt(request, exc):
        return JSONResponse({"detail": "Saved groups could not be read"}, status_code=409)

    @app.exception_handler(BrowserSettingsConflict)
    async def browser_settings_conflict(_request: Request, exc: BrowserSettingsConflict):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(BrowserSettingsCorrupt)
    async def browser_settings_corrupt(_request: Request, exc: BrowserSettingsCorrupt):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(BrowserSettingsError)
    async def browser_settings_error(_request: Request, exc: BrowserSettingsError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(ModelConfigError)
    async def model_config_error(_request: Request, exc: ModelConfigError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(ModelConfigConflict)
    async def model_config_conflict(_request: Request, exc: ModelConfigConflict):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ModelConfigUnavailable)
    async def model_config_unavailable(_request: Request, exc: ModelConfigUnavailable):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ScreenshotUnavailable)
    async def screenshot_unavailable(_request: Request, exc: ScreenshotUnavailable):
        return JSONResponse(
            {"detail": str(exc)}, status_code=504, headers={"Cache-Control": "no-store"}
        )

    @app.exception_handler(BrowserError)
    async def remote_browser_error(_request: Request, exc: BrowserError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(BrowserRegistryConflict)
    async def browser_registry_conflict(_request: Request, exc: BrowserRegistryConflict):
        payload = {"detail": str(exc)}
        if getattr(exc, "definite", False):
            payload.update(definite=True, uncertain=False, request_id=exc.request_id)
        return JSONResponse(payload, status_code=409)

    @app.exception_handler(BrowserRegistryUncertain)
    async def browser_registry_uncertain(_request: Request, exc: BrowserRegistryUncertain):
        return JSONResponse(
            {
                "detail": str(exc),
                "uncertain": True,
                "request_id": exc.request_id,
            },
            status_code=409,
        )

    @app.exception_handler(ValueError)
    async def bad_request(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(OSError)
    async def filesystem_error(request, exc):
        log.exception("Filesystem failure handling %s", request.url.path)
        return JSONResponse(
            {
                "detail": f"Server filesystem operation failed: {exc}. "
                "Check the agent card and backend log before retrying."
            },
            status_code=500,
        )

    @app.exception_handler(subprocess.SubprocessError)
    async def subprocess_error(request, exc):
        log.exception("Subprocess failure handling %s", request.url.path)
        return JSONResponse(
            {
                "detail": f"Server process operation failed: {exc}. "
                "Check the agent card and setup log before retrying."
            },
            status_code=500,
        )

    @app.exception_handler(RuntimeError)
    async def runtime_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(request: Request, exc: RequestValidationError):
        if request.url.path == "/api/federation/connect":
            # FastAPI normally echoes invalid input; relay credentials must never return.
            errors = [{key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()]
            return JSONResponse(
                {"detail": errors}, status_code=422, headers={"Cache-Control": "no-store"}
            )
        return await request_validation_exception_handler(request, exc)

    @app.get("/")
    def index():
        # Revalidate the shell on every visit so new actions/module versions cannot
        # disappear behind a cached older Edit dialog. Versioned assets stay cacheable.
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/state")
    def state():
        controller.refresh()
        return controller.state

    @app.get("/api/agent-limits")
    async def agent_limits():
        return await asyncio.to_thread(controller.agent_limits_state)

    @app.post("/api/agent-limits")
    async def update_agent_limits(request: Request):
        # Agent service credentials can orchestrate their own children but cannot
        # raise controller-wide owner policy. Password-disabled local mode has no
        # separate owner identity and remains backward compatible.
        if access.required and not access.authorize(
            request.headers.get("authorization", ""), service_allowed=False
        ):
            raise AuthFailure("Owner browser authentication required", 403)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 8192:
                raise AgentLimitsError("Agent limits request is too large")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError):
            raise AgentLimitsError("Request body must be valid JSON") from None
        result = await asyncio.to_thread(controller.apply_agent_limits, body)
        await broadcast()
        return result

    @app.get("/api/starred-tabs")
    async def starred_tabs():
        return await asyncio.to_thread(controller.starred_tabs_state)

    @app.post("/api/starred-tabs")
    async def update_starred_tabs(request: Request):
        if access.required and not access.authorize(
            request.headers.get("authorization", ""), service_allowed=False
        ):
            raise AuthFailure("Operator browser authentication required", 403)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 256 * 1024:
                raise StarredTabsError("Starred tabs request is too large")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError):
            raise StarredTabsError("Request body must be valid JSON") from None
        result = await asyncio.to_thread(controller.apply_starred_tabs, body)
        await broadcast()
        return result

    @app.get("/api/groups")
    async def list_groups():
        return await asyncio.to_thread(controller.groups.get)

    @app.post("/api/groups")
    async def update_groups(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 128 * 1024:
                raise GroupingError("Grouping request is too large")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError):
            raise GroupingError("Request body must be valid JSON") from None
        result = await asyncio.to_thread(controller.apply_groups, body)
        await broadcast()
        return result

    async def bounded_json(request: Request, limit: int):
        data = bytearray()
        async for part in request.stream():
            data.extend(part)
            if len(data) > limit:
                raise ValueError("Browser request is too large")
        try:
            body = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            raise ValueError("Invalid browser JSON") from None
        if not isinstance(body, dict):
            raise ValueError("Browser request must be an object")
        return body

    def require_browser_operator(request: Request):
        if access.required and not access.authorize(
            request.headers.get("authorization", ""), service_allowed=False
        ):
            raise AuthFailure("Operator browser authentication required", 403)

    @app.exception_handler(TaskNotFound)
    async def task_not_found(_request: Request, exc: TaskNotFound):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    async def task_body(request: Request) -> dict:
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > MAX_TASK_BODY:
                raise ValueError("Task request is too large")
            raw.extend(part)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise ValueError("Task request must be valid JSON") from None
        if not isinstance(body, dict):
            raise ValueError("Task request must be an object")
        return body

    @app.get("/api/tasks")
    def list_tasks(request: Request, q: str = ""):
        require_browser_operator(request)
        return {"tasks": tasks.list(q)}

    @app.post("/api/tasks", status_code=201)
    async def create_task(request: Request):
        require_browser_operator(request)
        body = await task_body(request)
        return await asyncio.to_thread(tasks.create, body)

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: str, request: Request):
        require_browser_operator(request)
        return tasks.get(task_id)

    @app.patch("/api/tasks/{task_id}")
    async def update_task(task_id: str, request: Request):
        require_browser_operator(request)
        body = await task_body(request)
        return await asyncio.to_thread(tasks.update, task_id, body)

    @app.delete("/api/tasks/{task_id}", status_code=204)
    def delete_task(task_id: str, request: Request):
        require_browser_operator(request)
        tasks.delete(task_id)
        return Response(status_code=204)

    @app.post("/api/tasks/{task_id}/render")
    async def render_task(task_id: str, request: Request):
        require_browser_operator(request)
        body = await task_body(request)
        return await asyncio.to_thread(tasks.render, task_id, body)

    @app.get("/api/stored-procedures")
    def list_stored_procedures(request: Request, q: str = ""):
        require_browser_operator(request)
        return {"procedures": procedures.list(q)}

    @app.get("/api/stored-procedures/remote-serving")
    def remote_procedure_serving(request: Request):
        require_browser_operator(request)
        return JSONResponse(
            relay_settings.remote_procedure_status(), headers={"Cache-Control": "no-store"}
        )

    @app.post("/api/stored-procedures/remote-serving")
    async def set_remote_procedure_serving(
        request: Request, setting: RemoteProcedureServingRequest
    ):
        require_browser_operator(request)
        return JSONResponse(
            await relay_settings.set_remote_procedures(setting.enabled),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/stored-procedures/{script}")
    def read_stored_procedure(script: str, request: Request):
        require_browser_operator(request)
        procedure = procedures.get(script)
        if procedure is None:
            raise HTTPException(status_code=404, detail="Stored procedure not found")
        return procedure

    @app.post("/api/stored-procedures/{script}/execute")
    async def execute_stored_procedure(script: str, request: Request):
        body = await bounded_json(request, MAX_RPC_REQUEST)
        try:
            return await asyncio.to_thread(procedures.execute, script, body)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Stored procedure not found") from None
        except ProcedureConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except ProcedureError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    async def model_config_body(request: Request) -> dict:
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > MAX_PACKAGE_BYTES:
                raise ModelConfigError("Model configuration request exceeds 512 KiB")
            raw.extend(part)
        try:
            body = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError):
            raise ModelConfigError("Model configuration request must be valid JSON") from None
        if not isinstance(body, dict):
            raise ModelConfigError("Model configuration request must be an object")
        return body

    @app.get("/api/model-config-sharing")
    def model_config_status(request: Request):
        require_browser_operator(request)
        return model_configs.status()

    @app.post("/api/model-config-sharing/publish")
    async def model_config_publish(request: Request):
        require_browser_operator(request)
        body = await model_config_body(request)
        if set(body) != {"enabled"}:
            raise ModelConfigError("Publication request requires only enabled")
        return await asyncio.to_thread(model_configs.set_publication, body["enabled"])

    @app.post("/api/model-config-sharing/export")
    async def model_config_export(request: Request):
        require_browser_operator(request)
        body = await model_config_body(request)
        return await asyncio.to_thread(model_configs.export, body)

    @app.post("/api/model-config-sharing/import")
    async def model_config_import(request: Request):
        require_browser_operator(request)
        body = await model_config_body(request)
        return await asyncio.to_thread(model_configs.import_package, body)

    async def guard_legacy_browser_mutation() -> None:
        guard = getattr(app.state.browser_registry, "legacy_mutation_guard", None)
        if guard is not None:
            await asyncio.to_thread(guard)

    @app.get("/api/browser/discovery")
    async def get_browser_discovery(request: Request):
        require_browser_operator(request)
        return await asyncio.to_thread(app.state.remote_browser.discovery)

    @app.get("/api/browser/settings")
    async def get_browser_settings(request: Request):
        require_browser_operator(request)
        return await asyncio.to_thread(browser_settings.get)

    @app.post("/api/browser/settings")
    async def set_browser_settings(request: Request):
        require_browser_operator(request)
        body = await bounded_json(request, 16 * 1024)
        await guard_legacy_browser_mutation()
        async with browser_settings_lock:
            current = await asyncio.to_thread(browser_settings.get)
            status = await asyncio.to_thread(app.state.remote_browser.status)
            if status["running"] and any(
                body.get(key) != current.get(key) for key in ("enabled", "headless", "executable")
            ):
                raise RuntimeError(
                    "Close the dedicated browser on this server before changing its settings."
                )
            value = await asyncio.to_thread(browser_settings.apply, body)
        return value

    @app.get("/api/browser/status")
    async def get_browser_status(request: Request):
        require_browser_operator(request)
        return await asyncio.to_thread(app.state.remote_browser.status)

    @app.get("/api/browser/instances")
    async def list_browser_instances(request: Request):
        require_browser_operator(request)
        return await asyncio.to_thread(app.state.browser_registry.list)

    @app.post("/api/browser/instances/{action}")
    async def browser_instance_lifecycle(action: str, request: Request):
        require_browser_operator(request)
        methods = {
            "launch": "launch",
            "add": "add_existing",
            "rename": "rename",
            "stop": "remove",  # Compatibility alias: Stop now unregisters too.
            "remove": "remove",
        }
        method = methods.get(action)
        if method is None:
            raise ValueError("Unknown browser instance lifecycle action")
        body = await bounded_json(request, 16 * 1024)
        return await asyncio.to_thread(getattr(app.state.browser_registry, method), body)

    @app.get("/api/browser/instances/{browser_id}/{action}")
    async def browser_instance_read(browser_id: UUID, action: str, request: Request):
        require_browser_operator(request)
        if action not in {"tabs", "screenshot"}:
            raise ValueError("Unknown browser action")
        query = dict(request.query_params)
        expected = set() if action == "tabs" else {"target_id"}
        if set(query) != expected:
            raise ValueError(
                "tabs accepts no query parameters"
                if action == "tabs"
                else "screenshot requires only target_id"
            )
        result = await asyncio.to_thread(
            app.state.browser_registry.request,
            str(browser_id),
            action,
            query=query,
        )
        if isinstance(result, bytes):
            if len(result) > 8 * 1024 * 1024:
                raise ValueError("Browser screenshot exceeds 8 MiB")
            return Response(
                result,
                media_type="image/png",
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/browser/instances/{browser_id}/{action}")
    async def browser_instance_action(browser_id: UUID, action: str, request: Request):
        require_browser_operator(request)
        if action not in {
            "select",
            "new",
            "close",
            "back",
            "forward",
            "reload",
            "resize",
            "click",
            "drag",
            "text",
            "key",
            "copy",
        }:
            raise ValueError("Unknown browser action")
        body = await bounded_json(request, 16 * 1024)
        result = await asyncio.to_thread(
            app.state.browser_registry.request, str(browser_id), action, body
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def browser_request_id(request: Request) -> str:
        body = await bounded_json(request, 2048)
        if set(body) != {"request_id"}:
            raise ValueError("request_id is required")
        try:
            return str(UUID(body["request_id"]))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("request_id must be a UUID") from None

    @app.post("/api/browser/launch")
    async def launch_browser(request: Request):
        require_browser_operator(request)
        request_id = await browser_request_id(request)
        await guard_legacy_browser_mutation()
        async with browser_settings_lock:
            return await asyncio.to_thread(app.state.remote_browser.launch, request_id)

    @app.post("/api/browser/stop")
    async def stop_browser(request: Request):
        require_browser_operator(request)
        request_id = await browser_request_id(request)
        await guard_legacy_browser_mutation()
        async with browser_settings_lock:
            return await asyncio.to_thread(app.state.remote_browser.stop, request_id)

    @app.get("/api/browser/{action}")
    async def browser_read(action: str, request: Request):
        require_browser_operator(request)
        if action not in {"tabs", "screenshot"}:
            raise ValueError("Unknown browser action")
        result = await asyncio.to_thread(
            app.state.remote_browser.request, action, query=dict(request.query_params)
        )
        if isinstance(result, bytes):
            if len(result) > 8 * 1024 * 1024:
                raise ValueError("Browser screenshot exceeds 8 MiB")
            return Response(
                result,
                media_type="image/png",
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/browser/{action}")
    async def browser_action(action: str, request: Request):
        require_browser_operator(request)
        if action not in {
            "select",
            "new",
            "close",
            "back",
            "forward",
            "reload",
            "resize",
            "click",
            "drag",
            "text",
            "key",
            "copy",
        }:
            raise ValueError("Unknown browser action")
        body = await bounded_json(request, 16 * 1024)
        if action == "resize":
            await guard_legacy_browser_mutation()
        result = await asyncio.to_thread(app.state.remote_browser.request, action, body)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/grouping-settings")
    async def grouping_settings():
        return await asyncio.to_thread(controller.groups.settings)

    @app.post("/api/grouping-settings")
    async def update_grouping_settings(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 128 * 1024:
                raise GroupingError("Grouping request is too large")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError):
            raise GroupingError("Request body must be valid JSON") from None
        result = await asyncio.to_thread(controller.apply_group_settings, body)
        await broadcast()
        return result

    @app.get("/api/notifications")
    async def list_notifications():
        return await asyncio.to_thread(controller.notifications.list)

    @app.delete("/api/notifications")
    async def delete_all_notifications():
        result = await asyncio.to_thread(controller.notifications.delete_all)
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        return result

    @app.delete("/api/notifications/{notification_id}")
    async def delete_notification(notification_id: UUID):
        result = await asyncio.to_thread(controller.notifications.delete, notification_id)
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        return result

    @app.get("/api/fleet/restarts/preview")
    async def fleet_restart_preview():
        return await asyncio.to_thread(controller.restarts.preview)

    @app.post("/api/fleet/restarts", status_code=202)
    async def fleet_restart_start(request: RestartRequest):
        result = await asyncio.to_thread(controller.restarts.start, request)
        try:
            await broadcast()
        except Exception:
            log.exception("Restart job persisted; deferred broadcast")
        return result

    @app.get("/api/fleet/restarts")
    async def fleet_restart_jobs():
        return await asyncio.to_thread(controller.restarts.list)

    @app.get("/api/fleet/restarts/{job_id}")
    async def fleet_restart_job(job_id: UUID):
        return await asyncio.to_thread(controller.restarts.get, job_id)

    @app.post("/api/fleet/restarts/{job_id}/{action}")
    async def fleet_restart_action(job_id: UUID, action: str, request: RestartAction):
        if action not in {"force", "legacy", "cancel"}:
            raise ValueError("Unknown restart action")
        result = await asyncio.to_thread(controller.restarts.action, job_id, request, action)
        await broadcast()
        return result

    @app.post("/api/controller/update", status_code=202)
    async def update_controller(background_tasks: BackgroundTasks):
        result = await asyncio.to_thread(update_checkout)
        background_tasks.add_task(restart_action)
        return {**result, "restarting": True}

    @app.post("/api/controller/restart", status_code=202)
    async def restart_controller(background_tasks: BackgroundTasks):
        # Starlette starts background tasks only after sending the response. The
        # in-place exec keeps the controller PID while tmux-owned agents continue.
        background_tasks.add_task(restart_action)
        return {"restarting": True}

    @app.get("/api/federation/settings")
    async def relay_configuration():
        return JSONResponse(relay_settings.status(), headers={"Cache-Control": "no-store"})

    @app.post("/api/federation/connect", status_code=202)
    async def relay_connect(request: RelayConnectRequest):
        nonlocal federation
        status = await relay_settings.connect(request)
        federation = relay_settings.client
        app.state.federation = federation
        return JSONResponse(status, status_code=202, headers={"Cache-Control": "no-store"})

    @app.post("/api/federation/disconnect")
    async def relay_disconnect():
        return JSONResponse(
            await relay_settings.disconnect(), headers={"Cache-Control": "no-store"}
        )

    @app.get("/api/federation/nodes")
    async def federation_nodes():
        if not federation or not relay_settings.enabled:
            return {"enabled": False, "relay_online": False, "nodes": []}
        return {
            "enabled": True,
            "relay_online": federation.websocket is not None,
            "nodes": federation.summaries(),
        }

    @app.api_route(
        "/api/federation/{node_id}/proxy/{remote_path:path}",
        methods=["GET", "POST", "PATCH", "DELETE"],
    )
    async def federation_proxy(node_id: str, remote_path: str, request: Request):
        api_path = remote_path.lstrip("/")
        if api_path in {
            "api/tasks",
            "api/stored-procedures",
            "api/model-config-sharing",
        } or api_path.startswith(
            ("api/browser/", "api/tasks/", "api/stored-procedures/", "api/model-config-sharing/")
        ):
            require_browser_operator(request)
        if not federation:
            return JSONResponse({"detail": "federation is not configured"}, status_code=404)
        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            return JSONResponse({"detail": "invalid Content-Length"}, status_code=400)
        if declared > MAX_RPC_REQUEST:
            return JSONResponse({"detail": "federated request exceeds 512 KiB"}, status_code=413)
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_RPC_REQUEST:
                return JSONResponse(
                    {"detail": "federated request exceeds 512 KiB"}, status_code=413
                )
            chunks.append(chunk)
        try:
            result = await federation.request(
                node_id,
                request.method,
                "/" + api_path,
                request.url.query,
                b"".join(chunks),
                authorization=request.headers.get("x-swarm-authorization", ""),
            )
        except TimeoutError:
            return JSONResponse(
                {"detail": "remote Swarm timed out; mutation outcome may be unknown"},
                status_code=504,
            )
        except RuntimeError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=503)
        content = result.get("_body", b"")
        headers = {
            "Content-Type": result.get("content_type", "application/octet-stream"),
            "Cache-Control": "no-store",
        }
        if int(result.get("status", 502)) == 401:
            headers["X-Swarm-Auth-Node"] = "remote"
        if result.get("content_disposition"):
            headers["Content-Disposition"] = result["content_disposition"]
        return Response(content, status_code=int(result.get("status", 502)), headers=headers)

    @app.post("/api/agents/{agent_id}/migrate-family", status_code=202)
    async def migrate_family(agent_id: UUID, options: FamilyMigrationRequest, request: Request):
        require_browser_operator(request)
        if not federation:
            raise HTTPException(status_code=409, detail="federation is not configured")
        record, created = await asyncio.to_thread(family_migrations.reserve, str(agent_id), options)
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        request_id = str(options.request_id)
        if created:
            async def notify_migration() -> None:
                await asyncio.to_thread(controller.refresh)
                try:
                    await broadcast()
                except Exception:
                    log.exception("Migration %s persisted progress; deferred broadcast", request_id)

            async def run_migration() -> None:
                try:
                    await family_migrations.run(options, federation, notify=notify_migration)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Family migration %s failed", request_id)
                finally:
                    migration_tasks.pop(request_id, None)

            migration_tasks[request_id] = asyncio.create_task(run_migration())
        return {
            "request_id": request_id,
            "status": record["status"],
            "stage": record.get("stage", record["status"]),
            "created": created,
        }

    @app.post("/api/family-migrations/incoming", status_code=201)
    async def begin_family_migration(options: MigrationBegin, request: Request):
        require_browser_operator(request)
        return await asyncio.to_thread(family_migrations.begin, options)

    @app.post("/api/family-migrations/incoming/{request_id}/chunks")
    async def append_family_migration_chunk(
        request_id: UUID, chunk: MigrationChunk, request: Request
    ):
        require_browser_operator(request)
        return await asyncio.to_thread(family_migrations.chunk, request_id, chunk)

    @app.post("/api/family-migrations/incoming/{request_id}/commit")
    async def commit_family_migration(request_id: UUID, request: Request):
        require_browser_operator(request)
        result = await asyncio.to_thread(family_migrations.commit, request_id)
        await broadcast()
        return result

    @app.get("/api/family-migrations/{request_id}")
    async def family_migration_status(request_id: UUID, request: Request):
        require_browser_operator(request)
        return await asyncio.to_thread(family_migrations.get, request_id)

    @app.get("/api/config/models")
    async def models():
        return await asyncio.to_thread(discover_models, pi)

    @app.get("/api/folders")
    async def folders(path: str | None = None):
        return await asyncio.to_thread(browse_folders, path)

    @app.post("/api/agents", status_code=201)
    async def create(request: CreateAgent):
        agent = await asyncio.to_thread(controller.create, request)
        try:
            await broadcast()
        except Exception:
            log.exception("Agent %s is queued; deferred creation broadcast", agent.id)
        return agent.model_dump(mode="json") | {"alive": False}

    @app.patch("/api/agents/{agent_id}")
    async def patch(agent_id: UUID, patch: AgentPatch, request: Request):
        changes = patch.model_dump(exclude_unset=True)
        clearing_cleanup = "cleanup_prompt" in changes
        if clearing_cleanup:
            require_browser_operator(request)

        def update():
            with controller.lock:
                current = store.get(agent_id)
                require_not_busy(current)
                require_not_restarting(current)
                if clearing_cleanup and (
                    current.status == Status.running
                    or current.spawn_state == "provisioning"
                    or getattr(current, "stop_pending", False)
                    or getattr(current, "orchestration_stop", None)
                    or processes.alive(current)
                ):
                    raise RuntimeError("Stop the agent before clearing its cleanup prompt")
                agent = store.update(agent_id, changes)
                controller.refresh()
                return agent.model_dump(mode="json") | {"alive": processes.alive(agent)}

        result = await asyncio.to_thread(update)
        await broadcast()
        return result

    @app.exception_handler(FileUnavailable)
    async def file_unavailable(request: Request, exc: FileUnavailable):
        return JSONResponse(
            {"detail": str(exc)}, status_code=exc.status, headers={"Cache-Control": "no-store"}
        )

    @app.post("/api/agents/{agent_id}/tmux")
    async def tmux_action(agent_id: UUID, request: TmuxActionRequest):
        def run_action():
            with controller.lock:
                agent = store.get(agent_id)
                require_not_busy(agent)
                require_not_restarting(agent)
                if getattr(agent, "stop_pending", False) or getattr(
                    agent, "orchestration_stop", None
                ):
                    raise RuntimeError("Agent is stopping; tmux controls are unavailable")
                processes.tmux_action(agent, request.action)

        try:
            await asyncio.to_thread(run_action)
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"action": request.action, "sent": True}

    @app.get("/api/agents/{agent_id}/files")
    def list_agent_files(agent_id: UUID):
        # Original-file stats must not hold the global controller lock.
        return JSONResponse(controller.files.list(agent_id), headers={"Cache-Control": "no-store"})

    @app.post("/api/agents/{agent_id}/files", status_code=201)
    async def register_agent_file(agent_id: UUID, request: FileRequest):
        def register():
            with controller.lock:
                result = controller.files.add(agent_id, request)
                controller.refresh()
                return result

        result = await asyncio.to_thread(register)
        await broadcast()
        return result

    async def bounded_upload_json(request: Request, model, limit: int):
        body = bytearray()
        async for block in request.stream():
            if len(body) + len(block) > limit:
                raise FileUnavailable("Upload request exceeds the chunk size limit", 413)
            body.extend(block)
        try:
            return model.model_validate(json.loads(body))
        except (ValueError, TypeError) as exc:
            raise ValueError("Invalid upload request metadata or chunk encoding") from exc

    @app.post("/api/agents/{agent_id}/files/uploads", status_code=201)
    async def begin_file_upload(agent_id: UUID, request: Request):
        options = await bounded_upload_json(request, UploadRequest, 4096)
        return await asyncio.to_thread(uploads.begin, str(agent_id), options)

    @app.post("/api/agents/{agent_id}/files/uploads/{upload_id}/chunks")
    async def append_file_upload(agent_id: UUID, upload_id: UUID, request: Request):
        chunk = await bounded_upload_json(request, UploadChunk, MAX_CHUNK_BODY)
        return await asyncio.to_thread(uploads.chunk, str(agent_id), str(upload_id), chunk)

    @app.post("/api/agents/{agent_id}/files/uploads/{upload_id}/finish")
    async def finish_file_upload(agent_id: UUID, upload_id: UUID):
        result = await asyncio.to_thread(uploads.finish, str(agent_id), str(upload_id))
        await broadcast()
        return result

    @app.delete("/api/agents/{agent_id}/files/uploads/{upload_id}")
    async def cancel_file_upload(agent_id: UUID, upload_id: UUID):
        return await asyncio.to_thread(uploads.cancel, str(agent_id), str(upload_id))

    @app.post("/api/agents/{agent_id}/files/{file_id}/insert")
    async def insert_agent_file(agent_id: UUID, file_id: UUID):
        return await asyncio.to_thread(
            controller.insert_file_reference, str(agent_id), str(file_id)
        )

    @app.delete("/api/agents/{agent_id}/files/{file_id}")
    async def unregister_agent_file(agent_id: UUID, file_id: UUID):
        def unregister():
            with controller.lock:
                ref = next(
                    (r for r in controller.files.read(agent_id).files if r.id == file_id), None
                )
                result = (
                    uploads.remove_upload(str(agent_id), str(file_id))
                    if ref and ref.uploaded
                    else controller.files.remove(agent_id, file_id)
                )
                controller.refresh()
                return result

        result = await asyncio.to_thread(unregister)
        await broadcast()
        return result

    @app.get("/api/agents/{agent_id}/files/{file_id}/content")
    async def agent_file_content(agent_id: UUID, file_id: UUID, download: bool = False):
        ref, stream, size, kind = await asyncio.to_thread(controller.files.open, agent_id, file_id)

        def content():
            remaining = size
            try:
                while remaining:
                    block = stream.read(min(65536, remaining))
                    if not block:
                        raise RuntimeError(
                            "Original file changed during download; retry when writing is finished"
                        )
                    remaining -= len(block)
                    yield block
            finally:
                stream.close()

        inline = kind != "application/octet-stream" and not download
        return StreamingResponse(
            content(),
            media_type=kind if inline else "application/octet-stream",
            headers={
                "Content-Disposition": ("inline" if inline else "attachment")
                + "; filename*=UTF-8''"
                + quote(ref.filename, safe=""),
                "Content-Length": str(size),
                "Cache-Control": "no-store",
            },
            background=BackgroundTask(stream.close),
        )

    @app.get("/api/agents/{agent_id}/messages")
    async def outstanding_messages(agent_id: UUID):
        return await asyncio.to_thread(controller.messages.list, str(agent_id))

    @app.post("/api/agents/{agent_id}/messages", status_code=202)
    async def send_agent_message(agent_id: UUID, request: MessageRequest):
        result = await asyncio.to_thread(controller.messages.send, str(agent_id), request)
        await broadcast()
        return result

    @app.post("/api/agents/{agent_id}/commands", status_code=202)
    async def self_session_command(agent_id: UUID, request: MessageRequest):
        result = await asyncio.to_thread(
            controller.messages.send, str(agent_id), request, "command"
        )
        await broadcast()
        return result

    @app.delete("/api/agents/{agent_id}/messages/{message_id}")
    async def delete_outstanding_message(agent_id: UUID, message_id: UUID):
        result = await asyncio.to_thread(controller.messages.delete, str(agent_id), str(message_id))
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        return result

    @app.post("/api/agents/{agent_id}/product")
    async def publish_product(agent_id: UUID, request: ProductRequest):
        result = await asyncio.to_thread(products.publish, str(agent_id), request)
        await broadcast()
        return result

    @app.delete("/api/agents/{agent_id}/product")
    async def clear_product(agent_id: UUID):
        result = await asyncio.to_thread(products.clear, str(agent_id))
        await broadcast()
        return result

    @app.get("/api/agents/{agent_id}/products/{product_id}/download")
    async def download_product(agent_id: UUID, product_id: UUID):
        product, stream = await asyncio.to_thread(products.download, str(agent_id), str(product_id))

        def content():
            try:
                while block := stream.read(65536):
                    yield block
            finally:
                stream.close()

        def finish_download():
            stream.close()
            products.collect()  # Retry cleanup of a superseded snapshot held open by this download.

        return StreamingResponse(
            content(),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(product.filename, safe=""),
                "Content-Length": str(product.size),
                "Cache-Control": "no-store",
            },
            background=BackgroundTask(finish_download),
        )

    @app.post("/api/agents/{parent_id}/children", status_code=201)
    async def spawn_child(parent_id: UUID, request: SpawnRequest):
        result = await asyncio.to_thread(orchestration.spawn, str(parent_id), request)
        try:
            await broadcast()
        except Exception:
            log.exception("Child is queued; deferred creation broadcast")
        return result

    @app.get("/api/agents/{parent_id}/children")
    async def children(parent_id: UUID):
        return await asyncio.to_thread(orchestration.children, str(parent_id))

    @app.get("/api/agents/{parent_id}/children/{child_id}")
    async def child_status(parent_id: UUID, child_id: UUID):
        return await asyncio.to_thread(orchestration.status, str(parent_id), str(child_id))

    @app.post("/api/agents/{parent_id}/children/{child_id}/message")
    async def child_message(parent_id: UUID, child_id: UUID, request: ChildMessage):
        result = await asyncio.to_thread(
            orchestration.message, str(parent_id), str(child_id), request
        )
        await broadcast()
        return result

    @app.post("/api/agents/{parent_id}/children/{child_id}/wake")
    async def child_wake(parent_id: UUID, child_id: UUID, request: WakeRequest):
        result = await asyncio.to_thread(
            orchestration.wake, str(parent_id), str(child_id), request.message
        )
        await broadcast()
        return result

    @app.post("/api/agents/{parent_id}/children/{child_id}/stop")
    async def child_stop(parent_id: UUID, child_id: UUID, request: ChildStop):
        result = await asyncio.to_thread(
            orchestration.stop, str(parent_id), str(child_id), request.force
        )
        await broadcast()
        return result

    @app.post("/api/agents/{parent_id}/children/{child_id}/wait")
    async def child_wait(parent_id: UUID, child_id: UUID):
        result = await asyncio.to_thread(orchestration.wait, str(parent_id), str(child_id))
        await broadcast()
        return result

    @app.post("/api/agents/{agent_id}/archive-history")
    async def archive_history(agent_id: UUID, request: HistoryArchiveRequest):
        result = await asyncio.to_thread(history_archiver.archive, str(agent_id), request)
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        return result

    @app.get("/api/agents/{agent_id}/session-messages")
    async def session_messages(agent_id: UUID):
        return await asyncio.to_thread(session_editor.list, str(agent_id))

    @app.post("/api/agents/{agent_id}/delete-session-messages")
    async def delete_session_messages(agent_id: UUID, request: SessionDeleteRequest):
        result = await asyncio.to_thread(session_editor.delete, str(agent_id), request)
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        return result

    @app.get("/api/agents/{agent_id}/history-archives/{archive_id}")
    async def history_archive_page(
        agent_id: UUID,
        archive_id: UUID,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=8000, ge=1, le=MAX_PAGE_BYTES),
        format: Literal["text", "jsonl"] = "text",
    ):
        return await asyncio.to_thread(
            retrieve_history,
            store,
            str(agent_id),
            archive_id,
            offset,
            limit,
            format,
        )

    @app.post("/api/agents/{agent_id}/meta-compact", status_code=202)
    async def meta_compact(agent_id: UUID, request: MetaCompactRequest):
        job = await asyncio.to_thread(meta_compactor.start, str(agent_id), request)
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        return job

    @app.post("/api/agents/{agent_id}/repair-tool-outputs")
    async def repair_tool_outputs(agent_id: UUID):
        result = await asyncio.to_thread(output_repair.repair, str(agent_id))
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        return result

    @app.post("/api/agents/{agent_id}/compact-tool-inputs")
    async def compact_tool_inputs(agent_id: UUID):
        result = await asyncio.to_thread(tool_input_compactor.compact, str(agent_id))
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        return result

    @app.post("/api/agents/{agent_id}/revert-tool-input-compaction")
    async def revert_tool_input_compaction(
        agent_id: UUID, request: RevertToolInputsRequest | None = None
    ):
        options = request or RevertToolInputsRequest()
        result = await asyncio.to_thread(
            tool_input_compactor.revert, str(agent_id), options.allow_history_loss
        )
        await asyncio.to_thread(controller.refresh)
        await broadcast()
        return result

    @app.post("/api/agents/{agent_id}/archive-and-forget", status_code=202)
    async def archive_and_forget(agent_id: UUID, options: ArchiveRequest, request: Request):
        require_browser_operator(request)
        result = await asyncio.to_thread(agent_archives.start, str(agent_id), options)
        await broadcast()
        return result | {
            "warning": "The private archive contains the exact raw session and may contain secrets."
        }

    @app.get("/api/archives")
    async def list_agent_archives(request: Request):
        require_browser_operator(request)
        return await asyncio.to_thread(agent_archives.list)

    @app.get("/api/archive-jobs/{request_id}")
    async def get_agent_archive_job(request_id: UUID, request: Request):
        require_browser_operator(request)
        return await asyncio.to_thread(agent_archives.get_job, str(request_id))

    @app.post("/api/archives/{archive_id}/resurrect")
    async def resurrect_agent_archive(
        archive_id: UUID, options: ResurrectRequest, request: Request
    ):
        require_browser_operator(request)
        result = await asyncio.to_thread(agent_archives.resurrect, str(archive_id), options)
        await broadcast()
        return result

    @app.delete("/api/archives/{archive_id}")
    async def delete_agent_archive(archive_id: UUID, request: Request):
        require_browser_operator(request)
        return await asyncio.to_thread(agent_archives.delete, str(archive_id))

    @app.get("/api/archives/{archive_id}/download")
    async def download_agent_archive(archive_id: UUID, request: Request):
        require_browser_operator(request)
        record, stream = await asyncio.to_thread(agent_archives.download, str(archive_id))

        def content():
            try:
                while block := stream.read(65536):
                    yield block
            finally:
                stream.close()

        return StreamingResponse(
            content(),
            media_type="application/zip",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(f"{record['name']}-{record['id']}.zip", safe=""),
                "Content-Length": str(record["size"]),
                "Cache-Control": "no-store",
            },
            background=BackgroundTask(stream.close),
        )

    @app.post("/api/agents/{agent_id}/wake")
    async def wake(agent_id: UUID, request: WakeRequest):
        agent = await asyncio.to_thread(controller.wake, str(agent_id), request.message)
        await broadcast()
        return agent.model_dump(mode="json") | {"alive": processes.alive(agent)}

    @app.post("/api/agents/{agent_id}/stop")
    async def stop(agent_id: UUID):
        agent = await asyncio.to_thread(controller.stop, str(agent_id))
        await broadcast()
        return agent.model_dump(mode="json") | {"alive": False}

    @app.delete("/api/agents/{agent_id}")
    async def forget(agent_id: UUID):
        agent = await asyncio.to_thread(controller.forget, str(agent_id))
        await asyncio.to_thread(products.collect)
        try:
            await asyncio.to_thread(uploads.forget, str(agent.id))
            await asyncio.to_thread(controller.files.forget, agent.id)
        except (OSError, ValueError):
            log.warning("Could not clear forgotten agent's file reference metadata")
        await broadcast()
        result = {"id": str(agent.id), "forgotten": True, "session_file": agent.session_file}
        if agent.cleanup_prompt:
            result["cleanup"] = agent.cleanup
        return result

    @app.get("/api/pi/sessions")
    def list_sessions():
        with controller.lock:
            return sessions.list()

    @app.post("/api/agents/adopt", status_code=201)
    async def adopt(request: AdoptRequest):
        def register():
            with controller.lock:
                agent = sessions.adopt(request)
                controller.refresh()
                return agent.model_dump(mode="json") | {"alive": False}

        result = await asyncio.to_thread(register)
        await broadcast()
        return result

    @app.get("/api/grok/sessions")
    def list_grok_sessions():
        with controller.lock:
            return grok.list()

    @app.post("/api/agents/import/grok", status_code=201)
    async def import_grok(request: GrokImportRequest):
        def register():
            with controller.lock:
                agent = grok.import_session(request)
                controller.refresh()
                return agent.model_dump(mode="json") | {"alive": False}

        result = await asyncio.to_thread(register)
        await broadcast()
        return result

    async def queue_websocket(ws: WebSocket, queue: asyncio.Queue, permission=None) -> None:
        async def sender():
            while True:
                value = await queue.get()
                if permission is not None and not await permission():
                    return
                await ws.send_json(value)

        async def receiver():
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    return

        async def monitor_permission():
            while True:
                await asyncio.sleep(2)
                if not await permission():
                    return

        tasks = [asyncio.create_task(sender()), asyncio.create_task(receiver())]
        if permission is not None:
            tasks.append(asyncio.create_task(monitor_permission()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            with CancelScope(shield=True):
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    @app.websocket("/ws/state")
    async def state_ws(ws: WebSocket):
        if not same_origin(ws.headers):
            await ws.close(code=1008)
            return
        await ws.accept()
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        listeners.add(queue)
        queue.put_nowait(controller.state)

        try:
            await queue_websocket(ws, queue)
        finally:
            listeners.discard(queue)

    @app.websocket("/ws/federation/presence")
    async def federation_presence_ws(ws: WebSocket):
        if not same_origin(ws.headers) or not federation:
            await ws.close(code=1008)
            return
        await ws.accept()
        queue = federation.subscribe_presence()
        try:
            await queue_websocket(ws, queue)
        finally:
            federation.unsubscribe_presence(queue)

    async def remote_browser_allowed(ws: WebSocket, node_id: str, subscribe: bool = True) -> bool:
        # Shared peer caches never confer browser authorization. Check each connection
        # at the destination controller, even when another browser already unlocked it.
        try:
            result = await federation.request(
                node_id,
                "GET",
                "/api/auth/check",
                "" if subscribe else "subscribe=false",
                b"",
                authorization=ws.headers.get("x-swarm-authorization", ""),
            )
            if int(result.get("status", 502)) == 404:
                # Older unprotected peers have no auth-check route. Their data endpoint
                # must itself allow the request; a protected peer still returns 401.
                result = await federation.request(
                    node_id,
                    "GET",
                    "/api/state",
                    "",
                    b"",
                    authorization=ws.headers.get("x-swarm-authorization", ""),
                )
            if int(result.get("status", 502)) == 200:
                return True
        except (OSError, ValueError, RuntimeError, TimeoutError):
            pass
        await ws.close(code=4401, reason="Remote Swarm authentication required or unavailable")
        return False

    @app.websocket("/ws/federation/{node_id}/state")
    async def federation_state_ws(ws: WebSocket, node_id: str):
        if not same_origin(ws.headers) or not federation:
            await ws.close(code=1008)
            return
        if not await remote_browser_allowed(ws, node_id):
            return
        await ws.accept()
        queue = federation.subscribe_state(node_id)
        try:
            await queue_websocket(
                ws, queue, permission=lambda: remote_browser_allowed(ws, node_id, subscribe=False)
            )
        finally:
            federation.unsubscribe_state(node_id, queue)

    @app.websocket("/ws/federation/{node_id}/terminal/{agent_id}")
    async def federation_terminal(
        ws: WebSocket, node_id: str, agent_id: UUID, cols: int = 120, rows: int = 34
    ):
        if not same_origin(ws.headers) or not federation:
            await ws.close(code=1008)
            return
        if not await remote_browser_allowed(ws, node_id):
            return
        try:
            stream = await federation.open_terminal(
                node_id,
                str(agent_id),
                cols,
                rows,
                authorization=ws.headers.get("x-swarm-authorization", ""),
            )
        except (OSError, ValueError, RuntimeError, TimeoutError):
            await ws.close(code=1008, reason="remote terminal is unavailable")
            return
        await ws.accept()

        async def output():
            while True:
                data = await stream.receive()
                if data is None:
                    return
                await ws.send_bytes(data)

        async def input_():
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    return
                if message.get("text") is not None:
                    await stream.send_text(message["text"])

        tasks = [asyncio.create_task(output()), asyncio.create_task(input_())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            with CancelScope(shield=True):
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await stream.close()

    @app.websocket("/ws/terminal/{agent_id}")
    async def terminal(ws: WebSocket, agent_id: UUID, cols: int = 120, rows: int = 34):
        if not same_origin(ws.headers):
            await ws.close(code=1008)
            return
        try:
            agent = await asyncio.to_thread(store.get, agent_id)
        except (OSError, ValueError):
            await ws.close(code=1008)
            return
        if not await asyncio.to_thread(processes.alive, agent):
            await ws.close(code=1008, reason="agent is not running; wake it explicitly")
            return
        await ws.accept()
        await bridge(ws, processes, agent, cols, rows)

    if STATIC.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
