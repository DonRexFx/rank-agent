"""Offline tests: a fake website exercises the real crawler + scoring; Gemini is stubbed.
Run: python test_app.py"""
import datetime
import os
import sys
import time

os.environ["APP_PASSWORD"] = "secret123"
os.environ["GEMINI_API_KEY"] = "test-key"
os.environ["SUPABASE_URL"] = "https://db.test"
os.environ["SUPABASE_SERVICE_KEY"] = "test-db-key"
os.environ["PAYSTACK_SECRET_KEY"] = "sk_test_fake"

import agent_core  # noqa: E402
import app as webapp  # noqa: E402
import gemini  # noqa: E402
import scoring  # noqa: E402
import tools  # noqa: E402
import tracker  # noqa: E402

GOOD = """<html lang="en"><head><title>Sweet Crumbs Bakery | Custom Cakes in Yaba, Lagos</title>
<meta name="description" content="Custom birthday and wedding cakes, small chops and delivery across Lagos mainland. Order on WhatsApp today.">
<meta name="viewport" content="width=device-width"><link rel="canonical" href="https://crumbs.test/">
<meta property="og:title" content="Sweet Crumbs"><meta property="og:site_name" content="Sweet Crumbs Bakery">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Bakery","name":"Sweet Crumbs"}</script></head>
<body><h1>Custom cakes in Lagos</h1><h2>How much does a custom cake cost?</h2><h2>Do you deliver?</h2>
<p>%s</p><a href="/about">About</a><a href="/contact">Contact</a><a href="tel:+2348012345678">Call</a>
<img src="a.jpg" alt="cake"></body></html>""" % ("cake " * 450)
BARE = "<html><head><title>x</title></head><body><p>hi</p></body></html>"


class FakeResp:
    def __init__(self, text, status=200, url="https://crumbs.test/"):
        self.text, self.status_code, self.url = text, status, url
        self.headers, self.is_redirect = {}, False
        self.elapsed = datetime.timedelta(seconds=0.4)


def fake_get(url, max_redirects=5):
    path = url.split("crumbs.test", 1)[-1]
    if path in ("", "/"):
        return FakeResp(GOOD, url=url)
    if path == "/robots.txt":
        return FakeResp("User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n")
    if path == "/sitemap.xml":
        return FakeResp("<urlset><loc>https://crumbs.test/</loc><loc>https://crumbs.test/about</loc></urlset>")
    if path == "/llms.txt":
        return FakeResp("", status=404)
    return FakeResp(BARE, url=url)


tools._get = fake_get
tools.assert_public_url = lambda u: None
webapp.assert_public_url = lambda u: None
CALLS = []


def fake_generate(prompt, system=None, search=False, **kw):
    CALLS.append({"search": search, "prompt": prompt})
    return {"text": "## Executive summary\nStub advice.", "sources": [{"title": "rival.com", "uri": "https://x/redirect1"}]}


gemini.generate = agent_core.generate = tracker.generate = fake_generate
tracker.time.sleep = lambda s: None


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        sys.exit(1)


# ---- engine ----
site = tools.crawl_site("https://crumbs.test/")
check("crawler found homepage + sitemap pages", len(site["pages"]) >= 2)
check("robots parsing flags GPTBot", "GPTBot" in site["files"]["ai_bots_blocked"])
check("llms.txt missing detected", site["files"]["llms_txt_found"] is False)
sc = scoring.score_site(site)
check("scores in range", 0 <= sc["overall"] <= 100 and all(0 <= v <= 100 for v in sc["categories"].values()))
check("good site scores higher on-page than bare page",
      scoring.score_site({"pages": [site["pages"][0]], "files": site["files"], "base": site["base"]})["categories"]["On-page SEO"] >
      scoring.score_site({"pages": [tools.analyze_html(BARE, "https://crumbs.test/")], "files": site["files"], "base": site["base"]})["categories"]["On-page SEO"])
check("name guessed from og:site_name", scoring.guess_name(site["pages"][0]) == "Sweet Crumbs Bakery")
check("llms.txt generated", "# Sweet Crumbs Bakery" in scoring.make_llms_txt(site))
check("jsonld uses phone found", "+2348012345678" in scoring.make_jsonld(site))

out = agent_core.run_audit("https://crumbs.test/", client="Mama Tee")
check("audit report has score, files, client", "Overall score" in out["report"] and "llms.txt" in out["report"] and "Mama Tee" in out["report"])
check("audit made exactly one model call", len(CALLS) == 1 and CALLS[0]["search"] is False)

# ---- tracker ----
res = tracker.track(["Best cake in Lagos?", "Who delivers cakes?"], "Sweet Crumbs", "crumbs.test")
md = tracker.tracking_markdown("Sweet Crumbs", "crumbs.test", res)
check("tracker lists rival sources", "rival.com" in md and "0 of 2" in md)

