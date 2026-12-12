"""Resumes and cover letters made on the server, so the browser can move on.

A request is checked straight away (job description, base resume, AI engine), then queued.
One worker thread makes the documents one at a time: a local model handles one job at a
time best, and Claude requests are quick anyway. The queue lives in memory, so a restart
of the server drops tasks that hadn't finished; finished documents are saved to the
database as usual."""
from __future__ import annotations

import datetime as dt
import itertools
import json
import logging
import queue
import threading
import time

from . import ai

log = logging.getLogger("jobhacker")
KINDS = {"resume": "Tailored resume", "cover_letter": "Cover letter", "fit": "Fit check", "fill": "Fill in missing details"}
KEEP = 50  # finished tasks kept for the status bar

_q: queue.Queue[int] = queue.Queue()
_tasks: dict[int, dict] = {}
_ids = itertools.count(1)
_lock = threading.Lock()
_worker: threading.Thread | None = None


def _iso(t: float | None) -> str | None:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat().replace("+00:00", "Z") if t else None


def _public(t: dict) -> dict:
    return {k: (_iso(v) if k in ("queued_at", "started_at", "finished_at") else v)
            for k, v in t.items() if not k.startswith("_")}


def submit(user_id: int, job, kind: str, persona_id: int | None, instructions: str, engine: str) -> dict:
    """Queue a document. Raises nothing: everything that can fail fast was checked by the caller."""
    global _worker
    with _lock:
        if kind == "fit":  # pressing the button again while one is waiting or running must not pile up
            for t in _tasks.values():
                if t["user_id"] == user_id and t["job_id"] == job.id and t["kind"] == "fit" \
                        and t["status"] in ("queued", "running"):
                    return _public(t)
        tid = next(_ids)
        _tasks[tid] = {
            "id": tid, "user_id": user_id, "job_id": job.id, "title": job.title or "", "company": job.company or "",
            "kind": kind, "label": KINDS.get(kind, kind), "engine": ai.label(engine), "status": "queued",
            "error": "", "document_id": None, "queued_at": time.time(), "started_at": None, "finished_at": None,
            "_persona_id": persona_id, "_instructions": instructions, "_engine": engine,
            "_claude_model": ai.claude_model(), "_local_model": ai.local_model(),
        }
        _prune()
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work, name="documents", daemon=True)
            _worker.start()
    _q.put(tid)
    log.info("queued %s for job %s (%s) by %s: task %s", kind, job.id, (job.title or "")[:60], ai.label(engine), tid)
    return _public(_tasks[tid])


def fill_ids_active(user_id: int) -> set[int]:
    """Job ids already waiting in, or being worked on by, a fill-in batch."""
    with _lock:
        return {i for t in _tasks.values() if t["user_id"] == user_id and t["kind"] == "fill"
                and t["status"] in ("queued", "running") for i in t["_ids_todo"]}


def submit_fill(user_id: int, job_ids: list[int], want: str | None) -> dict:
    """Queue a batch that reads many saved jobs' links and fills in what's missing."""
    global _worker
    with _lock:
        tid = next(_ids)
        _tasks[tid] = {
            "id": tid, "user_id": user_id, "job_id": 0, "title": f"{len(job_ids)} job{'' if len(job_ids) == 1 else 's'}",
            "company": "", "kind": "fill", "label": KINDS["fill"],
            "engine": "No AI" if want == "none" else ai.label(want) if want else "Free reading", "status": "queued",
            "error": "", "document_id": None, "queued_at": time.time(), "started_at": None, "finished_at": None,
            "total": len(job_ids), "done": 0, "updated": 0, "unchanged": 0, "failed": 0, "current": "", "stopping": False,
            "_ids_todo": list(job_ids), "_want": want, "_persona_id": None, "_instructions": "", "_engine": want,
            "_claude_model": ai.claude_model(), "_local_model": ai.local_model(),
        }
        _prune()
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work, name="documents", daemon=True)
            _worker.start()
    _q.put(tid)
    log.info("queued fill-in of %d jobs by %s: task %s", len(job_ids), _tasks[tid]["engine"], tid)
    return _public(_tasks[tid])


