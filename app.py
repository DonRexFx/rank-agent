"""Rank Agent web app: mobile-friendly UI + small JSON API with background jobs (Gemini free tier)."""
import hashlib
import os
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import timedelta

from flask import Flask, g, jsonify, render_template, request

import accounts
import agent_core
import db
import legal
import payments
from gemini import GeminiError
from tools import assert_public_url

app = Flask(__name__)

ACCESS_CODE = os.environ.get("APP_PASSWORD", "")  # now the admin password
SITE_URL = "https://citable-c64u.onrender.com"
TRACK_ENABLED = os.environ.get("TRACK_ENABLED") == "1"  # set on Render when Track is ready
MAX_RUNNING = 2            # concurrent jobs (free Gemini tier is rate limited)
MAX_JOBS_PER_HOUR = 10     # per IP
JOB_TTL = 60 * 60

JOBS, LOCK = {}, threading.Lock()
RECENT = defaultdict(deque)

accounts.ADMIN_PASSWORD = ACCESS_CODE
app.register_blueprint(accounts.bp)
payments.SITE_URL = SITE_URL
app.register_blueprint(payments.bp)
app.register_blueprint(legal.bp)
app.config.update(
    # derived from the database key so sessions survive restarts without another setting
    SECRET_KEY=hashlib.sha256(b"session:" + db.KEY.encode()).digest() if db.KEY else secrets.token_bytes(32),
    SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30), MAX_CONTENT_LENGTH=64 * 1024)


def clean_jobs():
    now = time.time()
    for jid in [j for j, v in JOBS.items() if now - v["created"] > JOB_TTL]:
        JOBS.pop(jid, None)


def track_usage(usage, running):
    """Tell the database a report is still waiting (True) or has been delivered (False)."""
    try:
        db.rpc("track_usage", p_usage=usage, p_running=running)
        return True
    except db.DbError as e:
        app.logger.error("tracking failed for usage %s: %s", usage, e)
        return False


def heartbeat():
    """Keep undelivered reports marked as alive. If this server stops, the marks go stale and
    the credits are given back the next time the user opens the site."""
    with LOCK:
        clean_jobs()
        jobs = [j for j in JOBS.values() if j["status"] != "error" and not j.get("settled")]
    for job in jobs:
        with TRACK:  # so a mark is never re-added just after the report was delivered
            if job.get("settled"):
                continue
            if job.get("delivered"):  # the earlier attempt to record delivery failed
                job["settled"] = track_usage(job["usage"], False)
            else:
                track_usage(job["usage"], True)


def heartbeat_loop():
    while True:
        time.sleep(30)
        try:
            heartbeat()
        except Exception as e:
            app.logger.error("heartbeat: %s", e)


BEAT = []  # holds the one heartbeat thread
TRACK = threading.Lock()


def norm_url(u):
    u = (u or "").strip()
    if not u:
        raise ValueError("Please enter a website URL")
    if "://" not in u:
        u = "https://" + u
    if len(u) > 300:
        raise ValueError("URL is too long")
    assert_public_url(u)
    return u


def worker(jid, mode, p):
    job = JOBS[jid]
    note = lambda m: job["progress"].append(m)
    try:
        client = p.get("client", "")
        if mode == "audit":
            out = agent_core.run_audit(p["url"], client, note)
        elif mode == "rewrite":
            out = agent_core.run_rewrite(p["url"], client, note)
        elif mode == "research":
            out = agent_core.run_research(p["business"], p["url"], client, note)
        elif mode == "launch":
            out = agent_core.run_launch(p["business"], client, note)
        else:
            out = agent_core.run_track(p["brand"], p["domain"], p["prompts"], client, note)
        job["report"], job["scores"], job["status"] = out["report"], out["scores"], "done"
    except (GeminiError, ValueError) as e:
        job["status"], job["error"] = "error", str(e)[:300]
    except Exception as e:
        job["status"], job["error"] = "error", f"Something went wrong ({type(e).__name__}). Please try again."
    if job["status"] == "error":  # a failed report costs nothing
        try:
            db.rpc("refund_credit", p_usage=job["usage"])
        except db.DbError as e:
            app.logger.error("refund failed for usage %s: %s", job["usage"], e)


@app.before_request
def guard_api():
    if request.path.startswith("/api/"):
        # JSON-only writes: another website cannot send these with the visitor's cookie
        if request.method == "POST" and not request.is_json:
            return jsonify(error="Bad request."), 415
        if not db.configured():
            return jsonify(error="Server not configured: set SUPABASE_URL and SUPABASE_SERVICE_KEY."), 503