# ---- fake database (the real SQL functions were checked separately in Postgres) ----
import uuid

import accounts
import db

TABLES = {"accounts": [], "access_codes": [], "code_requests": [], "usage": [], "payments": [], "track_clicks": []}


def _match(table, eq):
    return [r for r in TABLES[table] if all(str(r.get(k)) == str(v) for k, v in eq.items())]


def fake_select(table, columns="*", order=None, limit=500, **eq):
    return [dict(r) for r in _match(table, eq)]


def fake_insert(table, row):
    row = dict(row)
    row.setdefault("id", len(TABLES[table]) + 1)
    if table == "payments":
        row.setdefault("status", "pending")
    if table == "code_requests":
        row.setdefault("status", "pending")
    TABLES[table].append(row)


def fake_update(table, values, **eq):
    for r in _match(table, eq):
        r.update(values)


def fake_delete(table, **eq):
    for r in _match(table, eq):
        TABLES[table].remove(r)


def fake_rpc(name, **a):
    if name == "signup":
        if _match("accounts", {"email": a["p_email"]}):
            return "exists"
        uid = str(uuid.uuid4())
        fake_insert("accounts", {"id": uid, "email": a["p_email"], "password_hash": a["p_hash"], "name": a["p_name"],
                                 "whatsapp": a["p_whatsapp"], "credits": 3, "disabled": False})
        return uid
    if name == "use_credit":
        user = _match("accounts", {"id": a["p_account"]})[0]
        if user["credits"] < 1:
            return None
        user["credits"] -= 1
        fake_insert("usage", {"account_id": user["id"], "refunded": False})
        return len(TABLES["usage"])
    if name == "refund_credit":
        row = TABLES["usage"][a["p_usage"] - 1]
        if not row["refunded"]:
            row["refunded"] = True
            _match("accounts", {"id": row["account_id"]})[0]["credits"] += 1
    if name == "track_usage":
        row = TABLES["usage"][a["p_usage"] - 1]
        if not row["refunded"]:
            row["heartbeat"] = time.time() if a["p_running"] else None
    if name == "reclaim_lost":
        lost = [r for r in _match("usage", {"account_id": a["p_account"], "refunded": False})
                if r.get("heartbeat") and r["heartbeat"] < time.time() - 180]
        for r in lost:
            r["refunded"], r["heartbeat"] = True, None
            _match("accounts", {"id": r["account_id"]})[0]["credits"] += 1
        return len(lost)
    if name == "track_interest":
        return [{"week": "2026-12-28", "clicks": len(TABLES["track_clicks"]), "people": 1}]
    if name == "complete_payment":
        for p in _match("payments", {"reference": a["p_reference"], "status": "pending", "amount_kobo": a["p_amount"]}):
            p["status"] = "paid"
            _match("accounts", {"id": p["account_id"]})[0]["credits"] += p["credits"]
            return p["credits"]
        return 0
    if name == "redeem_code":
        for c in _match("access_codes", {"code_hash": a["p_hash"]}):
            if not c.get("used") and c["account_id"] in (None, a["p_account"]):
                c["used"] = True
                _match("accounts", {"id": a["p_account"]})[0]["credits"] += c["credits"]
                return c["credits"]
        return 0


db.select, db.insert, db.update, db.delete, db.rpc = fake_select, fake_insert, fake_update, fake_delete, fake_rpc


# ---- API ----
def client():
    c = webapp.app.test_client()
    c.environ_base["wsgi.url_scheme"] = "https"
    return c


def post(c, path, data=None):
    return c.post(path, json=data or {}, base_url="https://app.test")


def get(c, path):
    return c.get(path, base_url="https://app.test")


def credits(c):
    return get(c, "/api/me").get_json()["user"]["credits"]


def wait(c, jid):
    deadline = time.monotonic() + 20  # time.sleep is stubbed above, so wait by the clock
    while time.monotonic() < deadline:
        j = get(c, f"/api/status/{jid}").get_json()
        if j["status"] != "running":
            return j
    raise AssertionError("job timed out")


def run(c, payload):
    r = post(c, "/api/start", payload)
    return wait(c, r.get_json()["id"]) if r.status_code == 200 else r