def _fill(t: dict) -> None:
    from .db import Job, SessionLocal
    from .main import refill
    ai.use_claude_model(t["_claude_model"])
    ai.use_local_model(t["_local_model"])
    for n, jid in enumerate(t["_ids_todo"]):
        if t["stopping"]:
            break
        with SessionLocal() as db:
            j = db.get(Job, jid)
            if not j or j.user_id != t["user_id"]:
                t["failed"] += 1
                t["done"] += 1
                continue
            t["current"] = ", ".join(x for x in (j.title, j.company) if x)[:120]
            try:
                r = refill(db, j, t["_want"])
            except Exception as e:  # one bad job must not stop the batch
                log.exception("fill in job %s failed", jid)
                r = {"status": "failed", "reason": str(e)}
        t["updated" if r["status"] == "updated" else "unchanged" if r["status"] == "unchanged" else "failed"] += 1
        t["done"] += 1
        time.sleep(0.6)  # be gentle with job sites
    t["current"] = ""


def _prune() -> None:
    done = [t for t in _tasks.values() if t["status"] in ("done", "failed", "cancelled")]
    for t in sorted(done, key=lambda x: x["finished_at"] or 0)[:-KEEP]:
        _tasks.pop(t["id"], None)


def list_for(user_id: int) -> list[dict]:
    with _lock:
        mine = [t for t in _tasks.values() if t["user_id"] == user_id]
    return [_public(t) for t in sorted(mine, key=lambda t: t["id"], reverse=True)]


def cancel(user_id: int, tid: int) -> bool:
    """Cancel a task that hasn't started yet; a running fill-in batch stops after its current job."""
    with _lock:
        t = _tasks.get(tid)
        if t and t["user_id"] == user_id and t["kind"] == "fill" and t["status"] == "running":
            t["stopping"] = True
            return True
        if not t or t["user_id"] != user_id or t["status"] != "queued":
            return False
        t.update(status="cancelled", finished_at=time.time())
    log.info("cancelled task %s (%s for job %s)", tid, t["kind"], t["job_id"])
    return True


def _work() -> None:
    while True:
        tid = _q.get()
        with _lock:
            t = _tasks.get(tid)
            if not t or t["status"] != "queued":
                continue
            t.update(status="running", started_at=time.time())
        try:
            if t["kind"] == "fill":
                _fill(t)
                t["document_id"] = None
            else:
                t["document_id"] = _make(t)
            t["status"] = "done"
        except Exception as e:  # never let one task stop the worker
            t["status"] = "failed"
            t["error"] = str(e) if isinstance(e, ai.AIError) else f"{e.__class__.__name__}: {e}"
            if not isinstance(e, ai.AIError):
                log.exception("background %s for job %s failed", t["kind"], t["job_id"])
        t["finished_at"] = time.time()
        if t["kind"] == "fill":
            log.info("fill-in task %s: %d updated, %d unchanged, %d failed of %d%s in %ds", tid, t["updated"], t["unchanged"],
                     t["failed"], t["total"], " (stopped)" if t["stopping"] else "", t["finished_at"] - t["started_at"])
            continue
        log.info("task %s (%s for job %s): %s in %ds", tid, t["kind"], t["job_id"],
                 "done" if t["status"] == "done" else "failed: " + t["error"], t["finished_at"] - t["started_at"])


def _make(t: dict) -> int:
    from .db import Document, Job, Persona, SessionLocal, User
    with SessionLocal() as db:
        job = db.get(Job, t["job_id"])
        if not job:
            raise ai.AIError("The job was deleted before its turn came.")
        q = db.query(Persona).filter(Persona.user_id == t["user_id"])
        p = (q.filter(Persona.id == t["_persona_id"]).first() if t["_persona_id"] else None) \
            or q.filter(Persona.is_default.is_(True)).first() or q.order_by(Persona.id).first()
        if t["kind"] != "fit" and (not p or not p.resume_text.strip()):
            raise ai.AIError("Add your base resume in Settings first.")
        ai.use_claude_model(t["_claude_model"])
        ai.use_local_model(t["_local_model"])
        if t["kind"] == "fit":
            if not (job.description or "").strip():
                raise ai.AIError("Add the job description first, so there's something to compare against.")
            result = ai.fit(p.resume_text if p else "", (db.get(User, t["user_id"]).preferences or ""), job, engine=t["_engine"])
            result["engine"] = ai.label(t["_engine"])
            job.fit_score = result["score"]
            job.fit_json = json.dumps(result)
            db.commit()
            log.info("saved fit check for job %s by %s (background): %s/10", job.id, result["engine"], result["score"])
            return None
        fn = ai.tailor_resume if t["kind"] == "resume" else ai.cover_letter
        text = fn(p.resume_text, job, t["_instructions"], engine=t["_engine"])
        d = Document(job_id=job.id, kind=t["kind"], content=text, persona_name=p.name, engine=ai.label(t["_engine"]))
        db.add(d)
        db.commit()
        log.info("saved %s for job %s by %s (background): %d words", t["kind"], job.id, d.engine, len(text.split()))
        return d.id
