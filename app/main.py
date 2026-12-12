from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import threading
import time
from typing import Optional

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from . import ai, auth, config, logs, nightly, tasks
from .dates import is_iso, normalize as normalize_date
from .db import STATUSES, Document, Job, NightlyRun, Persona, User, get_db, init_db, now
from . import dupes
from .docx_export import to_docx
from .pdf_export import to_pdf
from .scrape import (ScrapeError, check_easy_apply, easy_apply_value, fetch_job, html_to_text, link_key, looks_like_url,
                     normalize_url)

logs.setup()
log = logs.log
app = FastAPI(title="Job Hacker", docs_url="/api/docs", openapi_url="/api/openapi.json")
init_db()


@app.on_event("startup")
def _start_background():
    log.info("app started, version %s (data in %s)", config.APP_VERSION, config.DATA_DIR)
    nightly.start_scheduler()

OPEN_PATHS = {"/api/login", "/api/session", "/api/health", "/api/logout"}


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in OPEN_PATHS and not auth.is_authed(request):
        return JSONResponse({"detail": "Log in to continue."}, status_code=401)
    if not path.startswith("/api/"):
        resp = await call_next(request)
        if path.startswith("/assets/"):
            # check with the server before reusing a cached copy (a cheap 304 when nothing changed),
            # so an update never leaves the browser on old code
            resp.headers["Cache-Control"] = "no-cache"
        return resp
    ai.use_claude_model(request.headers.get("x-claude-model"))
    ai.use_local_model(request.headers.get("x-local-model"))
    t0 = time.monotonic()
    try:
        resp = await call_next(request)
    except Exception:
        log.exception("%s %s crashed", request.method, path)
        return JSONResponse({"detail": "Something went wrong. Details are in today's log file (Settings → Log files)."},
                            status_code=500)
    ms = int((time.monotonic() - t0) * 1000)
    # Changes, errors and slow calls are worth a line; routine reads aren't.
    if request.method != "GET" or resp.status_code >= 400 or ms > 5000:
        log.info("%s %s -> %s (%d ms)", request.method, path, resp.status_code, ms)
    return resp


# ---------- helpers ----------

def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """Active profile: cookie for the browser, X-User header (name or id) for automations."""
    want = request.headers.get("x-user") or request.cookies.get("jh_user")
    u = None
    if want:
        u = db.get(User, int(want)) if want.isdigit() else db.query(User).filter(User.name == want).first()
    return u or db.query(User).order_by(User.id).first()


def own_job(job_id: int, user: User, db: Session) -> Job:
    j = db.get(Job, job_id)
    if not j or j.user_id != user.id:
        raise HTTPException(404, "That job isn't in this profile.")
    return j


def find_dupe(db: Session, user: User, url: str, exclude_id: int | None = None) -> Job | None:
    """The saved job (archived ones included) with this link, or a link to the same posting
    written differently (http/https, www., trailing slash, another Indeed address)."""
    if not url:
        return None
    q = db.query(Job).filter(Job.user_id == user.id, Job.url == url)
    if exclude_id:
        q = q.filter(Job.id != exclude_id)
    hit = q.first()
    if hit:
        return hit
    key = link_key(url)
    for jid, ju in db.query(Job.id, Job.url).filter(Job.user_id == user.id, Job.url.isnot(None)):
        if jid != exclude_id and link_key(ju) == key:
            return db.get(Job, jid)
    return None


def link_index(db: Session, user: User) -> dict[str, int]:
    """link_key -> job id for every saved job with a link, archived ones included."""
    out: dict[str, int] = {}
    for jid, ju in db.query(Job.id, Job.url).filter(Job.user_id == user.id, Job.url.isnot(None)).order_by(Job.id):
        out.setdefault(link_key(ju), jid)
    return out


def default_persona(db: Session, user: User, persona_id: int | None = None) -> Persona | None:
    q = db.query(Persona).filter(Persona.user_id == user.id)
    if persona_id:
        p = q.filter(Persona.id == persona_id).first()
        if p:
            return p
    return q.filter(Persona.is_default.is_(True)).first() or q.order_by(Persona.id).first()


def iso(d: dt.datetime | None) -> str | None:
    return d.isoformat() + "Z" if d else None


def job_out(j: Job, full: bool = True) -> dict:
    d = {
        "id": j.id, "url": j.url, "title": j.title, "company": j.company, "location": j.location,
        "salary": j.salary, "employment_type": j.employment_type, "posted_date": j.posted_date,
        "source": j.source, "status": j.status, "tags": j.tags, "fit_score": j.fit_score,
        "referred_by": j.referred_by or "", "easy_apply": j.easy_apply,
        "queued": bool(j.queued), "reposted_at": iso(j.reposted_at), "first_posted": j.first_posted or "",
        "archived_at": iso(j.archived_at),
        "applied_at": iso(j.applied_at), "created_at": iso(j.created_at), "updated_at": iso(j.updated_at),
        "has_description": bool(j.description and j.description.strip()),
    }
    if full:
        d.update(
            description=j.description, notes=j.notes,
            fit=json.loads(j.fit_json) if j.fit_json else None,
            documents=[doc_out(x) for x in j.documents],
        )
    return d


def doc_out(d: Document) -> dict:
    return {"id": d.id, "job_id": d.job_id, "kind": d.kind, "content": d.content,
            "persona_name": d.persona_name, "engine": d.engine or "", "nightly": bool(d.nightly),
            "created_at": iso(d.created_at)}


def persona_out(p: Persona) -> dict:
    return {"id": p.id, "name": p.name, "resume_text": p.resume_text, "is_default": p.is_default}


# ---------- schemas ----------

class LoginIn(BaseModel):
    password: str


class JobIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    url: Optional[str] = ""
    company: str = ""
    location: str = ""
    salary: str = ""
    employment_type: str = ""
    posted_date: str = ""
    description: str = ""
    source: str = "manual"
    status: str = "saved"
    tags: str = ""
    notes: str = ""
    referred_by: str = Field(default="", max_length=200)
    easy_apply: Optional[bool] = None
    apply_type: str = ""  # for automations: "EASY_APPLY" / "easyApply" / "offsite", as scrapers send it


class JobPatch(BaseModel):
    title: Optional[str] = None
    url: Optional[str] = None
    company: Optional[str] = None
    location: Optional[str] = None
    salary: Optional[str] = None
    employment_type: Optional[str] = None
    posted_date: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    tags: Optional[str] = None
    notes: Optional[str] = None
    referred_by: Optional[str] = Field(default=None, max_length=200)
    queued: Optional[bool] = None
    archived: Optional[bool] = None


class ExportIn(BaseModel):
    job_ids: list[int]
    format: str = "xlsx"  # xlsx | csv
    base_url: str = ""  # where the app is opened, for links back to each job


class StageIn(BaseModel):
    job_ids: list[int]
    status: str


class ArchiveIn(BaseModel):
    job_ids: list[int]
    archived: bool = True


class QueueIn(BaseModel):
    job_ids: list[int]
    queued: bool = True


class UrlIn(BaseModel):
    url: str
    engine: Optional[str] = None  # claude | local | None (default)


class TextIn(BaseModel):
    text: str
    url: Optional[str] = ""
    engine: Optional[str] = None


class GenIn(BaseModel):
    kind: str  # resume | cover_letter
    persona_id: Optional[int] = None
    instructions: str = ""
    engine: Optional[str] = None
    background: bool = False  # make it on the server and return straight away (see GET /api/tasks)


class EngineIn(BaseModel):
    engine: Optional[str] = None
    background: bool = False  # check on the server and return straight away (see GET /api/tasks)