LAUNCH = {"mode": "launch", "business": "Bakery in Yaba, Lagos"}
user, other, admin = client(), client(), client()
check("index page served with brand", b"Rank Agent" in user.get("/").data)
check("health ok", user.get("/health").get_json()["configured"])
check("no login -> 401", post(user, "/api/start", LAUNCH).status_code == 401)
check("form posts from other sites refused", user.post("/api/login", data={"email": "a"}).status_code == 415)
check("short password refused", post(user, "/api/signup", {"email": "a@b.co", "password": "short"}).status_code == 400)
check("signup works", post(user, "/api/signup", {"email": "Ada@b.co", "password": "password123", "whatsapp": "+234 801 234 5678"}).status_code == 200)
check("password is hashed", "password123" not in TABLES["accounts"][0]["password_hash"])
check("3 free reports", credits(user) == 3)
check("duplicate email refused", post(other, "/api/signup", {"email": "ada@b.co", "password": "password123"}).status_code == 409)
cookie = post(other, "/api/login", {"email": "ada@b.co", "password": "password123"}).headers["Set-Cookie"]
check("cookie is HttpOnly, Secure, SameSite", all(x in cookie for x in ("HttpOnly", "Secure", "SameSite=Lax")))
check("wrong password -> 401", post(client(), "/api/login", {"email": "ada@b.co", "password": "nope-nope"}).status_code == 401)

check("bad mode -> 400, no charge", post(user, "/api/start", {"mode": "zzz"}).status_code == 400 and credits(user) == 3)
j = run(user, {"mode": "audit", "url": "crumbs.test", "client": "Mama Tee"})
check("audit job done, one credit used", j["status"] == "done" and "Overall score" in j["report"] and credits(user) == 2)
post(other, "/api/signup", {"email": "eve@b.co", "password": "password123"})
jid = post(user, "/api/start", LAUNCH).get_json()["id"]
check("another user cannot read the report", get(other, f"/api/status/{jid}").status_code == 404)
check("launch job done", wait(user, jid)["status"] == "done" and credits(user) == 1)


def boom(*a, **k):
    raise gemini.GeminiError("Free Gemini limit reached for now.")


agent_core.generate = boom
j = run(user, LAUNCH)
check("failed report is refunded", j["status"] == "error" and credits(user) == 1)
agent_core.generate = fake_generate
check("research job done", run(user, {"mode": "research", "business": "Bakery in Yaba, Lagos"})["status"] == "done")
r = post(user, "/api/start", LAUNCH)
check("no credits -> 402", r.status_code == 402 and credits(user) == 0)

# ---- lost reports ----
check("delivered reports are settled", not any(r.get("heartbeat") for r in TABLES["usage"] if not r["refunded"]))
lost = client()
post(lost, "/api/signup", {"email": "lost@test.io", "password": "password123"})
jid = post(lost, "/api/start", LAUNCH).get_json()["id"]
deadline = time.monotonic() + 20
while webapp.JOBS[jid]["status"] == "running" and time.monotonic() < deadline:
    pass
check("undelivered report keeps its mark", TABLES["usage"][-1].get("heartbeat") and credits(lost) == 2)
webapp.JOBS.clear()  # the server restarts
TABLES["usage"][-1]["heartbeat"] -= 600
check("lost report is refunded once", credits(lost) == 3 and credits(lost) == 3)
for p in ("terms", "privacy", "refunds", "contact"):
    check(f"/{p} page loads", get(lost, f"/{p}").status_code == 200)

post(lost, "/api/account/delete", {"password": "password123"})

# ---- Track is coming soon ----
fan = client()
post(fan, "/api/signup", {"email": "fan@test.io", "password": "password123"})
r = post(fan, "/api/start", {"mode": "track", "brand": "Acme", "prompts": "best cake?"})
check("track is closed and costs nothing", r.status_code == 400 and credits(fan) == 3)
check("tap on Track is counted", post(fan, "/api/track-interest").status_code == 200 and len(TABLES["track_clicks"]) == 1)
check("tap needs login", post(client(), "/api/track-interest").status_code == 401)
check("page marks Track as coming soon", b'data-soon="1"' in get(fan, "/").data)
post(fan, "/api/account/delete", {"password": "password123"})

# ---- payments ----
import hashlib
import hmac
import json

import payments

PAID = {}


def fake_paystack(method, path, **kw):
    if path == "/transaction/initialize":
        PAID[kw["json"]["reference"]] = {"status": "abandoned", "amount": kw["json"]["amount"], "currency": "NGN"}
        return {"authorization_url": "https://checkout.test/x"}
    return PAID[path.rsplit("/", 1)[1]]


payments.paystack = fake_paystack
check("packs priced on the server", [p["naira"] for p in get(user, "/api/packs").get_json()["packs"]] == [5000, 35000])
check("checkout returns Paystack link", post(user, "/api/checkout", {"pack": "ten", "naira": 1}).get_json()["url"].startswith("https://checkout"))
ref = TABLES["payments"][0]["reference"]
check("amount in kobo", TABLES["payments"][0]["amount_kobo"] == 3500000)
check("unpaid gives nothing", post(user, "/api/payment/verify", {"reference": ref}).get_json()["status"] == "pending" and credits(user) == 0)
check("others cannot check my payment", post(other, "/api/payment/verify", {"reference": ref}).status_code == 404)


