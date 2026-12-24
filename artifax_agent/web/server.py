"""FastAPI application factory, security middleware, and 32-route Artifax Web Workspace API (§6, §8.3)."""
from __future__ import annotations

import hmac
import json
import mimetypes
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Literal

import blake3
from fastapi import FastAPI, Header, HTTPException, Path as FPath, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from hypo_verify.llm.errors import redact_secrets

from ..docs_writer.reporter import DOSSIER, PROGRESS_LOG
from ..docs_writer.tech_spec import tech_spec_status
from ..schemas.engine_contract import with_user_symbols
from ..schemas.errors import ArtifaxError, ConfigError, IntegrityError
from ..schemas.llm_io import TaskSpecDraft
from ..service import ART
from ..service.lineage import build_inherited_context, lineage_header, verify_lineage
from ..service.engine_preflight import run_engine_preflight
from ..service.readonly import audit_workspace, pareto_doc, probe_point, stated_goal
from ..storage.state_db import utc_now
from .config import WebConfig, resolve_budget_limits
from .event_bridge import StreamRegistry, stream_project_events
from .exporter import build_bundle, build_sim_archive, sweep_old_tmp
from .assumptions import attach_planner_record
from .planner import PlannerService, estimate_budget_fit
from .preflight import Preflight
from .revision_scope import asks_for_no_change, only_asks_to_resume
from .project_store import ALLOWED_INTENTS, PROJECT_ID_PATTERN, ProjectStore
from .run_manager import RunManager
from . import spec_service
from .schemas import (
    AuditOut,
    CancelOut,
    CancelRequest,
    CapabilitiesOut,
    ChatAppend,
    ChatPageOut,
    ConfigOut,
    HealthOut,
    LineageAuditView,
    PROJECT_ID_RE,
    ParetoOut,
    PlannerRequest,
    PlannerResponse,
    PlannerUsage,
    ProbeOut,
    ProjectCreate,
    ProjectDetailOut,
    ProjectListOut,
    ProjectOut,
    ProjectPatch,
    ResumeRequest,
    RevisionAccepted,
    RevisionRequest,
    RunAccepted,
    RunRequest,
    SimulateOut,
    SimulateRequest,
    SpecRequest,
    TechSpecOut,
    TextDocOut,
    TrashListOut,
    TrashPurgeOut,
    TrashPurgeRequest,
    TrashRestoreOut,
)

__all__ = ["create_app", "STATIC_DIR", "CSP_HEADER"]

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
CSP_HEADER = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
MAX_BODY_BYTES = 256 * 1024
MAX_DOSSIER_BYTES = 4 * 1024 * 1024
MAX_LOG_BYTES = 8 * 1024 * 1024

mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")


class _TokenBucket:
    def __init__(self, rate_per_s: float, capacity: float) -> None:
        self.rate = rate_per_s
        self.capacity = capacity
        self.tokens = capacity
        self.last = time.monotonic()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
            self.last = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


class _IdempotencyCache:
    def __init__(self, ttl_s: float = 600.0) -> None:
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, int, dict[str, Any]]] = {}

    def get(self, key: str) -> tuple[int, dict[str, Any]] | None:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            exp, status, body = item
            if time.monotonic() > exp:
                self._entries.pop(key, None)
                return None
            return status, body

    def put(self, key: str, status: int, body: dict[str, Any]) -> None:
        with self._lock:
            self._entries[key] = (time.monotonic() + self.ttl_s, status, body)


