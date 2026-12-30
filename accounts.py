"""Accounts, free quota, access codes and the admin API.

New users get 3 free reports. To get more they send a request; the admin approves it, which creates a
single-use access code tied to that account. The admin password is the APP_PASSWORD setting."""
import hashlib
import os
import hmac
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from functools import wraps

from flask import Blueprint, g, jsonify, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import requests

import db

bp = Blueprint("accounts", __name__)
ADMIN_PASSWORD = ""  # set by app.py
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I/L
DUMMY_HASH = generate_password_hash("not-a-real-password")
ATTEMPTS, LOCK = defaultdict(deque), threading.Lock()
PUBLIC_FIELDS = "id,email,name,whatsapp,credits,disabled"


def client_ip():
    ip = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For") or request.remote_addr
    return (ip or "").split(",")[0].strip()


def too_many(key, limit=8, window=900):
    """Count an attempt and say whether this key has used up its allowance."""
    now = time.time()
    with LOCK:
        q = ATTEMPTS[key]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return True
        q.append(now)
    return False


def err(message, status=400):
    return jsonify(error=message), status


def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def text(data, key, limit):
    return str(data.get(key) or "").strip()[:limit]


def session_stamp(password_hash):
    """Changes whenever the password does, which signs out older sessions."""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


def code_hash(code):
    return hashlib.sha256(re.sub(r"[^A-Z0-9]", "", code.upper()).encode()).hexdigest()


def new_code(credits, account_id=None):
    chars = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
    code = f"CTB-{chars[:4]}-{chars[4:8]}-{chars[8:]}"
    db.insert("access_codes", {"code_hash": code_hash(code), "credits": credits, "account_id": account_id})
    return code


def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    rows = db.select("accounts", PUBLIC_FIELDS + ",password_hash", id=uid)
    if not rows or rows[0]["disabled"] or session.get("v") != session_stamp(rows[0]["password_hash"]):
        session.pop("uid", None)
        return None
    return rows[0]


def login_required(f):
    @wraps(f)
    def wrapped(*a, **k):
        g.user = current_user()
        if not g.user:
            return err("Please log in.", 401)
        return f(*a, **k)
    return wrapped


def admin_required(f):
    @wraps(f)
    def wrapped(*a, **k):
        if not (ADMIN_PASSWORD and session.get("admin") == session_stamp(ADMIN_PASSWORD)):
            return err("Admin login needed.", 401)
        return f(*a, **k)
    return wrapped


def sign_in(uid, password_hash):
    session.permanent = True
    session["uid"], session["v"] = uid, session_stamp(password_hash)


def public(user):
    pending = db.select("code_requests", "id", account_id=user["id"], status="pending")
    return {"email": user["email"], "name": user["name"], "whatsapp": user["whatsapp"],
            "credits": user["credits"], "pending_request": bool(pending)}


def clean_phone(value):
    digits = re.sub(r"\D", "", value)
    if value and not 7 <= len(digits) <= 15:
        raise ValueError("Enter a valid WhatsApp number, or leave it empty.")
    return digits


# ---- user API ----
@bp.post("/api/signup")
def signup():
    d = body()
    email, password = text(d, "email", 200).lower(), str(d.get("password") or "")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]{2,}", email):
        return err("Enter a valid email address.")
    if not 8 <= len(password) <= 128:
        return err("Password must be at least 8 characters.")
    try:
        phone = clean_phone(text(d, "whatsapp", 30))
    except ValueError as e:
        return err(str(e))
    if too_many(("signup", client_ip()), limit=6, window=3600):
        return err("Too many attempts. Try again later.", 429)
    password_hash = generate_password_hash(password)
    ip_hash = hashlib.sha256(client_ip().encode()).hexdigest()
    result = db.rpc("signup", p_email=email, p_hash=password_hash, p_name=text(d, "name", 100),
                    p_whatsapp=phone, p_ip=ip_hash)
    if result == "exists":
        return err("That email already has an account. Log in instead.", 409)
    if result in ("ip_limit", "day_limit"):
        return err("New sign-ups are limited right now. Please try again tomorrow.", 429)
    sign_in(result, password_hash)
    return jsonify(ok=True)


@bp.post("/api/login")
def login():
    d = body()
    email, password = text(d, "email", 200).lower(), str(d.get("password") or "")[:128]
    if too_many(("login-ip", client_ip()), limit=20) or too_many(("login", email)):
        return err("Too many attempts. Wait 15 minutes and try again.", 429)
    rows = db.select("accounts", "id,password_hash,disabled", email=email) if email else []
    ok = check_password_hash(rows[0]["password_hash"] if rows else DUMMY_HASH, password)
    if not (rows and ok) or rows[0]["disabled"]:
        return err("Wrong email or password.", 401)
    sign_in(rows[0]["id"], rows[0]["password_hash"])
    return jsonify(ok=True)


@bp.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


def reclaim(account_id):
    """Give back credits for reports that were lost when the server restarted."""
    try:
        return db.rpc("reclaim_lost", p_account=account_id)
    except db.DbError as e:
        print(f"reclaim failed: {e}", flush=True)
        return 0


@bp.get("/api/me")
def me():
    user = current_user()
    if user and reclaim(user["id"]):
        user = current_user()
    return jsonify(user=public(user) if user else None)


def whatsapp_alert(message):
    """Ping the owner on WhatsApp through CallMeBot. Never raises; alerts are best-effort."""
    phone = os.environ.get("CALLMEBOT_PHONE", "").strip().lstrip("+")
    key = os.environ.get("CALLMEBOT_APIKEY", "").strip()
    if not phone or not key:
        return

    def send():
        try:
            requests.get("https://api.callmebot.com/whatsapp.php",
                         params={"phone": phone, "text": message, "apikey": key}, timeout=15)
        except requests.RequestException:
            pass
    threading.Thread(target=send, daemon=True).start()