def hook(signature_key):
    raw = json.dumps({"event": "charge.success", "data": {"reference": ref}}).encode()
    sig = hmac.new(signature_key, raw, hashlib.sha512).hexdigest()
    return client().post("/api/paystack/webhook", data=raw, content_type="application/json",
                         headers={"x-paystack-signature": sig}, base_url="https://app.test")


check("forged webhook refused", hook(b"wrong").status_code == 401)
PAID[ref].update(status="success", amount=100)
check("wrong amount gives nothing", hook(b"sk_test_fake").status_code == 200 and credits(user) == 0)
PAID[ref]["amount"] = 3500000
check("webhook adds reports", hook(b"sk_test_fake").status_code == 200 and credits(user) == 10)
hook(b"sk_test_fake")
post(user, "/api/payment/verify", {"reference": ref})
check("credited only once", credits(user) == 10)
TABLES["accounts"][0]["credits"] = 0

# ---- access codes ----
import accounts as _acc
_sent = []
class _R:  # fake CallMeBot
    @staticmethod
    def get(url, params=None, timeout=None):
        _sent.append((url, params))
os.environ["CALLMEBOT_PHONE"] = "+2348000000000"; os.environ["CALLMEBOT_APIKEY"] = "k123"
_real_requests = _acc.requests; _acc.requests = type("M", (), {"get": _R.get, "RequestException": Exception})
check("request a code", post(user, "/api/request-code", {"message": "10 please"}).status_code == 200)
time.sleep(0) ; import threading as _t
for _th in _t.enumerate():
    if _th is not _t.current_thread() and _th.daemon: _th.join(2)
check("whatsapp alert sent without user details", len(_sent) == 1 and _sent[0][1]["phone"] == "2348000000000" and "admin" in _sent[0][1]["text"] and "10 please" not in _sent[0][1]["text"])
_acc.requests = _real_requests
check("only one request waiting", post(user, "/api/request-code", {}).status_code == 409)
check("users cannot reach admin", get(user, "/api/admin/overview").status_code == 401 and post(user, "/api/admin/code", {"credits": 5}).status_code == 401)
check("wrong admin password", post(admin, "/api/admin/login", {"password": "nope"}).status_code == 401)
check("admin login", post(admin, "/api/admin/login", {"password": "secret123"}).status_code == 200)
req = get(admin, "/api/admin/overview").get_json()["requests"][0]
r = post(admin, "/api/admin/code", {"request_id": req["id"], "credits": 10}).get_json()
code = r["code"]
check("approval makes a code for WhatsApp", code.startswith("CTB-") and r["whatsapp"] == "2348012345678")
check("code is stored hashed", code not in str(TABLES["access_codes"]))
check("same request cannot be approved twice", post(admin, "/api/admin/code", {"request_id": req["id"], "credits": 10}).status_code == 409)
check("code is tied to its account", post(other, "/api/redeem", {"code": code}).status_code == 400)
check("redeem adds reports (spacing and case ignored)", post(user, "/api/redeem", {"code": code.lower().replace("-", " ")}).get_json()["added"] == 10 and credits(user) == 10)
check("code works once", post(user, "/api/redeem", {"code": code}).status_code == 400)
sold = post(admin, "/api/admin/code", {"credits": 2}).get_json()["code"]
check("unassigned code can be sold", post(other, "/api/redeem", {"code": sold}).get_json()["added"] == 2)

# ---- account management ----
check("password change needs current one", post(user, "/api/account", {"new_password": "brandnew123", "password": "bad"}).status_code == 403)
check("password change works", post(user, "/api/account", {"name": "Ada", "new_password": "brandnew123", "password": "password123"}).status_code == 200)
check("still signed in here", get(user, "/api/me").get_json()["user"]["name"] == "Ada")
uid = TABLES["accounts"][0]["id"]
temp = post(admin, "/api/admin/user", {"id": uid, "action": "reset"}).get_json()["password"]
check("admin reset signs old sessions out", get(user, "/api/me").get_json()["user"] is None)
check("temporary password works", post(user, "/api/login", {"email": "ada@b.co", "password": temp}).status_code == 200)
post(admin, "/api/admin/user", {"id": uid, "action": "disable"})
check("disabled user is shut out", post(user, "/api/start", LAUNCH).status_code == 401)
post(admin, "/api/admin/user", {"id": uid, "action": "enable"})
check("log in again after enable", post(user, "/api/login", {"email": "ada@b.co", "password": temp}).status_code == 200)
check("delete account", post(user, "/api/account/delete", {"password": temp}).status_code == 200 and len(TABLES["accounts"]) == 1)

accounts.ATTEMPTS.clear()
codes = [post(client(), "/api/login", {"email": "eve@b.co", "password": "wrong-pass"}).status_code for _ in range(10)]
check("password guessing is throttled", codes[-1] == 429)
print("ALL TESTS PASSED")