class NightlyIn(BaseModel):
    enabled: Optional[bool] = None
    run_time: Optional[str] = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    engine: Optional[str] = None
    do_resume: Optional[bool] = None
    do_fit: Optional[bool] = None
    do_cover: Optional[bool] = None
    fit_new: Optional[bool] = None
    max_jobs: Optional[int] = Field(default=None, ge=1, le=2000)
    stop_at: Optional[str] = Field(default=None, pattern=r"^(([01]\d|2[0-3]):[0-5]\d)?$")
    claude_model: Optional[str] = None
    local_model: Optional[str] = Field(default=None, max_length=200)


class DocPatch(BaseModel):
    content: str


class PersonaIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    resume_text: str = ""


class PersonaPatch(BaseModel):
    name: Optional[str] = None
    resume_text: Optional[str] = None


class UserIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class UserPatch(BaseModel):
    name: Optional[str] = None
    preferences: Optional[str] = None


# ---------- session ----------

@app.get("/api/health")
def health():
    return {"ok": True}


class LocalModelIn(BaseModel):
    url: str = ""
    model: str = ""
    kind: str = ""  # ollama | openai


def _local_model_out(url: str | None = None, kind: str | None = None) -> dict:
    """The local model's settings, what Ollama at that address has installed, and whether it works."""
    use = (url or ai.ollama_url()).strip().rstrip("/")
    kind = kind if kind in ai.LOCAL_KINDS else ai.local_kind()
    out = {"url": ai.ollama_url(), "model": ai.ollama_model(), "default_url": config.OLLAMA_URL,
           "default_model": config.OLLAMA_MODEL, "checked_url": use, "models": [], "error": "",
           "kind": ai.local_kind(), "checked_kind": kind, "recommended": config.RECOMMENDED_LOCAL_MODELS}
    if not use:
        out["error"] = "No address set."
        return out
    try:
        out["models"] = ai.ollama_models(use, kind)
    except Exception as e:
        out["error"] = f"Couldn't reach {'Ollama' if kind == 'ollama' else 'a local AI server'} at {use} ({e.__class__.__name__})."
    st = ai.local_status(force=True)
    out.update(ok=st["ok"], reason=st["reason"])
    return out


@app.get("/api/local-model")
def get_local_model(url: str = "", kind: str = ""):
    return _local_model_out(url or None, kind or None)


@app.put("/api/local-model")
def put_local_model(body: LocalModelIn):
    url = body.url.strip()
    if url and not re.match(r"^https?://", url, re.I):
        url = "http://" + url
    ai.save_local_settings(url, body.model, body.kind)
    log.info("local model set to %s at %s", ai.ollama_model(), ai.ollama_url() or "(none)")
    return _local_model_out()


@app.get("/api/session")
def session_info(request: Request, db: Session = Depends(get_db)):
    authed = auth.is_authed(request)
    out = {"auth_required": bool(config.APP_PASSWORD), "logged_in": authed, "ai_enabled": ai.enabled(),
           "version": config.APP_VERSION}
    if authed:
        out["engines"] = ai.engines()
        u = current_user(request, db)
        out["user"] = {"id": u.id, "name": u.name, "preferences": u.preferences}
        out["users"] = [{"id": x.id, "name": x.name} for x in db.query(User).order_by(User.id)]
        out["statuses"] = STATUSES
    return out


@app.post("/api/login")
def login(body: LoginIn, request: Request, response: Response):
    if not config.APP_PASSWORD:
        return {"ok": True}
    if not auth.check_password(body.password):
        raise HTTPException(401, "That password didn't match.")
    response.set_cookie(auth.COOKIE, auth.make_token(), max_age=config.SESSION_DAYS * 86400,
                        httponly=True, samesite="lax", secure=auth.cookie_secure(request))
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(auth.COOKIE)
    return {"ok": True}


# ---------- profiles ----------

@app.post("/api/users")
def create_user(body: UserIn, response: Response, db: Session = Depends(get_db)):
    name = body.name.strip()
    if db.query(User).filter(func.lower(User.name) == name.lower()).first():
        raise HTTPException(409, f"There's already a profile called {name}.")
    u = User(name=name)
    db.add(u)
    db.commit()
    response.set_cookie("jh_user", str(u.id), max_age=10 * 365 * 86400, samesite="lax")
    return {"id": u.id, "name": u.name}


@app.post("/api/users/{user_id}/select")
def select_user(user_id: int, response: Response, db: Session = Depends(get_db)):
    if not db.get(User, user_id):
        raise HTTPException(404, "Profile not found.")
    response.set_cookie("jh_user", str(user_id), max_age=10 * 365 * 86400, samesite="lax")
    return {"ok": True}


