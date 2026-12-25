"""HTTP API and the built-in web UI."""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi import Path as PathParam
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .catalogue import CatalogueEntry
from .config import Name
from .contract import DENIED, Refusal
from .drawings import DrawingError, VisionNotConfigured, read_catalogue_drawing
from .formulas import ENTERPRISE, FormulaError, FormulaSpec
from .harness import Harness, User, load_config
from .kernels import KernelError
from .knowledge import KERNEL_LAYERS, export
from .people import PeopleError
from .types import NotAllowedError, PolicyError, ProviderError, whole_text

UI = Path(__file__).parent / "ui" / "index.html"
ADMIN_UI = UI.with_name("admin.html")
log = logging.getLogger("kharness.api")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_INLINE = re.compile(r"<(script|style)>(.*?)</\1>", re.S)
MAX_DELIVERY_BYTES = 4 * 1024 * 1024  # one webhook delivery; attachments are fetched, never delivered
HSTS = "max-age=31536000; includeSubDomains"


def content_security_policy(html: str) -> str:
    """A strict CSP for the page: only its own inline <script> and <style> blocks run, by their sha256 hashes.

    Inline event handlers and style attributes are never allowed, nor any other origin; the page may only call
    this server's API, and may not be framed.
    """
    hashes: dict[str, list[str]] = {"script": [], "style": []}
    for tag, body in _INLINE.findall(html):
        digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
        hashes[tag].append(f"'sha256-{digest}'")
    script = " ".join(hashes["script"]) or "'none'"
    style = " ".join(hashes["style"]) or "'none'"
    return (
        f"default-src 'none'; script-src {script}; style-src {style}; connect-src 'self'; img-src 'self' data:; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )


def security_headers(request: Request, csp: str) -> dict[str, str]:
    """The headers every response carries; HSTS only when the request reached us over HTTPS (or via a TLS proxy)."""
    headers = {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if request.url.scheme == "https" or forwarded == "https":
        headers["Strict-Transport-Security"] = HSTS
    return headers


CONVERSATION_ID = {"min_length": 1, "max_length": 64, "pattern": r"^[A-Za-z0-9._-]+$"}


class Body(BaseModel):
    """What a request says, with every text in it fit to be stored and sent back."""

    @model_validator(mode="before")
    @classmethod
    def _whole(cls, data: Any) -> Any:
        return whole_text(data)


class AskBody(Body):
    question: str
    conversation_id: Annotated[str, Field(**CONVERSATION_ID)] = "default"


class DrawingBody(Body):
    file: Annotated[str, Field(min_length=1, max_length=1024)]
    page: Annotated[int, Field(ge=1)]
    zone: Annotated[list[float], Field(min_length=4, max_length=4)]
    name: Annotated[str, Field(min_length=1, max_length=200)]


class FileAccessBody(Body):
    """The whole new access of an uploaded file: `share_groups` replaces the groups it was shared with."""

    data_class: str
    share_groups: list[Annotated[str, Field(min_length=1, max_length=64)]]


@contextmanager
def file_errors() -> Iterator[None]:
    """Map what a change to a file may raise to an HTTP status."""
    try:
        yield
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except NotAllowedError as exc:
        raise HTTPException(403, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


class NewUserBody(Body):
    model_config = ConfigDict(extra="forbid")
    id: Name
    name: Annotated[str, Field(max_length=200)] = ""
    groups: list[Name] = Field(default_factory=list)
    admin: bool = False
    expires: str | None = None  # when the first token stops working (ISO 8601 with an offset)


class UserChangeBody(Body):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(max_length=200)] | None = None
    groups: list[Name] | None = None
    admin: bool | None = None
    disabled: bool | None = None


class TokenBody(Body):
    model_config = ConfigDict(extra="forbid")
    expires: str | None = None


class DecisionBody(Body):
    """The user's own answer to an action that waits for them."""

    model_config = ConfigDict(extra="forbid")
    approve: bool
    # made on the user's own device (kharness/egress.py, device_proof), where the policy asks for one
    device_proof: Annotated[str, Field(max_length=128)] | None = None


class ReviewBody(Body):
    formula: str
    approved: bool


class RateLimiter:
    """Sliding one-minute window per user."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic):
        self.per_minute = per_minute
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> float | None:
        """None when allowed (and counted); otherwise seconds until the next request is allowed."""
        now = self.clock()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and now - q[0] >= 60:
                q.popleft()
            if len(q) >= self.per_minute:
                return max(0.0, 60 - (now - q[0]))
            q.append(now)
            return None


class ReadableJSON(JSONResponse):
    """JSON that can always be sent, also when a text saved by an earlier release holds half of a character."""

    def render(self, content: Any) -> bytes:
        return super().render(whole_text(content))


def create_app(harness: Harness, limiter: RateLimiter | None = None) -> FastAPI:
    @asynccontextmanager
    async def running(_: FastAPI) -> AsyncIterator[None]:
        harness.scheduler.start()
        try:
            yield
        finally:
            await run_in_threadpool(harness.scheduler.stop)

    app = FastAPI(title="Universal Kernel Harness", lifespan=running, default_response_class=ReadableJSON)
    limiter = limiter or RateLimiter(harness.limits.rate_limit_per_minute)
    csp = content_security_policy(UI.read_text(encoding="utf-8"))
    admin_csp = content_security_policy(ADMIN_UI.read_text(encoding="utf-8"))

    @app.middleware("http")
    async def access_log(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        rid = request.headers.get("x-request-id", "")
        rid = rid if _REQUEST_ID.match(rid) else uuid.uuid4().hex[:16]
        request.state.request_id = rid
        request.state.user_id = None
        started = time.perf_counter()
        error = None
        try:
            response = await call_next(request)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            log.exception("unhandled error", extra={"request_id": rid, "route": request.url.path})
            response = JSONResponse({"detail": "internal error", "request_id": rid}, status_code=500)
        route = request.scope.get("route")
        fields: dict[str, Any] = {
            "request_id": rid,
            "user": request.state.user_id,
            "method": request.method,
            "route": getattr(route, "path", request.url.path),
            "status": response.status_code,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        if error:
            fields["error"] = error
        level = logging.ERROR if error or response.status_code == 500 else logging.INFO
        if level == logging.INFO and response.status_code >= 500:
            level = logging.WARNING  # 502/503: a provider or readiness problem, not a crash
        log.log(level, "request", extra=fields)
        response.headers["X-Request-ID"] = rid
        response.headers.update(security_headers(request, admin_csp if request.url.path == "/admin" else csp))
        return response

    def user(request: Request, authorization: str = Header(default="")) -> User:
        token = authorization.removeprefix("Bearer ").strip()
        u = harness.authenticate(token) if token else None
        if not u:
            raise HTTPException(401, "sign in with a valid token")
        request.state.user_id = u.id
        return u

    def admin(u: User = Depends(user)) -> User:
        if not u.admin:
            raise HTTPException(403, "admins only")
        return u

    def rate_limited(u: User = Depends(user)) -> User:
        wait = limiter.check(u.id)
        if wait is not None:
            raise HTTPException(
                429,
                f"more than {limiter.per_minute} requests a minute; try again shortly",
                headers={"Retry-After": str(int(wait) + 1)},
            )
        return u

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(UI)

    @app.get("/admin")
    def admin_page() -> FileResponse:
        """The admin's page. It holds no data: every call it makes needs an admin's token."""
        return FileResponse(ADMIN_UI)

    def signed_in(authorization: str = Header(default="")) -> User | None:
        """The caller when a valid token came with the request, else None (no error: the route is public)."""
        token = authorization.removeprefix("Bearer ").strip()
        return harness.authenticate(token) if token else None

    @app.get("/api/health")
    def health(u: User | None = Depends(signed_in)) -> dict:
        """Liveness: the process is up and serving. Whether it can answer is /api/ready.

        Without a valid token it says only that; the models, providers and file count need a signed-in caller.
        """
        ready, _ = harness.ready()
        body: dict[str, Any] = {"ok": True, "ready": ready}
        if u is not None:
            v = harness.versions()
            body |= {
                "files": len(harness.catalogue.entries),
                "models": v["roles"],
                "providers_ready": v["providers_ready"],
            }
        return body

    @app.get("/api/ready")
    def ready(u: User | None = Depends(signed_in)) -> JSONResponse:
        """Readiness: 200 only when at least one approved orchestrator model can be called now.

        The reason and the provider list go only to a signed-in caller; a load balancer needs just the status.
        """
        ok, detail = harness.ready()
        body: dict[str, Any] = {"ready": ok}
        if u is not None:
            body |= {"detail": detail, "providers_ready": harness.versions()["providers_ready"]}
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.get("/api/me")
    def me(u: User = Depends(user)) -> dict:
        return {
            "id": u.id,
            "name": u.name,
            "groups": sorted(u.groups),
            "admin": u.admin,
            "enterprise": harness.settings.enterprise_name,
        }

    @app.get("/api/files")
    def files(u: User = Depends(user)) -> list[dict]:
        ids = harness.catalogue.permitted(u.id, u.groups, u.admin)
        out = []
        for entry in harness.catalogue.entries_for(ids):
            mine = harness.may_change(u, entry)
            e = asdict(entry) | {"version": entry.version[:12], "can_change": mine}
            e.pop("readers")
            if mine:  # who a file is shared with is shown only to those who may change it
                e["share_groups"] = [r.removeprefix("group:") for r in entry.readers if r.startswith("group:")]
            out.append(e)
        return out

    def read_capped(file: UploadFile) -> bytes:
        cap = harness.limits.max_upload_bytes
        data = file.file.read(cap + 1)
        if len(data) > cap:
            raise HTTPException(413, f"file is larger than {cap} bytes")
        return data

    def stored(result: tuple[CatalogueEntry | None, str | None]) -> dict:
        entry, failure = result
        if entry is None:
            raise HTTPException(422, failure or "file could not be ingested")
        return {
            "file_id": entry.file_id,
            "path": entry.path,
            "sheets": entry.sheets,
            "summary": entry.summary[:300],
            "warnings": entry.warnings,
        }

    # plain functions, so reading a large file runs on a worker thread and the server keeps answering others
    @app.post("/api/files")
    def upload(
        file: Annotated[UploadFile, File()],
        data_class: Annotated[str, Form()] = "internal",
        share_groups: Annotated[str, Form()] = "",
        u: User = Depends(rate_limited),
    ) -> dict:
        data = read_capped(file)
        groups = [g.strip() for g in share_groups.split(",") if g.strip()]
        try:
            return stored(harness.upload(u, file.filename or "", data, groups, data_class))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.put("/api/files/{file_id}")
    def replace_file(file_id: str, file: Annotated[UploadFile, File()], u: User = Depends(rate_limited)) -> dict:
        """New content for an uploaded file; its name, sharing and data class stay."""
        with file_errors():
            return stored(harness.replace_file(u, file_id, read_capped(file)))

    @app.patch("/api/files/{file_id}")
    def change_file_access(file_id: str, body: FileAccessBody, u: User = Depends(user)) -> dict:
        with file_errors():
            e = harness.set_file_access(u, file_id, body.share_groups, body.data_class)
        return {"file_id": e.file_id, "path": e.path, "data_class": e.data_class, "share_groups": body.share_groups}

    @app.delete("/api/files/{file_id}")
    def delete_file(file_id: str, u: User = Depends(user)) -> dict:
        with file_errors():
            e = harness.delete_file(u, file_id)
        return {"deleted": e.path}

    @app.get("/api/kernels")
    def kernels(u: User = Depends(user)) -> dict:
        visible = [
            {
                "name": k.name,
                "layer": k.layer,
                "kind": k.kind,
                "version": k.version,
                "purpose": k.purpose,
                "source": k.source,
                "uses": k.uses,
                "status": "approved",
            }
            for k in harness.kernels.visible(u.id)
        ]
        drafts = [
            {
                "name": k.name,
                "layer": k.layer,
                "kind": k.kind,
                "version": k.version,
                "purpose": k.purpose,
                "steps": k.steps,
                "status": k.status,
                "note": k.flag_note,
            }
            for k in harness.kernels.all()
            if k.layer == "user" and k.owner == u.id and k.status in ("draft", "flagged")
        ]
        return {
            "kernels": visible,
            "drafts": drafts,
            "merge_candidates": harness.kernels.merge_candidates(u.id),
            "retire_candidates": [k.name for k in harness.kernels.retirement_candidates(u.id, 90)],
        }

    @app.post("/api/kernels/{name}/approve")
    def approve_kernel(name: str, u: User = Depends(user)) -> dict:
        try:
            k = harness.approve_kernel(u, name)
        except KernelError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"name": k.name, "version": k.version, "approval_hash": k.approval_hash}

    @app.post("/api/kernels/{name}/retire")
    def retire_kernel(name: str, u: User = Depends(user)) -> dict:
        try:
            k = harness.retire_kernel(u, name)
        except KernelError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"name": k.name, "status": k.status}

    @app.get("/api/formulas")
    def formulas(u: User = Depends(user)) -> dict:
        drafts = [
            {"draft_id": d, "name": f.qualified, "quantity": f.quantity, "unit": f.unit, "expression": f.expression}
            for d, (owner, f) in harness.drafts.items()
            if owner == u.id
        ]
        return {"formulas": harness.registry.index(u.id), "drafts": drafts}

    @app.post("/api/formulas/drafts/{draft_id}/approve")
    def approve_formula(draft_id: str, u: User = Depends(user)) -> dict:
        try:
            f = harness.approve_formula_draft(u, draft_id)
        except KeyError:
            raise HTTPException(404, "no such draft") from None
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except (FormulaError, ValueError, TypeError) as exc:
            raise HTTPException(400, f"draft cannot be saved: {exc}") from None
        return {"name": f.qualified, "status": f.status, "version": f.version, "review_note": f.review_note}

    @app.post("/api/formulas/review")
    def review(body: ReviewBody, u: User = Depends(admin)) -> dict:
        try:
            f = harness.review_formula(u, body.formula, body.approved)
        except FormulaError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"name": f.qualified, "status": f.status}

    @app.post("/api/admin/formulas")
    def publish_formula(body: FormulaSpec, u: User = Depends(admin)) -> dict:
        """Publish or change an enterprise formula. Kernels whose worked examples then fail lose approval."""
        try:
            f, flagged = harness.publish_enterprise_formula(u, body.build(ENTERPRISE, u.id))
        except FormulaError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"name": f.qualified, "version": f.version, "status": f.status, "kernels_flagged": flagged}

    @app.get("/api/admin/knowledge")
    def knowledge_list(u: User = Depends(admin)) -> dict:
        """Every enterprise formula, and every domain and enterprise kernel, in full and in any status."""
        return {
            "formulas": [f.to_dict() for f in harness.registry.enterprise()],
            "kernels": [k.to_dict() | {"kind": k.kind} for k in harness.kernels.all() if k.layer in KERNEL_LAYERS],
        }

    @app.get("/api/admin/knowledge/export")
    def knowledge_export(u: User = Depends(admin)) -> JSONResponse:
        """What is published now, as one file that `POST /api/admin/knowledge` takes."""
        name = 'attachment; filename="formulas-and-kernels.json"'
        return JSONResponse(export(harness.registry, harness.kernels), headers={"Content-Disposition": name})

    @app.post("/api/admin/knowledge")
    def load_knowledge(
        files: Annotated[list[UploadFile], File()],
        publish: Annotated[bool, Form()] = False,
        u: User = Depends(admin),
    ) -> dict:
        """Check files of formulas and kernels; with `publish`, put them in use when nothing in them is wrong."""
        left = harness.limits.max_upload_bytes
        given = []
        for f in files:
            data = f.file.read(left + 1)
            left -= len(data)
            if left < 0:
                raise HTTPException(413, f"the files are larger than {harness.limits.max_upload_bytes} bytes together")
            given.append((f.filename or "file", data))
        return harness.load_knowledge(u, given, publish)

    @app.post("/api/admin/formulas/{name}/withdraw")
    def withdraw_formula(name: str, u: User = Depends(admin)) -> dict:
        try:
            return harness.withdraw_formula(u, name)
        except FormulaError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/admin/kernels/{layer}/{name}/withdraw")
    def withdraw_kernel(layer: str, name: str, u: User = Depends(admin)) -> dict:
        try:
            return harness.withdraw_kernel(u, layer, name)
        except KernelError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/ask")
    def ask(body: AskBody, u: User = Depends(rate_limited)) -> dict:
        if len(body.question) > harness.limits.max_question_chars:
            raise HTTPException(413, f"the question is longer than {harness.limits.max_question_chars} characters")
        try:
            r = harness.ask(u, body.question, body.conversation_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except PolicyError as exc:
            raise HTTPException(409, str(exc)) from None
        except ProviderError as exc:
            raise HTTPException(
                502, {"message": "every approved model failed; nothing was answered", "failures": exc.failures}
            ) from None
        return asdict(r)

    @app.get("/api/notebook")
    def notebook(
        conversation_id: Annotated[str, Query(**CONVERSATION_ID)] = "default", u: User = Depends(user)
    ) -> dict:
        """What the model's notebook holds for this user: the permanent notes and this chat's notes."""
        return {
            scope: [n.view() for n in harness.notes(u.id, conversation_id, (scope,))] for scope in ("permanent", "chat")
        }

    @app.get("/api/conversations")
    def conversations(u: User = Depends(user)) -> list[dict]:
        """The signed-in user's own chats, last used first."""
        return harness.conversations.listing(u.id)

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: Annotated[str, PathParam(**CONVERSATION_ID)], u: User = Depends(user)) -> dict:
        """One of the user's own chats, every turn as they saw it. An answer that rests on a file they may no longer
        read comes back as `"hidden": true` with its question only."""
        chat = harness.transcript(u, conversation_id)
        if chat is None:
            raise HTTPException(404, "no such chat")
        return chat

    @app.delete("/api/conversations/{conversation_id}")
    def end_conversation(
        conversation_id: Annotated[str, PathParam(**CONVERSATION_ID)], u: User = Depends(user)
    ) -> dict:
        """End a chat: its history and chat notes are dropped; the permanent notebook stays."""
        return {"ended": harness.end_conversation(u, conversation_id)}

    @app.get("/api/actions")
    def actions(u: User = Depends(user)) -> list[dict]:
        """The user's own outward actions and scheduled steps, newest first, each with what it would do or did."""
        return harness.actions_view(u)

    @app.post("/api/actions/{action_id}/decide")
    def decide(action_id: str, body: DecisionBody, u: User = Depends(rate_limited)) -> dict:
        """Approve or decline an action that waits. Approved, it is carried out now, or when it is due."""
        try:
            outcome = harness.egress.decide(u, action_id, body.approve, body.device_proof)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except Refusal as exc:
            raise HTTPException(403, {"status": exc.status, "message": exc.reason}) from None
        return {"approved": body.approve, "outcome": outcome.result() if outcome else None}

    @app.post("/api/actions/{action_id}/cancel")
    def cancel_action(action_id: str, u: User = Depends(user)) -> dict:
        try:
            return {"id": action_id, "state": harness.egress.cancel(u, action_id).state}
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None

    @contextmanager
    def webhook_errors() -> Iterator[None]:
        try:
            yield
        except Refusal as exc:  # no service connected, or a secret of it is missing: the log says which
            log.error("a messaging delivery could not be taken in", extra={"reason": exc.reason})
            raise HTTPException(503, exc.status) from None
        except PermissionError as exc:
            log.warning("a messaging delivery was refused", extra={"reason": str(exc)})
            raise HTTPException(403, DENIED) from None
        except ValueError as exc:
            log.warning("a messaging delivery was malformed", extra={"reason": str(exc)})
            raise HTTPException(400, "malformed delivery") from None

    @app.get("/api/messaging/webhook")
    def webhook_check(request: Request) -> PlainTextResponse:
        """The messaging service asks whether this address is ours, with a word only it and the config know."""
        with webhook_errors():
            answer = harness.messaging_door().provider.handshake(dict(request.query_params))
        if answer is None:
            raise HTTPException(403, DENIED)
        return PlainTextResponse(answer)

    @app.post("/api/messaging/webhook")
    async def webhook(request: Request) -> dict:
        """One delivery of the messaging service: signed by it, or refused before it is read."""
        body = b""
        async for block in request.stream():
            body += block
            if len(body) > MAX_DELIVERY_BYTES:
                raise HTTPException(413, f"a delivery is larger than {MAX_DELIVERY_BYTES} bytes")
        with webhook_errors():
            return dict(await run_in_threadpool(harness.receive, dict(request.headers), body))

    @app.post("/api/drawings/read")
    def read_drawing(body: DrawingBody, u: User = Depends(rate_limited)) -> dict:
        """Read one zone of a PDF drawing with the declared vision model; numbers checked against its text layer."""
        try:
            x0, y0, x1, y1 = body.zone
            return read_catalogue_drawing(harness, u, body.file, body.page, (x0, y0, x1, y1), body.name)
        except VisionNotConfigured as exc:
            raise HTTPException(503, str(exc)) from None
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except DrawingError as exc:
            raise HTTPException(400, str(exc)) from None
        except PolicyError as exc:
            raise HTTPException(409, str(exc)) from None
        except ProviderError as exc:
            raise HTTPException(
                502, {"message": "every vision model failed; nothing was read", "failures": exc.failures}
            ) from None

    @app.get("/api/audit")
    def audit(u: User = Depends(user)) -> list[dict]:
        return harness.audit_view(u)

    @contextmanager
    def people_errors() -> Iterator[None]:
        try:
            yield
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except KeyError as exc:
            raise HTTPException(404, f"no such person or token: {exc.args[0]}") from None
        except PeopleError as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/admin/users")
    def users(_: User = Depends(admin)) -> list[dict]:
        return harness.people.view()

    @app.post("/api/admin/users")
    def add_user(body: NewUserBody, u: User = Depends(admin)) -> dict:
        """Add a person. The answer holds their first token, which is shown here once and cannot be read again."""
        with people_errors():
            token, token_id = harness.people.add(u, body.id, body.name, body.groups, body.admin, body.expires)
        return {"id": body.id, "token": token, "token_id": token_id}

    @app.patch("/api/admin/users/{person}")
    def change_user(person: str, body: UserChangeBody, u: User = Depends(admin)) -> dict:
        changes = body.model_dump(exclude_none=True)
        with people_errors():
            harness.people.change(u, person, **changes)
        return {"id": person, "changed": sorted(changes)}

    @app.post("/api/admin/users/{person}/tokens")
    def issue_token(person: str, body: TokenBody, u: User = Depends(admin)) -> dict:
        with people_errors():
            token, token_id = harness.people.issue_token(u, person, body.expires)
        return {"id": person, "token": token, "token_id": token_id}

    @app.delete("/api/admin/users/{person}/tokens/{token_id}")
    def revoke_token(person: str, token_id: str, u: User = Depends(admin)) -> dict:
        with people_errors():
            harness.people.revoke_token(u, person, token_id)
        return {"id": person, "revoked": token_id}

    @app.get("/api/admin/status")
    def admin_status(u: User = Depends(admin)) -> dict:
        ok, n, msg = harness.audit.verify()
        pending = [f.to_dict() for f in harness.registry.all() if f.status == "pending_review"]
        flagged = [
            {"name": k.name, "layer": k.layer, "owner": k.owner, "note": k.flag_note}
            for k in harness.kernels.all()
            if k.status == "flagged"
        ]
        return {
            "audit": {
                "intact": ok,
                "entries": n,
                "message": msg,
                "recovery": harness.audit.recovery,
                **harness.audit.status(),
            },
            "parse_failures": harness.catalogue.failure_list(),
            "files_without_permission_rule": sorted(harness.catalogue.unmatched),
            "pending_formula_reviews": pending,
            "suspended_formulas": [
                {"name": f.qualified, "note": f.review_note} for f in harness.registry.all() if f.status == "suspended"
            ],
            "flagged_kernels": flagged,
            "calculators": harness.calculators.status(),
            "versions": harness.versions(),
        }

    return app


def app_from_env() -> FastAPI:
    return create_app(load_config(Path(os.environ.get("KHARNESS_CONFIG", "harness.json"))))