def _err_resp(
    status_code: int,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    request_id: str = "",
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> JSONResponse:
    detail: dict[str, Any] = {
        "code": code,
        "message": redact_secrets(message)[:300],
        "retryable": retryable,
        "request_id": request_id,
        **extra,
    }
    resp = JSONResponse(status_code=status_code, content={"detail": detail}, headers=headers)
    if request_id:
        resp.headers["X-Request-Id"] = request_id
    return resp


def _allowed_hosts(config: WebConfig) -> set[str]:
    base = {"127.0.0.1", "localhost", "::1", "[::1]", config.host.lower()}
    out = set(base)
    for h in base:
        out.add(f"{h}:{config.port}")
    for h in config.allow_hosts:
        out.add(h.strip().lower())
    return out


def _host_matches(host_header: str, allowed: set[str]) -> bool:
    h = host_header.strip().lower()
    if not h:
        return False
    if h in allowed:
        return True
    # Allow any loopback port (useful when binding port 0 in tests)
    bare = h
    if bare.startswith("["):
        bare = bare.split("]", 1)[0] + "]"
    elif ":" in bare:
        bare = bare.rsplit(":", 1)[0]
    return bare in allowed


def _origin_matches(origin: str, allowed: set[str]) -> bool:
    o = origin.strip().lower()
    if not o:
        return True
    for scheme in ("http://", "https://"):
        if o.startswith(scheme):
            host_part = o[len(scheme) :].split("/", 1)[0]
            return _host_matches(host_part, allowed)
    return False


def _unlink_silent(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def create_app(
    config: WebConfig,
    *,
    assembler: Callable[..., tuple[Any, Any, Any]] | None = None,
    planner_client_factory: Callable[..., Any] | None = None,
    utc_date_fn: Callable[[], str] | None = None,
) -> FastAPI:
    """Create an isolated FastAPI app with all state stored on `app.state` (no module singletons)."""
    store = ProjectStore(config.projects_dir)
    preflight = Preflight(config)
    run_manager = RunManager(config, store, assembler=assembler, tech_spec_client_factory=planner_client_factory)
    planner = PlannerService(
        config,
        store,
        preflight,
        client_factory=planner_client_factory,
        utc_date_fn=utc_date_fn,
    )
    stream_registry = StreamRegistry()
    idem_cache = _IdempotencyCache()
    allowed_hosts = _allowed_hosts(config)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        sweep_old_tmp(store.tmp_dir)
        yield
        run_manager.shutdown()

    openapi_url = "/openapi.json" if config.enable_openapi else None
    app = FastAPI(
        title="Artifax Web Workspace",
        docs_url=None,
        redoc_url=None,
        openapi_url=openapi_url,
        lifespan=lifespan,
    )
    app.state.config = config
    app.state.store = store
    app.state.preflight = preflight
    app.state.run_manager = run_manager
    app.state.planner = planner
    app.state.stream_registry = stream_registry
    app.state.rate_global = _TokenBucket(60.0, 120.0)
    app.state.rate_planner = _TokenBucket(10.0 / 60.0, 10.0)
    app.state.rate_runs = _TokenBucket(6.0 / 60.0, 6.0)
    app.state.rate_limits_enabled = True

    @app.middleware("http")
    async def security_middleware(request: Request, call_next: Callable[..., Any]) -> Response:
        req_id = uuid.uuid4().hex[:12]
        request.state.request_id = req_id
        path = request.url.path
        method = request.method.upper()

        # S4: Host header allow-list
        host_hdr = request.headers.get("host", "")
        if not _host_matches(host_hdr, allowed_hosts):
            return _err_resp(421, "BAD_HOST", "Host header is not allowed", request_id=req_id)

        # S5: Origin check on mutating methods
        if method in ("POST", "PATCH", "PUT", "DELETE"):
            origin = request.headers.get("origin", "")
            if origin and not _origin_matches(origin, allowed_hosts):
                return _err_resp(403, "FORBIDDEN_ORIGIN", "Origin header is not allowed", request_id=req_id)

        # S5: Content-Type JSON check on POST/PATCH (except parameterless restore)
        if method in ("POST", "PATCH") and not path.endswith("/restore"):
            ct = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ct != "application/json":
                return _err_resp(
                    415,
                    "UNSUPPORTED_MEDIA_TYPE",
                    "Content-Type must be application/json",
                    request_id=req_id,
                )

        # S9: Body size limit (256 KiB)
        cl_hdr = request.headers.get("content-length")
        if cl_hdr:
            try:
                if int(cl_hdr) > MAX_BODY_BYTES:
                    return _err_resp(413, "PAYLOAD_TOO_LARGE", "request body exceeds 256 KiB", request_id=req_id)
            except ValueError:
                pass

        # S3: Bearer token auth on all /api/v1/* except /api/v1/health
        if config.token and path.startswith("/api/v1/") and path != "/api/v1/health":
            auth = request.headers.get("authorization") or ""
            prefix = "Bearer "
            supplied = auth[len(prefix) :] if auth.startswith(prefix) else ""
            if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), config.token.encode("utf-8")):
                return _err_resp(401, "UNAUTHORIZED", "valid bearer token required", request_id=req_id)

        # S12: Rate limiting
        if app.state.rate_limits_enabled and path.startswith("/api/v1/") and path != "/api/v1/health":
            if not app.state.rate_global.allow():
                return _err_resp(
                    429, "RATE_LIMITED", "global rate limit exceeded", retryable=True, request_id=req_id
                )
            if (
                (path == "/api/v1/planner/plan" or path.endswith("/spec"))
                and method == "POST"
                and not app.state.rate_planner.allow()
            ):
                return _err_resp(
                    429, "RATE_LIMITED", "planner rate limit exceeded", retryable=True, request_id=req_id
                )
            if (
                method == "POST"
                and (path.endswith("/run") or path.endswith("/resume") or path.endswith("/revisions"))
                and not app.state.rate_runs.allow()
            ):
                return _err_resp(
                    429, "RATE_LIMITED", "run start rate limit exceeded", retryable=True, request_id=req_id
                )

        response = await call_next(request)
        response.headers["X-Request-Id"] = req_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if path == "/" or path.startswith("/static/"):
            response.headers["Content-Security-Policy"] = CSP_HEADER
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_exc_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        req_id = getattr(request.state, "request_id", "")
        errs = exc.errors()
        # Map invalid project_id path parameter to 400 INVALID_PROJECT_ID per S1
        for e in errs:
            loc = e.get("loc") or ()
            if "path" in loc and "project_id" in loc:
                return _err_resp(400, "INVALID_PROJECT_ID", "invalid project identifier", request_id=req_id)
        # Map free-text on resume to 422 TEXT_NOT_ALLOWED_ON_RESUME
        if request.url.path.endswith("/resume"):
            for e in errs:
                if e.get("type") == "extra_forbidden" and any(
                    k in (e.get("loc") or ()) for k in ("directive", "text", "goal")
                ):
                    return _err_resp(
                        422,
                        "TEXT_NOT_ALLOWED_ON_RESUME",
                        "free-text directives are not allowed on resume; use iterate",
                        request_id=req_id,
                    )
        msg = "; ".join(f"{'.'.join(str(x) for x in e.get('loc', ()))}: {e.get('msg', '')}" for e in errs[:4])
        return _err_resp(422, "VALIDATION_ERROR", msg or "invalid request payload", request_id=req_id)

    @app.exception_handler(ArtifaxError)
    async def artifax_exc_handler(request: Request, exc: ArtifaxError) -> JSONResponse:
        req_id = getattr(request.state, "request_id", "")
        code = exc.code
        status_map = {
            "INVALID_PROJECT_ID": 400,
            "PATH_ESCAPE": 400,
            "CONFIRM_MISMATCH": 400,
            "PROJECT_NOT_FOUND": 404,
            "NO_RUN_IN_WORKSPACE": 404,
            "PROJECT_BUSY": 409,
            "HAS_CHILDREN": 409,
            "INTENT_NOT_ALLOWED": 409,
            "PREFLIGHT_BLOCKED": 409,
            "PARENT_AUDIT_FAILED": 409,
            "NOT_RUNNING": 409,
            "SIM_NOT_BUILT_YET": 409,
            "SIM_NOT_AVAILABLE": 409,
            "EXPORT_BLOCKED": 409,
            "EXPORT_UNVERIFIED": 409,
            "AUDIT_FAILED": 409,
            "PROJECT_ID_CONFLICT": 409,
            "PROJECT_UNREADABLE": 409,
            "RUN_MANIFEST_SEAL_MISMATCH": 409,
            "DOSSIER_EDITED_OUT_OF_BAND": 409,
            "PLANNER_BUDGET_EXHAUSTED": 402,
            "RUN_CAPACITY": 429,
            "STREAM_CAPACITY": 429,
            "BUDGET_LIMITS_INVALID": 422,
            "BUDGET_ABOVE_CEILING": 422,
            "TASK_SPEC_INVALID": 422,
            "REVISION_NO_CHANGE": 409,
            "NOTHING_TO_RESUME": 409,
            "PLANNER_BAD_OUTPUT": 422,
            "POINT_OUT_OF_BOUNDS": 422,
            "UNKNOWN_DESIGN_VARIABLE": 422,
        }
        status = status_map.get(code, 400 if isinstance(exc, ConfigError) else 409 if isinstance(exc, IntegrityError) else 500)
        extra: dict[str, Any] = {}
        for attr in ("blockers", "failed_checks", "findings", "running", "busy_kind", "allowed", "field_errors"):
            if hasattr(exc, attr):
                extra[attr] = getattr(exc, attr)
        hdrs = {"Retry-After": "15"} if status == 429 else None
        return _err_resp(status, code, exc.message, retryable=(status in (429, 502, 503)), request_id=req_id, headers=hdrs, **extra)

    @app.exception_handler(HTTPException)
    async def http_exc_handler(request: Request, exc: HTTPException) -> JSONResponse:
        req_id = getattr(request.state, "request_id", "")
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            d = dict(exc.detail)
            d.setdefault("request_id", req_id)
            return JSONResponse(status_code=exc.status_code, content={"detail": d}, headers={"X-Request-Id": req_id})
        return _err_resp(exc.status_code, "HTTP_ERROR", str(exc.detail), request_id=req_id)

    def _pid(project_id: str) -> str:
        return store.validate_id(project_id)

    def _resolve_job_pricing() -> dict[str, Any]:
        if config.pricing_path and config.pricing_path.is_file():
            return {"pricing_path": str(config.pricing_path)}
        if config.pricing:
            return {"pricing_inline": {k: v.model_dump() for k, v in config.pricing.items()}}
        return {}

    # ============================================================================================= 1-4: system
    @app.get("/api/v1/health", response_model=HealthOut)
    def get_health() -> HealthOut:
        return preflight.health_snapshot(active_runs=len(run_manager.active_ids()))

    @app.get("/api/v1/config", response_model=ConfigOut)
    def get_config(response: Response) -> ConfigOut:
        response.headers["Cache-Control"] = "no-store"
        return preflight.config_snapshot(planner_usage=planner.usage_today())

    @app.get("/api/v1/capabilities", response_model=CapabilitiesOut)
    def get_capabilities() -> CapabilitiesOut:
        return preflight.capabilities_snapshot()

    @app.post("/api/v1/config/probe-llm", response_model=ProbeOut)
    def post_probe_llm() -> ProbeOut:
        return planner.probe_llm()

    # ============================================================================================= 5-9: projects CRUD
    @app.get("/api/v1/projects", response_model=ProjectListOut)
    def list_projects(
        q: str | None = Query(None, max_length=120),
        status: str | None = Query(None),
        include_archived: bool = Query(False),
        limit: int = Query(100, ge=1, le=200),
        cursor: str | None = Query(None),
    ) -> ProjectListOut:
        items, nxt, skipped = store.list_projects(
            is_running_cb=run_manager.is_running,
            q=q,
            status_filter=status,
            include_archived=include_archived,
            limit=limit,
            cursor=cursor,
        )
        return ProjectListOut(projects=items, next_cursor=nxt, skipped=skipped)

    @app.post("/api/v1/projects", response_model=ProjectOut, status_code=201)
    def create_project(
        body: ProjectCreate,
        idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=64),
    ) -> Any:
        if idempotency_key:
            hit = idem_cache.get(f"create:{idempotency_key}")
            if hit is not None:
                return JSONResponse(status_code=hit[0], content=hit[1])
        proj = store.create_project(display_name=body.display_name, physics_profile=body.physics_profile)
        if idempotency_key:
            idem_cache.put(f"create:{idempotency_key}", 201, proj.model_dump())
        return proj

    @app.get("/api/v1/projects/{project_id}", response_model=ProjectDetailOut)
    def get_project(project_id: str = FPath(..., pattern=PROJECT_ID_RE)) -> ProjectDetailOut:
        return store.get_detail(_pid(project_id), is_running_cb=run_manager.is_running)

    @app.patch("/api/v1/projects/{project_id}", response_model=ProjectOut)
    def patch_project(
        body: ProjectPatch,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
    ) -> ProjectOut:
        return store.patch_project(
            _pid(project_id),
            display_name=body.display_name,
            pinned=body.pinned,
            archived=body.archived,
            notes=body.notes,
            is_running_cb=run_manager.is_running,
        )

    @app.delete("/api/v1/projects/{project_id}")
    def delete_project(
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        confirm: str = Query(...),
        detach_children: bool = Query(False),
    ) -> dict[str, str]:
        trashed = store.soft_delete(
            _pid(project_id),
            confirm=confirm,
            detach_children=detach_children,
            is_running_cb=run_manager.is_running,
        )
        return {"trashed_as": trashed}

    # ============================================================================================= 10-15: artifacts/chat
    @app.get("/api/v1/projects/{project_id}/dossier", response_model=TextDocOut)
    def get_dossier(
        response: Response,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        if_none_match: str | None = Header(None, alias="If-None-Match"),
    ) -> Any:
        ws = store.resolve_dir(_pid(project_id), must_exist=True)
        dp = ws / DOSSIER
        if not dp.is_file() or dp.is_symlink():
            return TextDocOut(project_id=project_id, kind="dossier", content="", etag="empty", bytes=0)
        raw = dp.read_bytes()[:MAX_DOSSIER_BYTES]
        etag = blake3.blake3(raw).hexdigest()[:32]
        if if_none_match and if_none_match.strip('"') == etag:
            return Response(status_code=304, headers={"ETag": f'"{etag}"'})
        text = with_user_symbols(raw.decode("utf-8", errors="replace"), stated_goal(ws))
        response.headers["ETag"] = f'"{etag}"'
        return TextDocOut(project_id=project_id, kind="dossier", content=text, etag=etag, bytes=len(raw))

    @app.get("/api/v1/projects/{project_id}/spec", response_model=TechSpecOut)
    def get_spec(response: Response, project_id: str = FPath(..., pattern=PROJECT_ID_RE)) -> TechSpecOut:
        """Strictly read-only (0 tokens): the current TECH_SPEC.md, its provenance sidecar and a staleness flag."""
        response.headers["Cache-Control"] = "no-store"
        ws = store.resolve_dir(_pid(project_id), must_exist=True)
        st = tech_spec_status(ws)
        return TechSpecOut(project_id=project_id, exists=st["exists"], stale=st["stale"], modified=st["modified"],
                           markdown=with_user_symbols(st["markdown"], stated_goal(ws)), meta=st["meta"])

    @app.post("/api/v1/projects/{project_id}/spec", response_model=TechSpecOut)
    def post_spec(
        body: SpecRequest,
        response: Response,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
    ) -> TechSpecOut:
        """Generate or refresh TECH_SPEC.md on demand. Spend is metered on the daily Flash governor (planner ledger)."""
        response.headers["Cache-Control"] = "no-store"
        pid = _pid(project_id)
        ws = store.resolve_dir(pid, must_exist=True)
        if run_manager.is_running(pid):
            busy = ArtifaxError("PROJECT_BUSY", "a run is active for this project; the specification is written when it ends")
            busy.busy_kind = "run"  # type: ignore[attr-defined]
            raise busy
        st0, _, _ = store.derive_status(ws)
        if st0 in ("DRAFT", "INIT_INTERRUPTED", "UNREADABLE"):
            raise ArtifaxError("INTENT_NOT_ALLOWED", f"no run to specify in status {st0}")
        res = spec_service.generate_on_demand(ws, planner=planner, preflight=preflight, config=config, force=body.force)
        usage = planner.usage_today()
        return TechSpecOut(project_id=project_id, exists=True, stale=False, modified=False,
                           markdown=with_user_symbols(res["markdown"], stated_goal(ws)),
                           meta=res["meta"], day_spent_usd=usage.day_spent_usd, day_cap_usd=usage.day_cap_usd)

    @app.get("/api/v1/projects/{project_id}/progress-log", response_model=TextDocOut)
    def get_progress_log(
        response: Response,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        tail_cycles: int | None = Query(None, ge=1, le=200),
        if_none_match: str | None = Header(None, alias="If-None-Match"),
    ) -> Any:
        ws = store.resolve_dir(_pid(project_id), must_exist=True)
        lp = ws / PROGRESS_LOG
        if not lp.is_file() or lp.is_symlink():
            return TextDocOut(project_id=project_id, kind="progress_log", content="", etag="empty", bytes=0)
        raw = lp.read_bytes()[:MAX_LOG_BYTES]
        etag = blake3.blake3(raw).hexdigest()[:32]
        if if_none_match and if_none_match.strip('"') == etag and tail_cycles is None:
            return Response(status_code=304, headers={"ETag": f'"{etag}"'})
        text = raw.decode("utf-8", errors="replace")
        if tail_cycles is not None:
            sections = text.split("\n## Cycle ")
            if len(sections) > tail_cycles + 1:
                text = sections[0] + "\n## Cycle " + "\n## Cycle ".join(sections[-tail_cycles:])
        text = with_user_symbols(text, stated_goal(ws))
        response.headers["ETag"] = f'"{etag}"'
        return TextDocOut(project_id=project_id, kind="progress_log", content=text, etag=etag, bytes=len(raw))

    @app.get("/api/v1/projects/{project_id}/audit", response_model=AuditOut)
    def get_audit(
        response: Response,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
    ) -> AuditOut:
        response.headers["Cache-Control"] = "no-store"
        ws = store.resolve_dir(_pid(project_id), must_exist=True)
        live = run_manager.is_running(project_id)
        t0 = time.monotonic()
        rep = audit_workspace(ws)
        if not rep["passed"] and live:
            time.sleep(0.25)
            rep = audit_workspace(ws)
        checks = {str(k): bool(v) for k, v in rep["checks"].items()}
        failed = [k for k, v in checks.items() if not v]
        lv = verify_lineage(ws, store.root)
        lineage_out = LineageAuditView(ok=lv.ok, detail=lv.detail) if lv.parent_project_id else None
        return AuditOut(
            ok=bool(rep["passed"]),
            live=live,
            checks=checks,
            failed=failed,
            task_lock_blake3=rep.get("task_lock_blake3"),
            manifest_blake3=rep.get("manifest_blake3"),
            epistemic_scope=rep.get("epistemic_scope"),
            lineage=lineage_out,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    @app.get("/api/v1/projects/{project_id}/pareto", response_model=ParetoOut)
    def get_pareto(project_id: str = FPath(..., pattern=PROJECT_ID_RE)) -> ParetoOut:
        ws = store.resolve_dir(_pid(project_id), must_exist=True)
        try:
            doc = pareto_doc(ws)
        except ConfigError:
            return ParetoOut()
        if run_manager.is_running(project_id):     # a live worker is between writing and sealing
            doc["audit_failed"] = False
        return ParetoOut.model_validate(doc)

    @app.get("/api/v1/projects/{project_id}/chat", response_model=ChatPageOut)
    def get_chat(
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        after: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=200),
    ) -> ChatPageOut:
        entries, has_more = store.get_chat(_pid(project_id), after=after, limit=limit)
        return ChatPageOut(project_id=project_id, entries=entries, has_more=has_more)

    @app.post("/api/v1/projects/{project_id}/chat", status_code=201)
    def post_chat(
        body: ChatAppend,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
    ) -> dict[str, int]:
        entry = store.append_chat(_pid(project_id), role=body.role, intent=body.intent, text=body.text)
        return {"seq": entry.seq}

    # ============================================================================================= 16-21: runs/stream/sim
    @app.post("/api/v1/projects/{project_id}/run", response_model=RunAccepted, status_code=202)
    def post_run(
        body: RunRequest,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=64),
    ) -> Any:
        pid = _pid(project_id)
        if idempotency_key:
            hit = idem_cache.get(f"run:{pid}:{idempotency_key}")
            if hit is not None:
                return JSONResponse(status_code=hit[0], content=hit[1])
        ws = store.resolve_dir(pid, must_exist=True)
        status, _, _ = store.derive_status(ws, is_running=run_manager.is_running(pid))
        if status == "RUNNING":  # P2-7: an active run is a busy project, not an intent-state problem
            busy = ArtifaxError("PROJECT_BUSY", "a run is already active for this project")
            busy.busy_kind = "run"  # type: ignore[attr-defined]
            raise busy
        if status not in ("DRAFT", "INIT_INTERRUPTED"):
            err = ArtifaxError("INTENT_NOT_ALLOWED", f"cannot start a run in status {status}")
            err.allowed = ALLOWED_INTENTS.get(status, [])  # type: ignore[attr-defined]
            raise err
        if body.directive_mode == "goal" and only_asks_to_resume(body.directive):   # would be read as a new design
            raise ArtifaxError("NOTHING_TO_RESUME", "nothing is locked in this project, so there is no run to resume: "
                               "send the design request to start one, or tag the project whose run you want to resume")
        limits = resolve_budget_limits(
            body.budget.preset,
            max_cost_usd=body.budget.max_cost_usd,
            max_cycles=body.budget.max_cycles,
            max_wall_clock_s=body.budget.max_wall_clock_s,
            max_input_tokens=body.budget.max_input_tokens,
            max_output_tokens=body.budget.max_output_tokens,
            max_tokens_per_cycle=body.budget.max_tokens_per_cycle,
            ceiling_usd=config.max_run_cost_usd,
        )
        blockers = preflight.check(
            require_reasoning=(body.directive_mode == "goal"),
            require_cargo=(config.runner == "process"),
            physics_profile=body.physics_profile,
            budget_limits=limits if body.directive_mode == "goal" else None,
            prompt_chars=len(body.directive) if body.directive_mode == "goal" else None,
        )
        if blockers:
            err = ArtifaxError("PREFLIGHT_BLOCKED", blockers[0].message)
            err.blockers = [b.model_dump() for b in blockers]  # type: ignore[attr-defined]
            raise err

        task_spec_raw = None
        if body.directive_mode == "task_spec_draft":
            assert body.task_spec_draft is not None
            try:
                tsd = TaskSpecDraft.model_validate(body.task_spec_draft)
                pre = run_engine_preflight(tsd, body.directive or json.dumps(body.task_spec_draft, sort_keys=True))
                if pre.blocks:  # the same pipeline INIT_LOCK runs: never hand the engine a seed it will reject
                    raise ConfigError(pre.blocks[0].code, pre.blocks[0].detail[:240])
                task_spec_raw = pre.draft.model_dump(mode="json")
                if body.directive.strip():
                    task_spec_raw["raw_goal_text"] = body.directive.strip()[:4000]
            except Exception as exc:
                err = ArtifaxError("TASK_SPEC_INVALID", str(exc)[:240])
                err.field_errors = [{"path": "task_spec_draft", "message": str(exc)[:200]}]  # type: ignore[attr-defined]
                raise err from exc

        job = {
            "intent": "start",
            "directive_mode": body.directive_mode,
            "goal": body.directive.strip() if body.directive_mode == "goal" else None,
            "task_spec_raw": task_spec_raw,
            "physics_profile": body.physics_profile,
            "limits": limits.model_dump(),
            "provider": config.provider,
            "reasoning_model": config.reasoning_model,
            "fast_model": config.fast_model,
            "init_max_output_tokens": config.init_max_output_tokens,
            "cargo_target_dir": str(config.cargo_target_dir) if config.cargo_target_dir else None,
            **_resolve_job_pricing(),
        }
        attach_planner_record(store.web_private, ws, body.task_spec_draft if task_spec_raw else None)
        run_manager.start_job(pid, job)
        meta = store.read_meta(ws, project_id=pid)
        meta["physics_profile"] = body.physics_profile
        meta["directive_mode"] = body.directive_mode
        meta["last_intent"] = "start"
        store.write_meta(ws, meta)
        if body.directive.strip():
            store.append_chat(pid, role="user", intent="start", text=body.directive.strip())

        est = estimate_budget_fit(preset=body.budget.preset, limits=limits, config=config, preflight=preflight)
        out = RunAccepted(
            project_id=pid,
            run_id=None,
            intent="start",
            status="RUNNING",
            stream_url=f"/api/v1/projects/{pid}/stream",
            estimate=est,
        )
        if idempotency_key:
            idem_cache.put(f"run:{pid}:{idempotency_key}", 202, out.model_dump())
        return out

    @app.post("/api/v1/projects/{project_id}/resume", response_model=RunAccepted, status_code=202)
    def post_resume(
        body: ResumeRequest,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=64),
    ) -> Any:
        pid = _pid(project_id)
        if idempotency_key:
            hit = idem_cache.get(f"resume:{pid}:{idempotency_key}")
            if hit is not None:
                return JSONResponse(status_code=hit[0], content=hit[1])
        ws = store.resolve_dir(pid, must_exist=True)
        status, _, info = store.derive_status(ws, is_running=run_manager.is_running(pid))
        if status == "RUNNING":
            busy = ArtifaxError("PROJECT_BUSY", "a run is already active for this project")
            busy.busy_kind = "run"  # type: ignore[attr-defined]
            raise busy
        if status not in ("PAUSED", "BUDGET_CAPPED", "FAILED"):
            err = ArtifaxError("INTENT_NOT_ALLOWED", f"cannot resume project in status {status}")
            err.allowed = ALLOWED_INTENTS.get(status, [])  # type: ignore[attr-defined]
            raise err
        blockers = preflight.check(require_reasoning=True, require_cargo=(config.runner == "process"))
        if blockers:
            err = ArtifaxError("PREFLIGHT_BLOCKED", blockers[0].message)
            err.blockers = [b.model_dump() for b in blockers]  # type: ignore[attr-defined]
            raise err
        overrides: dict[str, Any] = {}
        if body.budget is not None:
            lim = resolve_budget_limits(
                body.budget.preset,
                max_cost_usd=body.budget.max_cost_usd,
                max_cycles=body.budget.max_cycles,
                max_wall_clock_s=body.budget.max_wall_clock_s,
                max_input_tokens=body.budget.max_input_tokens,
                max_output_tokens=body.budget.max_output_tokens,
                max_tokens_per_cycle=body.budget.max_tokens_per_cycle,
                ceiling_usd=config.max_run_cost_usd,
            )
            overrides = {
                "max_cost_usd": lim.max_cost_usd,
                "max_cycles": lim.max_cycles,
                "max_wall_clock_s": lim.max_wall_clock_s,
                "max_total_input_tokens": lim.max_total_input_tokens,
                "max_total_output_tokens": lim.max_total_output_tokens,
                "max_tokens_per_cycle": lim.max_tokens_per_cycle,
            }
        job = {
            "intent": "resume",
            "budget_overrides": overrides,
            "provider": config.provider,
            "reasoning_model": config.reasoning_model,
            "fast_model": config.fast_model,
            "init_max_output_tokens": config.init_max_output_tokens,
            "cargo_target_dir": str(config.cargo_target_dir) if config.cargo_target_dir else None,
            **_resolve_job_pricing(),
        }
        run_manager.start_job(pid, job)
        meta = store.read_meta(ws, project_id=pid)
        meta["last_intent"] = "resume"
        store.write_meta(ws, meta)
        out = RunAccepted(
            project_id=pid,
            run_id=info.get("run_id"),
            intent="resume",
            status="RUNNING",
            stream_url=f"/api/v1/projects/{pid}/stream",
            estimate=None,
        )
        if idempotency_key:
            idem_cache.put(f"resume:{pid}:{idempotency_key}", 202, out.model_dump())
        return out

    @app.post("/api/v1/projects/{project_id}/revisions", response_model=RevisionAccepted, status_code=202)
    def post_revision(
        body: RevisionRequest,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=64),
    ) -> Any:
        parent_id = _pid(project_id)
        if idempotency_key:
            hit = idem_cache.get(f"rev:{parent_id}:{idempotency_key}")
            if hit is not None:
                return JSONResponse(status_code=hit[0], content=hit[1])
        parent_ws = store.resolve_dir(parent_id, must_exist=True)
        if run_manager.is_running(parent_id):
            err = ArtifaxError("PROJECT_BUSY", "cannot create revision while parent project is running")
            err.busy_kind = "run"  # type: ignore[attr-defined]
            raise err
        status, _, _ = store.derive_status(parent_ws, is_running=False)
        if "iterate" not in ALLOWED_INTENTS.get(status, []):
            err = ArtifaxError("INTENT_NOT_ALLOWED", f"iterate is not allowed in status {status}")
            err.allowed = ALLOWED_INTENTS.get(status, [])  # type: ignore[attr-defined]
            raise err

        # Step 2: Parent audit gate (I3, fail-closed before creating any child dir)
        rep = audit_workspace(parent_ws)
        if not rep["passed"]:
            failed = [k for k, v in rep["checks"].items() if not v]
            err = ArtifaxError("PARENT_AUDIT_FAILED", f"parent workspace audit failed: {', '.join(failed)}")
            err.failed_checks = failed  # type: ignore[attr-defined]
            raise err

        # Step 3: Preflight
        blockers = preflight.check(
            require_reasoning=(body.directive_mode == "goal"),
            require_cargo=(config.runner == "process"),
            physics_profile=body.physics_profile,
        )
        if blockers:
            err = ArtifaxError("PREFLIGHT_BLOCKED", blockers[0].message)
            err.blockers = [b.model_dump() for b in blockers]  # type: ignore[attr-defined]
            raise err

        limits = resolve_budget_limits(
            body.budget.preset,
            max_cost_usd=body.budget.max_cost_usd,
            max_cycles=body.budget.max_cycles,
            max_wall_clock_s=body.budget.max_wall_clock_s,
            max_input_tokens=body.budget.max_input_tokens,
            max_output_tokens=body.budget.max_output_tokens,
            max_tokens_per_cycle=body.budget.max_tokens_per_cycle,
            ceiling_usd=config.max_run_cost_usd,
        )

        # Step 4: Build InheritedContext (pure read-only on parent)
        inherited_ctx, inherited_b3 = build_inherited_context(
            parent_ws,
            parent_project_id=parent_id,
            include_dossier=body.inherit.dossier,
            include_model=body.inherit.model,
            include_refutations=body.inherit.refutations,
            include_vault_receipts=body.inherit.vault_receipts,
        )
        hdr = lineage_header(inherited_ctx.parent_header, inherited_b3)
        clipped_dir = body.directive.strip()[:3300]
        combined_goal = f"{hdr}\n\n{clipped_dir}"

        if body.task_spec_draft is None and asks_for_no_change(body.directive, inherited_ctx.parent_task_spec):
            raise ArtifaxError("REVISION_NO_CHANGE", "this message asks for no design change: it names no locked item, "
                                                     "value or limit. Use Resume to continue the run, or say what to change.")

        # Step 5: Dry-run TaskSpecDraft if provided
        task_spec_raw = None
        effective_mode = body.directive_mode
        if body.task_spec_draft is not None:
            effective_mode = "task_spec_draft"
            try:
                from ..service.lifecycle import PROFILE_MAP

                tsd = TaskSpecDraft.model_validate(body.task_spec_draft)
                pre = run_engine_preflight(
                    tsd,
                    clipped_dir or combined_goal,
                    profile=PROFILE_MAP.get(body.physics_profile, "STANDARD"),
                    placeholders=False,
                )
                if pre.blocks:
                    raise ConfigError(pre.blocks[0].code, pre.blocks[0].detail[:240])
                task_spec_raw = pre.draft.model_dump(mode="json")
                task_spec_raw["raw_goal_text"] = combined_goal[:4000]
            except Exception as exc:
                err = ArtifaxError("TASK_SPEC_INVALID", str(exc)[:240])
                err.field_errors = [{"path": "task_spec_draft", "message": str(exc)[:200]}]  # type: ignore[attr-defined]
                raise err from exc

        # Step 6-8: Create child dir, write parent_link.json, project_meta.json, inherited_context.json
        parent_link = {
            "project_id": parent_id,
            "task_lock_blake3": inherited_ctx.parent_header.task_lock_blake3,
            "run_id": inherited_ctx.parent_header.run_id,
            "linked_utc": utc_now(),
        }
        parent_meta = store.read_meta(parent_ws, project_id=parent_id, write_if_missing=False)
        child_display = body.display_name or f"{parent_meta.get('display_name', parent_id)[:60]} (rev)"
        child = store.create_project(
            display_name=child_display,
            physics_profile=body.physics_profile,
            origin="linked_revision",
            parent=parent_link,
            directive_mode=effective_mode,
            parent_id_for_slug=parent_id,
        )
        child_ws = store.resolve_dir(child.project_id, must_exist=True)
        web_dir = child_ws / ART / "web"
        web_dir.mkdir(parents=True, exist_ok=True)
        (web_dir / "parent_link.json").write_text(json.dumps(parent_link, indent=1, sort_keys=True), encoding="utf-8")
        (web_dir / "inherited_context.json").write_text(inherited_ctx.model_dump_json(indent=1), encoding="utf-8")

        # Step 9: Launch child worker
        job = {
            "intent": "iterate",
            "parent_project_id": parent_id,
            "directive_mode": effective_mode,
            "goal": combined_goal if effective_mode == "goal" else None,
            "task_spec_raw": task_spec_raw,
            "physics_profile": body.physics_profile,
            "limits": limits.model_dump(),
            "provider": config.provider,
            "reasoning_model": config.reasoning_model,
            "fast_model": config.fast_model,
            "init_max_output_tokens": config.init_max_output_tokens,
            "cargo_target_dir": str(config.cargo_target_dir) if config.cargo_target_dir else None,
            **_resolve_job_pricing(),
        }
        attach_planner_record(store.web_private, child_ws, body.task_spec_draft)
        run_manager.start_job(child.project_id, job)
        store.append_chat(
            child.project_id,
            role="system",
            intent="iterate",
            text=f"Revision of {parent_id} started",
            refs={"parent": parent_id, "child": child.project_id},
        )
        if clipped_dir:
            store.append_chat(child.project_id, role="user", intent="iterate", text=clipped_dir)

        est = estimate_budget_fit(
            preset=body.budget.preset, limits=limits, config=config, preflight=preflight, parent_ws=parent_ws
        )
        out = RevisionAccepted(
            project_id=child.project_id,
            parent_project_id=parent_id,
            child_project_id=child.project_id,
            inherited_context_blake3=inherited_b3,
            parent_task_lock_blake3=inherited_ctx.parent_header.task_lock_blake3,
            run_id=None,
            intent="iterate",
            status="RUNNING",
            stream_url=f"/api/v1/projects/{child.project_id}/stream",
            estimate=est,
        )
        if idempotency_key:
            idem_cache.put(f"rev:{parent_id}:{idempotency_key}", 202, out.model_dump())
        return out

    @app.post("/api/v1/projects/{project_id}/cancel", response_model=CancelOut, status_code=202)
    def post_cancel(
        body: CancelRequest,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
    ) -> CancelOut:
        pid = _pid(project_id)
        run_manager.cancel(pid, body.mode)
        return CancelOut(project_id=pid, mode=body.mode, accepted=True)

    @app.get("/api/v1/projects/{project_id}/stream")
    async def get_stream(
        request: Request,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        last_event_id: int | None = Query(None, ge=0),
        once: bool = Query(False),
    ) -> StreamingResponse:
        pid = _pid(project_id)
        store.resolve_dir(pid, must_exist=True)
        if not stream_registry.acquire(pid):
            raise ArtifaxError("STREAM_CAPACITY", "too many concurrent event streams")
        hdr_eid = request.headers.get("last-event-id")
        cursor: int | str = 0
        if hdr_eid is not None:
            cursor = hdr_eid.strip()
        elif last_event_id is not None:
            cursor = last_event_id
        gen = stream_project_events(
            project_id=pid,
            store=store,
            run_manager=run_manager,
            registry=stream_registry,
            last_event_id=cursor,
            heartbeat_s=config.heartbeat_interval_s,
            once=once,
        )
        return StreamingResponse(
            gen,
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/v1/projects/{project_id}/simulate", response_model=SimulateOut)
    def post_simulate(
        body: SimulateRequest,
        response: Response,
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
    ) -> SimulateOut:
        response.headers["Cache-Control"] = "no-store"
        pid = _pid(project_id)
        ws = store.resolve_dir(pid, must_exist=True)
        running = run_manager.is_running(pid)
        res = probe_point(
            ws,
            body.point,
            allow_out_of_bounds=body.allow_out_of_bounds,
            allow_build=not running,
            cargo_target_dir=config.cargo_target_dir,
        )
        return SimulateOut(
            ok=res["ok"],
            eval_status=res["eval_status"],
            incomplete_model=bool(res.get("incomplete_model", False)),
            incomplete_reason=str(res.get("incomplete_reason", "")),
            objectives=res["objectives"],
            constraints=res["constraints"],
            fidelity=res["fidelity"],
            badge=res["badge"],
            conditional_shbt=res["conditional_shbt"],
            out_of_bounds=res["out_of_bounds"],
            point=res["point"],
            display_symbols=res["display_symbols"],
            defaulted=res["defaulted"],
            elapsed_ms=res["elapsed_ms"],
            tokens=0,
        )

    # ============================================================================================= 22-23: planner
    @app.post("/api/v1/planner/plan", response_model=PlannerResponse)
    def post_planner_plan(request: Request, body: PlannerRequest) -> PlannerResponse:
        req_id = getattr(request.state, "request_id", "")
        resp = planner.plan(body, request_id=req_id)
        if body.tagged_project_id:
            try:
                store.append_chat(
                    body.tagged_project_id,
                    role="planner",
                    intent="ask" if resp.target_action == "ask" else "iterate",
                    text=resp.message_md,
                    cost_usd=resp.usage.cost_usd,
                )
            except Exception:
                pass
        return resp

    @app.get("/api/v1/planner/usage", response_model=PlannerUsage)
    def get_planner_usage() -> PlannerUsage:
        return planner.usage_today()

    # ============================================================================================= 24-25: exports
    @app.get("/api/v1/projects/{project_id}/export/bundle.zip")
    def get_export_bundle(
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        include_chat: bool = Query(False),
        include_reasoning: bool = Query(False),
    ) -> FileResponse:
        pid = _pid(project_id)
        ws = store.resolve_dir(pid, must_exist=True)
        if run_manager.is_running(pid):
            err = ArtifaxError("PROJECT_BUSY", "cannot export while project is running")
            err.busy_kind = "run"  # type: ignore[attr-defined]
            raise err
        store.acquire_export_lease(pid)
        try:
            zip_path = build_bundle(
                ws,
                pid,
                store,
                include_chat=include_chat,
                include_reasoning=include_reasoning,
            )
        except Exception:
            store.release_export_lease(pid)
            raise

        def _cleanup() -> None:
            _unlink_silent(zip_path)
            store.release_export_lease(pid)

        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename=f"{pid}-bundle.zip",
            background=BackgroundTask(_cleanup),
        )

    @app.get("/api/v1/projects/{project_id}/export/sim.zip")
    def get_export_sim(
        project_id: str = FPath(..., pattern=PROJECT_ID_RE),
        lang: Literal["rust", "python", "cpp20"] = Query("rust"),
        allow_unverified: bool = Query(False),
    ) -> FileResponse:
        pid = _pid(project_id)
        ws = store.resolve_dir(pid, must_exist=True)
        if run_manager.is_running(pid):
            err = ArtifaxError("PROJECT_BUSY", "cannot export simulator while project is running")
            err.busy_kind = "run"  # type: ignore[attr-defined]
            raise err
        store.acquire_export_lease(pid)
        try:
            zip_path = build_sim_archive(
                ws,
                pid,
                lang,
                store,
                allow_unverified=allow_unverified,
            )
        except Exception:
            store.release_export_lease(pid)
            raise

        def _cleanup() -> None:
            _unlink_silent(zip_path)
            store.release_export_lease(pid)

        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename=f"{pid}-sim-{lang}.zip",
            background=BackgroundTask(_cleanup),
        )

    # ============================================================================================= 26-28: trash
    @app.get("/api/v1/trash", response_model=TrashListOut)
    def get_trash() -> TrashListOut:
        return TrashListOut(items=store.list_trash())

    @app.post("/api/v1/trash/{name}/restore", response_model=TrashRestoreOut)
    def post_trash_restore(name: str) -> TrashRestoreOut:
        restored = store.restore_trash(name)
        return TrashRestoreOut(restored_project_id=restored)

    @app.post("/api/v1/trash/purge", response_model=TrashPurgeOut)
    def post_trash_purge(body: TrashPurgeRequest) -> TrashPurgeOut:
        purged, kept = store.purge_trash(confirm=body.confirm)
        return TrashPurgeOut(purged=purged, kept=kept)

    # ============================================================================================= 29-30: static SPA
    @app.get("/")
    def get_index() -> FileResponse:
        index_path = STATIC_DIR / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail={"code": "STATIC_NOT_FOUND", "message": "index.html missing", "retryable": False})
        return FileResponse(index_path, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})

    @app.get("/static/{asset_path:path}")
    def get_static_asset(asset_path: str) -> FileResponse:
        root = STATIC_DIR.resolve()
        parts = Path(asset_path).parts
        if not parts or any(p.startswith(".") or p in ("..", "") for p in parts):
            raise HTTPException(status_code=404, detail={"code": "STATIC_NOT_FOUND", "message": "asset not found", "retryable": False})
        target = (root / asset_path).resolve()
        if not target.is_relative_to(root) or not target.is_file() or target.is_symlink():
            raise HTTPException(status_code=404, detail={"code": "STATIC_NOT_FOUND", "message": "asset not found", "retryable": False})
        media_type, _ = mimetypes.guess_type(str(target))
        cache_hdr = "public, max-age=3600" if asset_path.startswith("vendor/") else "no-cache"
        return FileResponse(target, media_type=media_type or "application/octet-stream", headers={"Cache-Control": cache_hdr})

    return app
