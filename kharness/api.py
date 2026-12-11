"""HTTP API and the built-in web UI."""
from __future__ import annotations

import os
from dataclasses import asdict
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .formulas import FormulaError
from .harness import Harness, User, load_config
from .kernels import KernelError
from .types import PolicyError, ProviderError

UI = Path(__file__).parent / "ui" / "index.html"
MAX_UPLOAD = 50 * 1024 * 1024


class AskBody(BaseModel):
    question: str
    conversation_id: str = "default"


class ReviewBody(BaseModel):
    formula: str
    approved: bool


def create_app(harness: Harness) -> FastAPI:
    app = FastAPI(title="Universal Kernel Harness")

    def user(authorization: str = Header(default="")) -> User:
        token = authorization.removeprefix("Bearer ").strip()
        u = harness.authenticate(token) if token else None
        if not u:
            raise HTTPException(401, "sign in with a valid token")
        return u

    def admin(u: User = Depends(user)) -> User:
        if not u.admin:
            raise HTTPException(403, "admins only")
        return u

    @app.get("/")
    def index():
        return FileResponse(UI)

    @app.get("/api/health")
    def health():
        v = harness.versions()
        return {"ok": True, "files": len(harness.catalogue.entries), "models": v["roles"],
                "providers_ready": v["providers_ready"]}

    @app.get("/api/me")
    def me(u: User = Depends(user)):
        return {"id": u.id, "name": u.name, "groups": sorted(u.groups), "admin": u.admin,
                "enterprise": harness.settings.enterprise_name}

    @app.get("/api/files")
    def files(u: User = Depends(user)):
        ids = harness.catalogue.permitted(u.id, u.groups)
        out = [asdict(harness.catalogue.entries[i]) for i in ids]
        for e in out:
            e.pop("readers", None)
            e["version"] = e["version"][:12]
        return sorted(out, key=lambda e: e["path"])

    @app.post("/api/files")
    async def upload(file: UploadFile = File(...), data_class: str = Form("internal"), share_groups: str = Form(""),
                     u: User = Depends(user)):
        data = await file.read()
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "file is larger than 50 MB")
        groups = [g.strip() for g in share_groups.split(",") if g.strip()]
        try:
            entry, failure = harness.upload(u, file.filename or "", data, groups, data_class)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if entry is None:
            raise HTTPException(422, failure or "file could not be ingested")
        return {"file_id": entry.file_id, "path": entry.path, "sheets": entry.sheets, "summary": entry.summary[:300]}

    @app.get("/api/kernels")
    def kernels(u: User = Depends(user)):
        visible = [{"name": k.name, "layer": k.layer, "version": k.version, "purpose": k.purpose, "uses": k.uses,
                    "status": "approved"} for k in harness.kernels.visible(u.id)]
        drafts = [{"name": k.name, "layer": k.layer, "version": k.version, "purpose": k.purpose,
                   "steps": k.steps, "status": k.status, "note": k.flag_note}
                  for k in harness.kernels.all() if k.layer == "user" and k.owner == u.id and k.status in ("draft", "flagged")]
        return {"kernels": visible, "drafts": drafts,
                "merge_candidates": harness.kernels.merge_candidates(u.id),
                "retire_candidates": [k.name for k in harness.kernels.retirement_candidates(u.id, 90)]}

    @app.post("/api/kernels/{name}/approve")
    def approve_kernel(name: str, u: User = Depends(user)):
        try:
            k = harness.kernels.approve("user", name, u.id, u.id)
        except KernelError as exc:
            raise HTTPException(400, str(exc))
        harness.save_state()
        harness.audit.append("kernel_approved", {"user": u.id, "kernel": name, "version": k.version, "hash": k.approval_hash})
        return {"name": k.name, "version": k.version, "approval_hash": k.approval_hash}

    @app.post("/api/kernels/{name}/retire")
    def retire_kernel(name: str, u: User = Depends(user)):
        try:
            k = harness.kernels.retire(name, u.id)
        except KernelError as exc:
            raise HTTPException(400, str(exc))
        harness.save_state()
        harness.audit.append("kernel_retired", {"user": u.id, "kernel": name})
        return {"name": k.name, "status": k.status}

    @app.get("/api/formulas")
    def formulas(u: User = Depends(user)):
        drafts = [{"draft_id": d, "name": f.qualified, "quantity": f.quantity, "unit": f.unit, "expression": f.expression}
                  for d, (owner, f) in harness.drafts.items() if owner == u.id]
        return {"formulas": harness.registry.index(u.id), "drafts": drafts}

    @app.post("/api/formulas/drafts/{draft_id}/approve")
    def approve_formula(draft_id: str, u: User = Depends(user)):
        if draft_id not in harness.drafts:
            raise HTTPException(404, "no such draft")
        try:
            f = harness.approve_formula_draft(u, draft_id)
        except PermissionError as exc:
            raise HTTPException(403, str(exc))
        except FormulaError as exc:
            raise HTTPException(400, str(exc))
        return {"name": f.qualified, "status": f.status, "version": f.version, "review_note": f.review_note}

    @app.post("/api/formulas/review")
    def review(body: ReviewBody, u: User = Depends(admin)):
        try:
            f = harness.registry.clear_review(body.formula, body.approved, u.id)
        except FormulaError as exc:
            raise HTTPException(400, str(exc))
        harness.save_state()
        harness.audit.append("formula_reviewed", {"user": u.id, "formula": f.qualified, "status": f.status})
        return {"name": f.qualified, "status": f.status}

    @app.post("/api/ask")
    def ask(body: AskBody, u: User = Depends(user)):
        try:
            r = harness.ask(u, body.question, body.conversation_id)
        except PolicyError as exc:
            raise HTTPException(409, str(exc))
        except ProviderError as exc:
            raise HTTPException(502, str(exc))
        return asdict(r)

    @app.get("/api/audit")
    def audit(u: User = Depends(user)):
        return harness.audit.tail(30, None if u.admin else u.id)

    @app.get("/api/admin/status")
    def admin_status(u: User = Depends(admin)):
        ok, n, msg = harness.audit.verify()
        pending = [f.to_dict() for f in harness.registry.all() if f.status == "pending_review"]
        return {"audit": {"intact": ok, "entries": n, "message": msg}, "parse_failures": harness.catalogue.failures,
                "pending_formula_reviews": pending}

    return app


def app_from_env() -> FastAPI:
    return create_app(load_config(Path(os.environ.get("KHARNESS_CONFIG", "harness.json"))))