@bp.post("/api/request-code")
@login_required
def request_code():
    if db.select("code_requests", "id", account_id=g.user["id"], status="pending"):
        return err("You already have a request waiting.", 409)
    db.insert("code_requests", {"account_id": g.user["id"], "message": text(body(), "message", 300)})
    whatsapp_alert("Citable: new code request waiting. Approve it at https://citable-c64u.onrender.com/admin")
    return jsonify(ok=True)


@bp.post("/api/track-interest")
@login_required
def track_interest():
    """Someone tapped the coming-soon Track tab."""
    if not too_many(("track-interest", g.user["id"]), limit=10):
        db.insert("track_clicks", {"account_id": g.user["id"]})
    return jsonify(ok=True)


@bp.post("/api/redeem")
@login_required
def redeem():
    if too_many(("redeem", g.user["id"])):
        return err("Too many attempts. Wait 15 minutes and try again.", 429)
    added = db.rpc("redeem_code", p_account=g.user["id"], p_hash=code_hash(text(body(), "code", 40)))
    if not added:
        return err("That code is not valid for this account, or was already used.")
    return jsonify(added=added)


def password_matches(user, password):
    return not too_many(("password", user["id"])) and check_password_hash(user["password_hash"], password)


@bp.post("/api/account")
@login_required
def edit_account():
    d = body()
    try:
        values = {"name": text(d, "name", 100), "whatsapp": clean_phone(text(d, "whatsapp", 30))}
    except ValueError as e:
        return err(str(e))
    new = str(d.get("new_password") or "")
    if new:
        if not 8 <= len(new) <= 128:
            return err("New password must be at least 8 characters.")
        if not password_matches(g.user, str(d.get("password") or "")[:128]):
            return err("Your current password is wrong.", 403)
        values["password_hash"] = generate_password_hash(new)
    db.update("accounts", values, id=g.user["id"])
    if new:
        sign_in(g.user["id"], values["password_hash"])
    return jsonify(ok=True)


@bp.post("/api/account/delete")
@login_required
def delete_account():
    if not password_matches(g.user, str(body().get("password") or "")[:128]):
        return err("Your password is wrong.", 403)
    db.delete("accounts", id=g.user["id"])
    session.clear()
    return jsonify(ok=True)


# ---- admin ----
@bp.get("/admin")
def admin_page():
    return render_template("admin.html")


@bp.post("/api/admin/login")
def admin_login():
    if too_many(("admin", client_ip()), limit=5) or too_many("admin-all", limit=30):
        return err("Too many attempts. Wait 15 minutes and try again.", 429)
    if not (ADMIN_PASSWORD and hmac.compare_digest(str(body().get("password") or "").encode(), ADMIN_PASSWORD.encode())):
        return err("Wrong admin password.", 401)
    session["admin"] = session_stamp(ADMIN_PASSWORD)
    return jsonify(ok=True)


@bp.post("/api/admin/logout")
def admin_logout():
    session.pop("admin", None)
    return jsonify(ok=True)


@bp.get("/api/admin/overview")
@admin_required
def overview():
    users = db.select("accounts", PUBLIC_FIELDS + ",created_at", order="created_at.desc", limit=200)
    by_id = {u["id"]: u for u in users}
    requests_ = db.select("code_requests", "id,account_id,message,created_at", order="created_at.asc", status="pending")
    for r in requests_:
        user = by_id.get(r["account_id"]) or (db.select("accounts", PUBLIC_FIELDS, id=r["account_id"]) or [{}])[0]
        r.update(email=user.get("email", ""), name=user.get("name", ""), whatsapp=user.get("whatsapp", ""))
    try:
        interest = db.rpc("track_interest") or []
    except db.DbError as e:
        print(f"track interest: {e}", flush=True)
        interest = []
    return jsonify(users=users, requests=requests_, track_interest=interest)


def credit_amount(d):
    try:
        n = int(d.get("credits"))
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= 1000:
        raise ValueError("Enter a number of reports from 1 to 1000.")
    return n


@bp.post("/api/admin/code")
@admin_required
def admin_code():
    """With request_id: approve that request. Without: a code anyone can redeem once."""
    d = body()
    try:
        n = credit_amount(d)
    except ValueError as e:
        return err(str(e))
    if d.get("request_id") is None:
        return jsonify(code=new_code(n), whatsapp="")
    rows = db.select("code_requests", "id,account_id", id=int(d["request_id"]), status="pending")
    if not rows:
        return err("That request was already handled.", 409)
    user = db.select("accounts", "whatsapp", id=rows[0]["account_id"])
    code = new_code(n, rows[0]["account_id"])
    db.update("code_requests", {"status": "approved"}, id=rows[0]["id"])
    return jsonify(code=code, whatsapp=user[0]["whatsapp"] if user else "")


@bp.post("/api/admin/decline")
@admin_required
def admin_decline():
    db.update("code_requests", {"status": "declined"}, id=int(body().get("request_id") or 0), status="pending")
    return jsonify(ok=True)


@bp.post("/api/admin/user")
@admin_required
def admin_user():
    d = body()
    uid, action = text(d, "id", 40), d.get("action")
    if not re.fullmatch(r"[0-9a-f-]{36}", uid):
        return err("Unknown user.")
    if action in ("disable", "enable"):
        db.update("accounts", {"disabled": action == "disable"}, id=uid)
        return jsonify(ok=True)
    if action == "reset":
        temp = secrets.token_urlsafe(9)
        db.update("accounts", {"password_hash": generate_password_hash(temp)}, id=uid)
        return jsonify(password=temp)
    return err("Unknown action.")