@app.errorhandler(db.DbError)
def database_problem(e):
    app.logger.error("%s", e)
    return jsonify(error="Accounts are unavailable for a moment. Please try again."), 503


@app.get("/")
def index():
    return render_template("index.html", brand=agent_core.BRAND, track_enabled=TRACK_ENABLED)


@app.get("/robots.txt")
def robots():
    return f"User-agent: *\nAllow: /\nDisallow: /api/\n\nSitemap: {SITE_URL}/sitemap.xml\n", 200, {"Content-Type": "text/plain"}


@app.get("/sitemap.xml")
def sitemap():
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           + "".join(f"<url><loc>{SITE_URL}/{p}</loc></url>" for p in ["", *legal.PAGES]) + "</urlset>")
    return xml, 200, {"Content-Type": "application/xml"}


@app.get("/llms.txt")
def llms():
    text = (f"# {agent_core.BRAND}\n\n> Website audits, launch plans and page improvements to help businesses "
            f"get found on Google and in AI answers.\n\n## Key pages\n\n- [{agent_core.BRAND}]({SITE_URL}/)\n")
    return text, 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.get("/health")
def health():
    return {"ok": True, "configured": bool(ACCESS_CODE and db.configured() and os.environ.get("GEMINI_API_KEY"))}


@app.post("/api/start")
@accounts.login_required
def start():
    if not os.environ.get("GEMINI_API_KEY"):
        return jsonify(error="Server not configured: set GEMINI_API_KEY."), 503
    user = g.user
    now = time.time()
    with LOCK:
        clean_jobs()
        q = RECENT[user["id"]]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= MAX_JOBS_PER_HOUR:
            return jsonify(error="Hourly limit reached. Try again later."), 429
        running = [j for j in JOBS.values() if j["status"] == "running"]
        if len(running) >= MAX_RUNNING or any(j["owner"] == user["id"] for j in running):
            return jsonify(error="A report is still running. Try again in a minute."), 429

        data = request.get_json(silent=True) or {}
        mode = data.get("mode")
        client = (data.get("client") or "").strip()[:100]
        try:
            if mode in ("audit", "rewrite"):
                p = {"url": norm_url(data.get("url"))}
            elif mode in ("research", "launch"):
                business = (data.get("business") or "").strip()[:400]
                if len(business) < 8:
                    raise ValueError("Describe the business: what it does and where")
                url = norm_url(data["url"]) if (data.get("url") or "").strip() and mode == "research" else "(none yet)"
                p = {"business": business, "url": url}
            elif mode == "track" and not TRACK_ENABLED:
                raise ValueError("Track is coming soon")
            elif mode == "track":
                brand = (data.get("brand") or "").strip()[:100]
                domain = (data.get("domain") or "").strip().lower().replace("https://", "").replace("http://", "").split("/")[0][:100]
                prompts = [l.strip()[:200] for l in (data.get("prompts") or "").splitlines() if l.strip()][:8]
                if not brand or not prompts:
                    raise ValueError("Enter the brand name and at least one question")
                p = {"brand": brand, "domain": domain, "prompts": prompts}
            else:
                raise ValueError("Unknown mode")
        except ValueError as e:
            return jsonify(error=str(e)), 400
        p["client"] = client

        accounts.reclaim(user["id"])
        usage = db.rpc("use_credit", p_account=user["id"], p_mode=mode)
        if not usage:
            return jsonify(error="You have no reports left. Buy more above to continue.", no_credits=True), 402

        jid = uuid.uuid4().hex
        JOBS[jid] = {"owner": user["id"], "usage": usage, "status": "running", "progress": [], "report": None, "scores": None, "error": None, "created": now}
        q.append(now)
        track_usage(usage, True)
        if not BEAT:
            BEAT.append(threading.Thread(target=heartbeat_loop, daemon=True))
            BEAT[0].start()

    threading.Thread(target=worker, args=(jid, mode, p), daemon=True).start()
    return jsonify(id=jid)


@app.get("/api/status/<jid>")
@accounts.login_required
def status(jid):
    job = JOBS.get(jid)
    if not job or job["owner"] != g.user["id"]:
        return jsonify(error="This report is no longer available. If you never received it, your credit "
                             "will be returned in a few minutes. Refresh the page to check."), 404
    state = job["status"]  # read once: the report can finish while this request is being answered
    if state == "done" and not job.get("settled"):
        with TRACK:
            job["delivered"] = True
            job["settled"] = track_usage(job["usage"], False)
    return jsonify(status=state, progress=job["progress"][-6:], report=job["report"],
                   scores=job["scores"], error=job["error"])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