@app.patch("/api/me")
def update_me(body: UserPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if body.name is not None and body.name.strip():
        clash = db.query(User).filter(func.lower(User.name) == body.name.strip().lower(), User.id != user.id).first()
        if clash:
            raise HTTPException(409, "Another profile already uses that name.")
        user.name = body.name.strip()
    if body.preferences is not None:
        user.preferences = body.preferences
    db.commit()
    return {"id": user.id, "name": user.name, "preferences": user.preferences}


@app.delete("/api/users/{user_id}")
def delete_user(user_id: int, response: Response, db: Session = Depends(get_db)):
    if db.query(User).count() <= 1:
        raise HTTPException(400, "You need at least one profile.")
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(404, "Profile not found.")
    db.delete(u)
    db.commit()
    response.delete_cookie("jh_user")
    return {"ok": True}


# ---------- personas (base resumes) ----------

@app.get("/api/personas")
def list_personas(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return [persona_out(p) for p in db.query(Persona).filter(Persona.user_id == user.id).order_by(Persona.id)]


@app.post("/api/personas")
def create_persona(body: PersonaIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    first = not db.query(Persona).filter(Persona.user_id == user.id).first()
    p = Persona(user_id=user.id, name=body.name.strip(), resume_text=body.resume_text, is_default=first)
    db.add(p)
    db.commit()
    return persona_out(p)


def _own_persona(pid: int, user: User, db: Session) -> Persona:
    p = db.get(Persona, pid)
    if not p or p.user_id != user.id:
        raise HTTPException(404, "Resume not found.")
    return p


@app.patch("/api/personas/{pid}")
def update_persona(pid: int, body: PersonaPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _own_persona(pid, user, db)
    if body.name is not None and body.name.strip():
        p.name = body.name.strip()
    if body.resume_text is not None:
        p.resume_text = body.resume_text
    db.commit()
    return persona_out(p)


@app.post("/api/personas/{pid}/default")
def make_default(pid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _own_persona(pid, user, db)
    db.query(Persona).filter(Persona.user_id == user.id).update({Persona.is_default: False})
    p.is_default = True
    db.commit()
    return persona_out(p)


@app.delete("/api/personas/{pid}")
def delete_persona(pid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _own_persona(pid, user, db)
    was_default = p.is_default
    db.delete(p)
    db.commit()
    if was_default:
        nxt = db.query(Persona).filter(Persona.user_id == user.id).order_by(Persona.id).first()
        if nxt:
            nxt.is_default = True
            db.commit()
    return {"ok": True}


# ---------- capture ----------

@app.post("/api/extract/url")
def extract_url(body: UrlIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    url = normalize_url(body.url)
    if not url:
        raise HTTPException(400, "Paste a link to a job posting.")
    dupe = find_dupe(db, user, url)
    if dupe:
        log.info("read link %s: already saved as job %s (%s, %s)", url, dupe.id, logs.short(dupe.title), dupe.status)
        return {"existing_id": dupe.id, "title": dupe.title, "company": dupe.company}
    try:
        draft, method = fetch_job(body.url, engine=_engine_or_none(body.engine), allow_ai=body.engine != "none")
    except ScrapeError as e:
        log.info("read link %s: failed: %s", body.url, e)
        return JSONResponse({"needs_manual": True, "reason": str(e), "url": url}, status_code=422)
    draft = _clean_draft(draft)
    log.info("read link %s: found with %s: %s", url, method, logs.short(draft.get("title")))
    draft["url"] = url
    return {"draft": draft, "method": method}


@app.post("/api/extract/text")
def extract_text(body: TextIn):
    text = body.text.strip()
    if len(text) < 40:
        raise HTTPException(400, "Paste the whole job post, including the description.")
    url = normalize_url(body.url or "")
    if body.engine == "none":
        fallback_reason = "AI wasn't used, so only the description was filled in."
    elif ai.enabled():
        try:
            eng = ai.resolve(body.engine)
            d = ai.extract_job(text[:30000], engine=eng)
            d["url"] = url
            return {"draft": d, "method": "AI", "engine": ai.label(eng)}
        except ai.AIError as e:
            fallback_reason = str(e)
            log.warning("read pasted text: AI failed: %s", e)
    else:
        fallback_reason = "AI is off, so only the description was filled in."
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return {
        "draft": {"title": lines[0][:200] if lines else "", "company": "", "location": "", "salary": "",
                  "employment_type": "", "posted_date": "", "description": text, "url": url},
        "method": "basic", "note": fallback_reason,
    }


# ---------- jobs ----------

@app.get("/api/jobs")
def list_jobs(user: User = Depends(current_user), db: Session = Depends(get_db)):
    jobs = db.query(Job).filter(Job.user_id == user.id).order_by(Job.updated_at.desc()).all()
    with_resume = {r[0] for r in db.query(Document.job_id).join(Job)
                   .filter(Job.user_id == user.id, Document.kind == "resume").distinct()}
    return [{**job_out(j, full=False), "has_resume": j.id in with_resume} for j in jobs]


@app.post("/api/jobs")
def create_job(body: JobIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Also the endpoint for n8n / Shortcuts (send X-API-Key). If a job with the
    same link exists, empty fields on it are filled in and it's returned with 200."""
    if looks_like_url(body.title):
        raise HTTPException(422, DEAD_LINK)
    url = normalize_url(body.url or "")
    data = body.model_dump()
    apply_type = data.pop("apply_type", "")
    if data.get("easy_apply") is None:
        data["easy_apply"] = easy_apply_value(apply_type)
    data["url"] = url or None
    if looks_like_url(data.get("company")):
        data["company"] = ""
    if data["status"] not in STATUSES:
        data["status"] = "saved"
    dupe = find_dupe(db, user, url)
    if dupe:
        changed = False
        for k in ("company", "location", "salary", "employment_type", "posted_date", "description", "referred_by"):
            if data.get(k) and not getattr(dupe, k):
                setattr(dupe, k, data[k])
                changed = True
        if data.get("easy_apply") is not None and dupe.easy_apply is None:
            dupe.easy_apply = data["easy_apply"]
            changed = True
        if changed:
            db.commit()
        return JSONResponse({**job_out(dupe), "duplicate": True}, status_code=200)
    j = Job(user_id=user.id, **data)
    if j.status in ("applied", "interviewing", "offer"):
        j.applied_at = now()
    db.add(j)
    db.commit()
    db.refresh(j)
    return JSONResponse(job_out(j), status_code=201)


DETAIL_FIELDS = ("company", "location", "salary", "employment_type", "posted_date", "description")
# Title for a job imported with only a link; filling it in replaces it with the real title.
PENDING_TITLE = "(title not read yet)"
DEAD_LINK = "The title is just a link, which usually means the job was taken down. Not saved."


def _clean_draft(d: dict) -> dict:
    """Drop link-shaped values a scraper or the AI picked up as title/company."""
    for k in ("title", "company"):
        if looks_like_url(d.get(k)):
            d[k] = ""
    return d


@app.post("/api/jobs/from-url")
def job_from_url(body: UrlIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Read a link and save it in one step (used by bulk add). Always 200 so a
    batch can carry on: check "status" — added | duplicate | failed."""
    url = normalize_url(body.url)
    if not url:
        return {"status": "failed", "reason": "That isn't a link.", "url": body.url}
    dupe = find_dupe(db, user, url)
    if dupe:
        log.info("bulk link %s: already saved as job %s (%s, %s)", url, dupe.id, logs.short(dupe.title), dupe.status)
        return {"status": "duplicate", "url": url, "job": job_out(dupe, full=False)}
    try:
        draft, method = fetch_job(body.url, engine=_engine_or_none(body.engine), allow_ai=body.engine != "none")
    except ScrapeError as e:
        log.info("bulk link %s: failed: %s", body.url, e)
        return {"status": "failed", "reason": str(e), "url": url}
    draft = _clean_draft(draft)
    if not draft.get("title"):
        log.info("bulk link %s: no title on the page", url)
        return {"status": "failed", "reason": "No job title on that page. The job has probably been taken down.", "url": url}
    j = Job(user_id=user.id, url=url, source="bulk", title=draft["title"][:300], easy_apply=draft.get("easy_apply"),
            **{k: draft.get(k) or "" for k in DETAIL_FIELDS})
    db.add(j)
    db.commit()
    db.refresh(j)
    log.info("bulk link %s: saved as job %s with %s: %s", url, j.id, method, logs.short(j.title))
    return {"status": "added", "url": url, "method": method, "job": job_out(j, full=False)}


def refill(db: Session, j: Job, want: str | None) -> dict:
    """Re-read a saved job's link and fill only the fields that are empty. Never overwrites
    anything already there. want = engine name, or "none" for no AI even as a last resort.
    Returns status updated | unchanged | failed (used by the one-job endpoint and the background batch)."""
    if not j.url:
        return {"status": "failed", "reason": "This job has no link to read."}
    try:
        draft, method = fetch_job(j.url, engine=_engine_or_none(want), allow_ai=want != "none")
    except ScrapeError as e:
        log.info("fill in job %s (%s): failed%s: %s", j.id, j.url, " (AI not allowed)" if want == "none" else "", e)
        return {"status": "failed", "reason": str(e), "ai_allowed": want != "none"}
    draft = _clean_draft(draft)
    filled = [k for k in DETAIL_FIELDS if draft.get(k) and not (getattr(j, k) or "").strip()]
    if j.title == PENDING_TITLE and draft.get("title"):
        filled.insert(0, "title")
        draft["title"] = draft["title"][:300]
    for k in filled:
        setattr(j, k, draft[k])
    if draft.get("easy_apply") is not None and j.easy_apply != draft["easy_apply"]:
        j.easy_apply = draft["easy_apply"]
        filled.append("easy apply")
    log.info("fill in job %s (%s) with %s: %s", j.id, j.url, method, ", ".join(filled) if filled else "nothing new found")
    if filled:
        db.commit()
        db.refresh(j)
    return {"status": "updated" if filled else "unchanged", "filled": filled, "method": method,
            "job": job_out(j, full=False)}


@app.post("/api/jobs/{job_id}/refresh")
def refresh_job(job_id: int, body: Optional[EngineIn] = None, user: User = Depends(current_user),
                db: Session = Depends(get_db)):
    """Fill a saved job's empty fields from its link. Always 200: status updated | unchanged | failed."""
    j = own_job(job_id, user, db)
    return refill(db, j, body.engine if body else None)


class FillIn(BaseModel):
    ids: list[int]
    engine: Optional[str] = None  # claude | local | none (no AI)


@app.post("/api/fill")
def fill_in_background(body: FillIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Fill in many jobs on the server, one after another, so the browser can be closed (see GET /api/tasks)."""
    busy_ids = tasks.fill_ids_active(user.id)
    jobs = [j for j in db.query(Job).filter(Job.user_id == user.id, Job.id.in_(body.ids)).all()
            if j.url and j.id not in busy_ids]
    if not jobs:
        raise HTTPException(400, "Nothing to fill in: those jobs have no link, or are already being filled in.")
    want = body.engine if body.engine == "none" else (_engine_or_400(body.engine) if body.engine else None)
    jobs.sort(key=lambda j: body.ids.index(j.id))
    return JSONResponse({"task": tasks.submit_fill(user.id, [j.id for j in jobs], want)}, status_code=202)


@app.post("/api/jobs/{job_id}/easy-apply")
def recheck_easy_apply(job_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Look up on LinkedIn whether this job uses Easy Apply. Always 200: status found | unknown | failed."""
    j = own_job(job_id, user, db)
    try:
        v = check_easy_apply(j.url or "")
    except ScrapeError as e:
        return {"status": "failed", "reason": str(e), "job": job_out(j, full=False)}
    if v is not None:
        j.easy_apply = v
        db.commit()
        db.refresh(j)
    log.info("easy apply check for job %s (%s): %s", j.id, j.url, {True: "Easy Apply", False: "company site", None: "not known"}[v])
    return {"status": "found" if v is not None else "unknown", "easy_apply": v, "job": job_out(j, full=False)}


@app.post("/api/cleanup/dead-links")
def cleanup_dead_links(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Delete this profile's jobs whose title is just a link (taken-down postings),
    and blank out company fields that are links."""
    removed = fixed = 0
    for j in db.query(Job).filter(Job.user_id == user.id).all():
        if looks_like_url(j.title):
            log.info("removed taken-down job %s: %s", j.id, j.url or logs.short(j.title))
            db.delete(j)
            removed += 1
        elif looks_like_url(j.company):
            j.company = ""
            fixed += 1
    db.commit()
    return {"removed": removed, "fixed": fixed}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return job_out(own_job(job_id, user, db))


@app.patch("/api/jobs/{job_id}")
def update_job(job_id: int, body: JobPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    j = own_job(job_id, user, db)
    data = body.model_dump(exclude_unset=True)
    if "url" in data:
        u = normalize_url(data["url"] or "")
        if u and find_dupe(db, user, u, exclude_id=j.id):
            raise HTTPException(409, "Another saved job already has that link.")
        data["url"] = u or None
    if "status" in data:
        if data["status"] not in STATUSES:
            raise HTTPException(400, f"Status must be one of: {', '.join(STATUSES)}")
        if data["status"] in ("applied", "interviewing", "offer") and not j.applied_at:
            j.applied_at = now()
    if "title" in data and not (data["title"] or "").strip():
        raise HTTPException(400, "A job needs a title.")
    if "title" in data and looks_like_url(data["title"]):
        raise HTTPException(422, "Give the job a real title, not a link.")
    if "archived" in data:
        _set_archived(j, bool(data.pop("archived")))
    if "queued" in data:
        if data["queued"] and j.archived_at:
            raise HTTPException(400, "Unarchive this job first.")
        if data["queued"] and not (j.description or "").strip():
            raise HTTPException(400, "Add the job description first, so there's something to tailor to.")
        j.queued = bool(data.pop("queued"))
    for k, v in data.items():
        setattr(j, k, v if (v is not None or k == "url") else "")
    db.commit()
    db.refresh(j)
    return job_out(j)


def _set_archived(j: Job, archived: bool) -> bool:
    """Archive or unarchive a job. Archiving also takes it off tonight's list. Returns True if it changed."""
    if bool(j.archived_at) == archived:
        return False
    j.archived_at = now() if archived else None
    if archived:
        j.queued = False
    flag_modified(j, "updated_at")  # keep "Updated" as it was: archiving isn't a change to the job itself
    log.info("%s job %s: %r at %r", "archived" if archived else "unarchived", j.id, logs.short(j.title, 60),
             logs.short(j.company, 40))
    return True


EXPORT_COLS = ("Stage", "Job title", "Company", "Referred by", "Location", "Salary", "Job type", "Posted", "Applied", "Fit",
               "Resume", "Tonight", "Reposted", "Archived", "Tags", "Notes", "Job posting", "Job Hacker link")


def _safe_cell(v):
    """Text that a spreadsheet would run as a formula (=, +, -, @) is kept as text."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v
    return v


@app.post("/api/jobs/export")
def export_jobs(body: ExportIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Download the given jobs (the job list as filtered and sorted) as Excel or CSV, with links."""
    if body.format not in ("xlsx", "csv"):
        raise HTTPException(400, "format must be xlsx or csv")
    found = {j.id: j for j in db.query(Job).filter(Job.user_id == user.id, Job.id.in_(body.job_ids)).all()} if body.job_ids else {}
    jobs = [found[i] for i in body.job_ids if i in found]  # keep the list's order
    with_resume = {r[0] for r in db.query(Document.job_id).filter(Document.job_id.in_(list(found)), Document.kind == "resume").distinct()} if found else set()
    base = body.base_url.split("#")[0].rstrip("/") if body.base_url.startswith(("http://", "https://")) else ""
    labels = {"saved": "Saved", "referral": "Referral", "applied": "Applied", "interviewing": "Interviewing",
              "offer": "Offer", "closed": "Closed"}

    def row(j: Job) -> list:
        return [labels.get(j.status, j.status), j.title, j.company, j.referred_by or "", j.location, j.salary, j.employment_type, j.posted_date,
                j.applied_at.date().isoformat() if j.applied_at else "", j.fit_score if j.fit_score is not None else "",
                "Yes" if j.id in with_resume else "", "Yes" if j.queued else "", "Yes" if j.reposted_at else "",
                "Yes" if j.archived_at else "", j.tags or "", j.notes or "", j.url or "",
                f"{base}/#/job/{j.id}" if base else ""]

    stamp = logs._today()  # the app's time zone, not the server's
    log.info("exported %d job(s) as %s", len(jobs), body.format)
    if body.format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(EXPORT_COLS)
        for j in jobs:
            w.writerow([_safe_cell(v) for v in row(j)])
        return Response(("\ufeff" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="job-hacker-jobs-{stamp}.csv"'})

    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    ws.title = "Jobs"
    ws.append(EXPORT_COLS)
    for c in ws[1]:
        c.font = Font(bold=True)
    link_font = Font(color="1E46D7", underline="single")
    title_col, post_col, app_col = EXPORT_COLS.index("Job title") + 1, EXPORT_COLS.index("Job posting") + 1, EXPORT_COLS.index("Job Hacker link") + 1
    for r, j in enumerate(jobs, start=2):
        for ci, v in enumerate(row(j), start=1):
            cell = ws.cell(row=r, column=ci, value=v)
            if isinstance(v, str):
                cell.data_type = "s"  # never a formula
        for ci, url in ((title_col, j.url), (post_col, j.url), (app_col, ws.cell(row=r, column=app_col).value)):
            if url and str(url).startswith(("http://", "https://")):
                ws.cell(row=r, column=ci).hyperlink = str(url)
                ws.cell(row=r, column=ci).font = link_font
    widths = {"Stage": 13, "Job title": 44, "Company": 28, "Referred by": 20, "Location": 22, "Salary": 18, "Job type": 14, "Posted": 12,
              "Applied": 12, "Fit": 6, "Resume": 9, "Tonight": 9, "Reposted": 10, "Archived": 10, "Tags": 16,
              "Notes": 30, "Job posting": 45, "Job Hacker link": 34}
    for i, name in enumerate(EXPORT_COLS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = widths.get(name, 14)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    out = io.BytesIO()
    wb.save(out)
    return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="job-hacker-jobs-{stamp}.xlsx"'})


@app.post("/api/jobs/stage")
def set_stage(body: StageIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Move several jobs to one stage. Moving to Applied (or later) records the applied date if it's not set."""
    if body.status not in STATUSES:
        raise HTTPException(400, f"Status must be one of: {', '.join(STATUSES)}")
    jobs = db.query(Job).filter(Job.user_id == user.id, Job.id.in_(body.job_ids)).all() if body.job_ids else []
    changed = 0
    for j in jobs:
        if j.status == body.status:
            continue
        j.status = body.status
        if body.status in ("applied", "interviewing", "offer") and not j.applied_at:
            j.applied_at = now()
        changed += 1
    db.commit()
    log.info("moved %d job(s) to %s", changed, body.status)
    return {"changed": changed, "jobs": [job_out(j, full=False) for j in jobs]}


@app.post("/api/jobs/archive")
def archive_jobs(body: ArchiveIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Archive (or unarchive) several jobs at once."""
    jobs = db.query(Job).filter(Job.user_id == user.id, Job.id.in_(body.job_ids)).all() if body.job_ids else []
    changed = sum(_set_archived(j, body.archived) for j in jobs)
    db.commit()
    return {"changed": changed}


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    j = own_job(job_id, user, db)
    log.info("deleted job %s: %r at %r %s", j.id, logs.short(j.title, 60), logs.short(j.company, 40), j.url or "")
    db.delete(j)
    db.commit()
    return {"ok": True}


# ---------- AI on a job ----------

def _engine_or_400(engine: str | None) -> str:
    try:
        return ai.resolve(engine)
    except ai.AIError as e:
        raise HTTPException(400, str(e))


def _engine_or_none(engine: str | None) -> str | None:
    """For link reading, where AI is only a fallback: use the chosen engine if
    it's usable, otherwise quietly fall back to the default."""
    return engine if engine and ai.available(engine) else None


# ---------- overnight runs ----------

def _nightly_out(db: Session, user: User) -> dict:
    s = nightly.settings_for(db, user.id)
    runs = db.query(NightlyRun).filter(NightlyRun.user_id == user.id).order_by(NightlyRun.id.desc()).limit(5).all()
    return {
        "settings": {k: getattr(s, k) for k in ("enabled", "run_time", "engine", "do_resume", "do_fit", "do_cover",
                                                         "fit_new", "max_jobs", "stop_at", "claude_model", "local_model")},
        "timezone": config.TIMEZONE,
        "running": nightly.is_running(),
        "pending": nightly.summary(db, user.id, s),
        "runs": [{
            "id": r.id, "trigger": r.trigger, "engine": r.engine, "status": r.status, "made": r.made,
            "failed": r.failed, "total": r.total, "log": json.loads(r.log or "[]"),
            "started_at": iso(r.started_at), "finished_at": iso(r.finished_at),
        } for r in runs],
    }


@app.get("/api/nightly")
def get_nightly(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _nightly_out(db, user)


@app.patch("/api/nightly")
def update_nightly(body: NightlyIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = nightly.settings_for(db, user.id)
    data = body.model_dump(exclude_unset=True)
    if "engine" in data and data["engine"] not in ai.ENGINES:
        raise HTTPException(400, "engine must be claude or local")
    if data.get("claude_model") and data["claude_model"] not in config.CLAUDE_MODELS:
        raise HTTPException(400, f"claude_model must be one of: {', '.join(config.CLAUDE_MODELS)}")
    for k, v in data.items():
        if v is not None:
            setattr(s, k, v)
    if "run_time" in data:
        s.last_run_date = ""  # a new time should be able to run today
    db.commit()
    return _nightly_out(db, user)


@app.post("/api/nightly/run")
def run_nightly_now(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not nightly.start_manual(user.id):
        raise HTTPException(409, "A run is already going.")
    return {"started": True}


@app.post("/api/nightly/queue")
def queue_jobs(body: QueueIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Put several jobs on (or take them off) tonight's list. Jobs without a
    description are skipped when adding."""
    jobs = db.query(Job).filter(Job.user_id == user.id, Job.id.in_(body.job_ids)).all()
    changed = 0
    for j in jobs:
        if body.queued and (not (j.description or "").strip() or j.archived_at):
            continue
        if bool(j.queued) != body.queued:
            j.queued = body.queued
            changed += 1
    db.commit()
    return {"changed": changed, **_nightly_out(db, user)}


@app.post("/api/nightly/stop")
def stop_nightly():
    nightly.request_stop()
    return {"ok": True}

class LinkedInIn(BaseModel):
    profile: str = Field(default="", max_length=20000)
    target: str = Field(default="", max_length=500)
    engine: Optional[str] = None


@app.post("/api/linkedin-help")
def linkedin_help(body: LinkedInIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Suggestions for the LinkedIn headline, About section and skills, from the resume."""
    p = default_persona(db, user)
    eng = _engine_or_400(body.engine)
    try:
        text = ai.linkedin_help(p.resume_text if p else "", body.profile, body.target, user.preferences, engine=eng)
    except ai.AIError as e:
        raise HTTPException(502, str(e))
    log.info("LinkedIn suggestions by %s: %d words", ai.label(eng), len(text.split()))
    return {"text": text, "engine": ai.label(eng)}


@app.post("/api/jobs/{job_id}/fit")
def check_fit(job_id: int, body: Optional[EngineIn] = None, user: User = Depends(current_user),
              db: Session = Depends(get_db)):
    j = own_job(job_id, user, db)
    if not (j.description or "").strip():
        raise HTTPException(400, "Add the job description first, so there's something to compare against.")
    p = default_persona(db, user)
    eng = _engine_or_400(body.engine if body else None)
    if body and body.background:
        return JSONResponse({"task": tasks.submit(user.id, j, "fit", p.id if p else None, "", eng)}, status_code=202)
    try:
        result = ai.fit(p.resume_text if p else "", user.preferences, j, engine=eng)
    except ai.AIError as e:
        raise HTTPException(502, str(e))
    result["engine"] = ai.label(eng)
    j.fit_score = result["score"]
    j.fit_json = json.dumps(result)
    db.commit()
    db.refresh(j)
    return job_out(j)


@app.post("/api/jobs/{job_id}/documents")
def generate_document(job_id: int, body: GenIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    j = own_job(job_id, user, db)
    if body.kind not in ("resume", "cover_letter"):
        raise HTTPException(400, "kind must be resume or cover_letter")
    if not (j.description or "").strip():
        raise HTTPException(400, "Add the job description first, so it can be tailored.")
    p = default_persona(db, user, body.persona_id)
    if not p or not p.resume_text.strip():
        raise HTTPException(400, "Add your base resume in Settings first.")
    eng = _engine_or_400(body.engine)
    if body.background:
        return JSONResponse({"task": tasks.submit(user.id, j, body.kind, p.id, body.instructions, eng)}, status_code=202)
    try:
        fn = ai.tailor_resume if body.kind == "resume" else ai.cover_letter
        text = fn(p.resume_text, j, body.instructions, engine=eng)
    except ai.AIError as e:
        raise HTTPException(502, str(e))
    d = Document(job_id=j.id, kind=body.kind, content=text, persona_name=p.name, engine=ai.label(eng))
    log.info("saved %s for job %s by %s: %d words, ends %r", body.kind, j.id, d.engine, len(text.split()), text.strip()[-60:])
    db.add(d)
    db.commit()
    return doc_out(d)


@app.get("/api/tasks")
def list_tasks(user: User = Depends(current_user)):
    """Documents being made on the server for this profile: queued, running and recently finished."""
    ts = tasks.list_for(user.id)
    return {"tasks": ts, "active": sum(t["status"] in ("queued", "running") for t in ts)}


@app.delete("/api/tasks/{task_id}")
def cancel_task(task_id: int, user: User = Depends(current_user)):
    if not tasks.cancel(user.id, task_id):
        raise HTTPException(409, "Only a task that hasn't started yet can be cancelled.")
    return {"ok": True}


def _own_doc(doc_id: int, user: User, db: Session) -> Document:
    d = db.get(Document, doc_id)
    if not d or d.job.user_id != user.id:
        raise HTTPException(404, "Document not found.")
    return d


@app.patch("/api/documents/{doc_id}")
def edit_document(doc_id: int, body: DocPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    d = _own_doc(doc_id, user, db)
    d.content = body.content
    db.commit()
    return doc_out(d)


@app.delete("/api/documents/{doc_id}")
def delete_document(doc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    db.delete(_own_doc(doc_id, user, db))
    db.commit()
    return {"ok": True}


def _export_text(d: Document, user: User, db: Session) -> str:
    """Cover letters get a greeting and sign-off if they're missing (older or local-model letters)."""
    if d.kind != "cover_letter":
        return d.content
    p = (db.query(Persona).filter(Persona.user_id == user.id, Persona.name == d.persona_name).first()
         if d.persona_name else None) or default_persona(db, user)
    return ai.finish_letter(d.content, ai.candidate_name(p.resume_text) if p else "")


def _doc_slug(d: Document, user: User) -> str:
    j = d.job
    return re.sub(r"[^A-Za-z0-9]+", "-", f"{user.name} {d.kind.replace('_', ' ')} {j.company or ''} {j.title}").strip("-")[:90]


@app.get("/api/documents/{doc_id}/pdf")
def download_pdf(doc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    d = _own_doc(doc_id, user, db)
    try:
        data = to_pdf(_export_text(d, user, db), d.kind)
    except Exception:
        log.exception("PDF export failed for document %s", d.id)
        raise HTTPException(500, "Couldn't make the PDF. Download the Word file instead; details are in today's log.")
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{_doc_slug(d, user)}.pdf"'})


@app.get("/api/documents/{doc_id}/docx")
def download_docx(doc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    d = _own_doc(doc_id, user, db)
    slug = _doc_slug(d, user)
    return Response(
        to_docx(_export_text(d, user, db), d.kind),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{slug}.docx"'},
    )


# ---------- import / export ----------

OLD_STATUS = {"not started": "saved", "in progress": "applied", "abandon": "closed", "abandoned": "closed",
              "applied": "applied", "interviewing": "interviewing", "offer": "offer", "closed": "closed",
              "rejected": "closed", "saved": "saved", "referral": "referral", "referred": "referral"}


def _map_status(s: str | None) -> str:
    return OLD_STATUS.get((s or "").strip().lower(), "saved")


TITLE_COLS = ("job title", "title", "position name", "name", "job name", "position", "role", "job")
COMPANY_COLS = ("company name", "company", "employer", "organisation", "organization", "hiring organization")
URL_COLS = ("job url", "url", "link", "job link", "linked in url", "job posting url", "posting url", "apply url")


def _words_key(k: str) -> str:
    """jobUrl -> "job url", company_name -> "company name", "Job URL" -> "job url"."""
    k = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(k))
    return re.sub(r"[\s_\-.]+", " ", k).strip().lower()


def _flatten_item(item: dict) -> dict:
    """One job from a scraper (Apify and the like) as flat text columns the import understands.
    Nested values: {"company": {"name": ...}} -> "company name"; lists are joined; epoch
    timestamps in date fields become YYYY-MM-DD; description HTML becomes text."""
    out: dict[str, str] = {}

    def put(key: str, v):
        if v is None or v == "" or key in out:
            return
        if isinstance(v, bool):
            v = "true" if v else "false"
        elif isinstance(v, (int, float)):
            if re.search(r"date|posted|listed|published|time|at$", key) and v > 10**9:
                v = dt.datetime.fromtimestamp(v / 1000 if v > 10**11 else v, dt.timezone.utc).date().isoformat()
            else:
                v = str(v)
        elif isinstance(v, list):
            v = ", ".join(str(x.get("name") or x.get("title") or "") if isinstance(x, dict) else str(x) for x in v)
        else:
            v = str(v)
        out[key] = v

    def walk(prefix: str, node):
        for k, v in node.items():
            key = (prefix + " " + _words_key(k)).strip()
            if isinstance(v, dict):
                walk(key, v)
                put(key, v.get("name") or v.get("title") or v.get("text") or "")
            else:
                put(key, v)

    if isinstance(item, dict):
        walk("", item)
    if not out.get("description") and out.get("description html"):
        out["description"] = html_to_text(out["description html"])
    # Easy Apply from scrapers that give the apply links instead of a type
    if not any(out.get(k) for k in ("easy apply", "apply type", "apply method")):
        if any(v for k, v in out.items() if "easy apply url" in k):
            out["easy apply"] = "true"
        elif any(v for k, v in out.items() if "company apply url" in k or "external apply url" in k):
            out["easy apply"] = "false"
    return out


class _BackgroundFill:
    """After an automation import, read missing descriptions from the postings (no AI),
    one job at a time, so the jobs are ready without opening the app."""
    lock = threading.Lock()

    @classmethod
    def start(cls, user_id: int, ids: list[int]) -> None:
        if ids:
            threading.Thread(target=cls._run, args=(user_id, list(ids)), daemon=True).start()

    @classmethod
    def _run(cls, user_id: int, ids: list[int]) -> None:
        from .db import SessionLocal
        with cls.lock:
            done = 0
            for jid in ids:
                with SessionLocal() as db:
                    j = db.get(Job, jid)
                    if not j or j.user_id != user_id or not j.url or (j.description or "").strip():
                        continue
                    try:
                        draft, method = fetch_job(j.url, allow_ai=False)
                    except ScrapeError as e:
                        log.info("background fill job %s (%s): %s", jid, j.url, e)
                        continue
                    draft = _clean_draft(draft)
                    filled = [k for k in DETAIL_FIELDS if draft.get(k) and not (getattr(j, k) or "").strip()]
                    for k in filled:
                        setattr(j, k, draft[k])
                    if j.title == PENDING_TITLE and draft.get("title"):
                        j.title = draft["title"][:300]
                        filled.insert(0, "title")
                    if draft.get("easy_apply") is not None and j.easy_apply is None:
                        j.easy_apply = draft["easy_apply"]
                    db.commit()
                    done += bool(filled)
                    log.info("background fill job %s with %s: %s", jid, method, ", ".join(filled) or "nothing new")
                time.sleep(1.5)  # gentle on the job sites
            log.info("background fill done: %d of %d jobs filled in", done, len(ids))


@app.post("/api/import/jobs")
async def import_jobs(request: Request, fill: bool = True, user: User = Depends(current_user),
                      db: Session = Depends(get_db)):
    """For n8n and other automations (send X-API-Key): a JSON list of jobs, or {"items": [...]},
    straight from a scraper such as Apify's LinkedIn jobs actors. Same rules as the CSV import.
    With fill (the default), jobs without a description are read from their postings afterwards."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Send a JSON list of jobs, or {\"items\": [...]}.")
    items = body.get("items") if isinstance(body, dict) else body
    if isinstance(body, dict) and items is None:
        items = [body]
    if not isinstance(items, list):
        raise HTTPException(400, "Send a JSON list of jobs, or {\"items\": [...]}.")
    if len(items) > 5000:
        raise HTTPException(413, "At most 5000 jobs per request.")
    rows = [_flatten_item(x) for x in items if isinstance(x, dict)]
    log.info("automation import into profile %r: %d jobs", user.name, len(rows))
    result = _import_rows(rows, user, db, source="automation", label="Automation import")
    if fill:
        _BackgroundFill.start(user.id, result["to_fill"])
    return result


def _csv_fail(filename: str | None, why: str):
    log.warning("CSV import of %r failed: %s", filename, why)
    raise HTTPException(400, why)


def _read_csv(raw: bytes, filename: str | None) -> list[dict]:
    """Reads the CSV the way people actually save it: UTF-8 from Notion or
    Google Sheets, Windows encoding from Excel, commas, semicolons or tabs."""
    if raw[:2] == b"PK" or raw[:4] == b"\xd0\xcf\x11\xe0":
        _csv_fail(filename, "That's an Excel file, not a CSV. In Excel use File → Save As → CSV UTF-8, then import that file.")
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text.strip():
        _csv_fail(filename, "That file is empty.")
    head = text[:5000]
    try:
        delim = csv.Sniffer().sniff(head.split("\n", 1)[0], delimiters=",;\t|").delimiter
    except csv.Error:
        delim = ","
    rows = list(csv.DictReader(io.StringIO(text), delimiter=delim))
    cols = [k.strip().lower() for k in (rows[0].keys() if rows else csv.DictReader(io.StringIO(text), delimiter=delim).fieldnames or []) if k]
    log.info("CSV import: file %r read as %s, separated by %r, %d rows, columns: %s",
             filename, enc, delim, len(rows), ", ".join(cols) or "none")
    if not any(c in cols for c in TITLE_COLS + URL_COLS):
        _csv_fail(filename, f"Couldn't find a job title or link column. The file has: {', '.join(cols) or 'no columns'}. "
                            "Name the column with the job titles “Job title” (or the links “Job URL”) and import again.")
    if not rows:
        _csv_fail(filename, "That file has column names but no jobs under them.")
    return rows


@app.post("/api/import/csv")
async def import_csv(file: UploadFile = File(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = _read_csv(await file.read(), file.filename)
    log.info("CSV import into profile %r: %d rows", user.name, len(rows))
    return _import_rows(rows, user, db, source="csv", label="CSV import", first_line=2)


def _import_rows(rows: list[dict], user: User, db: Session, source: str, label: str, first_line: int = 1) -> dict:
    """Shared by the CSV import and the JSON import (n8n / Apify): skips jobs already saved
    (archived ones included), updates the posted date of reposts, flags possible duplicates
    and reads Easy Apply."""
    def col(row, *names):
        low = {k.strip().lower(): v for k, v in row.items() if k}
        for n in names:
            if low.get(n):
                return str(low[n]).strip()
        return ""

    EASY = ("easy apply", "easyapply", "easy_apply", "apply type", "applytype", "apply_type", "apply method",
            "applymethod", "apply_method", "application type")
    easy_marked = 0
    POSTED = ("published at", "posted at", "posted", "posted date", "date posted", "listed at", "date")

    # A job that's reposted keeps its link, so it can appear more than once.
    # Find the newest posted date for each link across the whole file.
    today = now()
    newest: dict[str, str] = {}
    for row in rows:
        u = normalize_url(col(row, *URL_COLS))
        d = normalize_date(col(row, *POSTED), today)
        if u and is_iso(d) and d > newest.get(u, ""):
            newest[u] = d

    # every saved link (archived jobs included), so a job already saved or archived isn't added again
    links = link_index(db, user)
    # existing jobs by company, to spot the same job saved from another site (different link)
    by_company: dict[str, list[tuple[int, str, bool]]] = {}
    for jid, jt, jc, ja in db.query(Job.id, Job.title, Job.company, Job.archived_at).filter(Job.user_id == user.id):
        if dupes.norm_company(jc):
            by_company.setdefault(dupes.norm_company(jc), []).append((jid, jt, ja is not None))
    added = n_dupes = invalid = dead = redated = possible = possible_archived = 0
    to_fill: list[int] = []  # new jobs with a link but no description, to read from their postings next
    redated_ids: set[int] = set()
    for n, row in enumerate(rows, start=first_line):  # CSV: line 1 is the header
        raw_url = col(row, *URL_COLS)
        url = normalize_url(raw_url)
        title = col(row, *TITLE_COLS)
        company = col(row, *COMPANY_COLS)
        where = "line" if source == "csv" else "item"
        what = f"{where} {n}: {logs.short(title, 60)!r} at {logs.short(company, 40)!r} {url or '(no link)'}"
        if not title and not url:
            invalid += 1
            log.info("  %s -> skipped, no job title and no link", what)
            continue
        if not title:
            title = PENDING_TITLE  # only a link: the title is read from the posting when it's filled in
        if looks_like_url(title):
            dead += 1
            log.info("  %s -> left out, title is a link (posting taken down)", what)
            continue
        dupe = db.get(Job, links[link_key(url)]) if url and link_key(url) in links else None
        if dupe:
            n_dupes += 1
            ea = easy_apply_value(col(row, *EASY))
            if ea is not None and dupe.easy_apply != ea:
                dupe.easy_apply = ea  # a later export can say whether it's Easy Apply
                easy_marked += 1
            latest = newest.get(url, "")
            old = dupe.posted_date or ""
            where = f"job {dupe.id}" + (" (archived)" if dupe.archived_at else "")
            if latest and (not is_iso(old) or latest > old) and dupe.id not in redated_ids:
                dupe.posted_date = latest
                if old and not dupe.first_posted:
                    dupe.first_posted = old
                dupe.reposted_at = now()
                redated_ids.add(dupe.id)
                redated += 1
                log.info("  %s -> already saved as %s (%r, stage %s); reposted, posted date %s -> %s", what,
                         where, logs.short(dupe.title, 60), dupe.status, old or "(none)", latest)
            else:
                log.info("  %s -> already saved as %s (%r, stage %s, posted %s)", what, where,
                         logs.short(dupe.title, 60), dupe.status, old or "(none)")
            continue
        job = Job(user_id=user.id, url=url or None, title=title,
                   company="" if looks_like_url(company) else company,
                   location=col(row, "location", "job location", "place", "formatted location"),
                   salary=col(row, "salary", "salary info", "salary range", "compensation")[:200],
                   employment_type=col(row, "employment type", "contract type", "job type", "work type")[:100],
                   posted_date=newest.get(url) or col(row, *POSTED),
                   description=col(row, "description", "job description", "description text"),
                   status=_map_status(col(row, "status")), source=source,
                   referred_by=col(row, "referred by", "referrer", "referral name", "referred_by")[:200],
                   easy_apply=easy_apply_value(col(row, *EASY)))
        db.add(job)
        db.flush()
        added += 1
        if job.url:
            links.setdefault(link_key(job.url), job.id)
        if job.url and not (job.description or "").strip():
            to_fill.append(job.id)
        log.info("  %s -> added as job %s (stage %s)", what, job.id, job.status)
        key = dupes.norm_company(job.company)
        twins = [(jid, ja) for jid, jt, ja in by_company.get(key, []) if dupes.similar_titles(jt, job.title)] if key else []
        if twins:
            possible += 1
            if all(ja for _, ja in twins):
                possible_archived += 1
            log.info("     job %s looks like %s (same company and title, different link)", job.id,
                     ", ".join(f"job {jid}" + (" (archived)" if ja else "") for jid, ja in twins))
        if key:
            by_company.setdefault(key, []).append((job.id, job.title, False))
    db.commit()
    log.info(label + " done: %d rows, %d added, %d already saved (%d of them reposted, date updated), "
             "%d without a title, %d taken down, %d look like jobs already saved from another site (%d of those archived)",
             len(rows), added, n_dupes, redated, invalid, dead, possible, possible_archived)
    return {"rows": len(rows), "added": added, "duplicates": n_dupes, "reposted": redated, "skipped": invalid, "dead": dead,
            "possible_duplicates": possible, "possible_archived": possible_archived, "easy_apply_marked": easy_marked,
            "to_fill": to_fill}


@app.get("/api/export")
def export_all(db: Session = Depends(get_db)):
    out = {"format": "job-hacker", "version": 2, "exported_at": iso(now()), "profiles": []}
    for u in db.query(User).order_by(User.id):
        out["profiles"].append({
            "name": u.name, "preferences": u.preferences,
            "personas": [{"name": p.name, "resume_text": p.resume_text, "is_default": p.is_default} for p in u.personas],
            "jobs": [{
                **{k: getattr(j, k) for k in ("url", "title", "company", "location", "salary", "employment_type",
                                               "posted_date", "description", "source", "status", "tags", "notes",
                                               "fit_score", "fit_json", "first_posted", "referred_by", "easy_apply")},
                "applied_at": iso(j.applied_at), "created_at": iso(j.created_at), "reposted_at": iso(j.reposted_at),
                "archived_at": iso(j.archived_at),
                "documents": [{"kind": d.kind, "content": d.content, "persona_name": d.persona_name,
                               "engine": d.engine or "",
                               "created_at": iso(d.created_at)} for d in j.documents],
            } for j in u.jobs],
        })
    stamp = dt.date.today().isoformat()
    return Response(json.dumps(out, indent=1), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="job-hacker-backup-{stamp}.json"'})


def _parse_dt(s) -> dt.datetime | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


@app.post("/api/import/backup")
async def import_backup(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """Restores a backup from this app, or the file made by scripts/export_old_tracker.py.
    Merges by profile name; skips jobs whose link is already saved."""
    try:
        data = json.loads((await file.read()).decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "That isn't a Job Hacker backup file.")
    if data.get("format") != "job-hacker":
        raise HTTPException(400, "That isn't a Job Hacker backup file.")

    summary = {"profiles": 0, "jobs": 0, "duplicates": 0, "resumes": 0, "documents": 0}
    log.info("backup import: file %r, %d profile(s)", file.filename, len(data.get("profiles", [])))
    for prof in data.get("profiles", []):
        name = (prof.get("name") or "Me").strip()
        u = db.query(User).filter(func.lower(User.name) == name.lower()).first()
        if not u:
            # Fresh install: adopt the empty default "Me" profile instead of adding a second one.
            only = db.query(User).all()
            if len(only) == 1 and only[0].name == "Me" and not only[0].jobs and not only[0].personas:
                u = only[0]
                u.name = name
            else:
                u = User(name=name)
                db.add(u)
            db.flush()
            summary["profiles"] += 1
        if prof.get("preferences") and not u.preferences:
            u.preferences = prof["preferences"]

        existing_p = {p.name.lower() for p in u.personas}
        has_default = any(p.is_default for p in u.personas)
        for p in prof.get("personas", []):
            if p.get("name", "").lower() in existing_p:
                continue
            make_def = bool(p.get("is_default")) and not has_default
            has_default = has_default or make_def
            db.add(Persona(user_id=u.id, name=p.get("name") or "Resume", resume_text=p.get("resume_text") or "",
                           is_default=make_def))
            summary["resumes"] += 1

        for j in prof.get("jobs", []):
            url = normalize_url(j.get("url") or "")
            if not (j.get("title") or "").strip() or looks_like_url(j.get("title")):
                summary["dead"] = summary.get("dead", 0) + 1
                continue
            same_linkless = not url and db.query(Job).filter(
                Job.user_id == u.id, Job.url.is_(None), Job.title == j["title"][:300],
                Job.company == (j.get("company") or "")).first()
            dupe = find_dupe(db, u, url) or same_linkless
            if dupe:
                summary["duplicates"] += 1
                log.info("  %r at %r %s -> already saved as job %s (stage %s)", logs.short(j.get("title"), 60),
                         logs.short(j.get("company"), 40), url or "(no link)", dupe.id, dupe.status)
                continue
            job = Job(
                user_id=u.id, url=url or None, title=j["title"][:300],
                **{k: (j.get(k) or "") for k in ("company", "location", "salary", "employment_type", "posted_date",
                                                  "description", "tags", "notes", "fit_json")},
                source=j.get("source") or "import", status=_map_status(j.get("status")),
                fit_score=j.get("fit_score"), applied_at=_parse_dt(j.get("applied_at")),
                reposted_at=_parse_dt(j.get("reposted_at")), first_posted=j.get("first_posted") or "",
                archived_at=_parse_dt(j.get("archived_at")), referred_by=(j.get("referred_by") or "")[:200],
                easy_apply=easy_apply_value(j.get("easy_apply")),
                created_at=_parse_dt(j.get("created_at")) or now(),
            )
            db.add(job)
            db.flush()
            summary["jobs"] += 1
            for d in j.get("documents", []):
                db.add(Document(job_id=job.id, kind=d.get("kind") or "resume", content=d.get("content") or "",
                                persona_name=d.get("persona_name") or "", engine=d.get("engine") or "",
                                created_at=_parse_dt(d.get("created_at")) or now()))
                summary["documents"] += 1
    db.commit()
    log.info("backup import done: %s", summary)
    return summary


# ---------- log files ----------

@app.get("/api/logs")
def list_logs():
    return {"folder": str(logs.LOG_DIR), "keep_days": logs.KEEP_DAYS, "files": logs.files()}


@app.get("/api/logs/{name}")
def get_log(name: str):
    p = logs.path_for(name)
    if not p:
        raise HTTPException(404, "No log file with that name.")
    return FileResponse(p, media_type="text/plain; charset=utf-8", filename=name)


# ---------- frontend ----------

@app.get("/sw.js", include_in_schema=False)
def sw():
    return FileResponse(config.STATIC_DIR / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    return FileResponse(config.STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")


app.mount("/assets", StaticFiles(directory=config.STATIC_DIR), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    if path.startswith("api/"):
        raise HTTPException(404)
    return HTMLResponse(_index_html(), headers={"Cache-Control": "no-cache"})


_index_cache: dict = {}


def _index_html() -> str:
    """index.html with the app version on its script and stylesheet addresses, so each update
    loads fresh files instead of whatever the browser cached last time."""
    p = config.STATIC_DIR / "index.html"
    key = (p.stat().st_mtime, config.APP_VERSION)
    if _index_cache.get("key") != key:
        v = config.APP_VERSION
        html = p.read_text(encoding="utf-8")
        html = html.replace('"/assets/app.js"', f'"/assets/app.js?v={v}"').replace('"/assets/app.css"', f'"/assets/app.css?v={v}"')
        html = html.replace("<head>", f'<head>\n  <meta name="jh-version" content="{v}">', 1)
        _index_cache.update(key=key, html=html)
    return _index_cache["html"]
