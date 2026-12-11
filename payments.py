"""Paystack checkout. Prices are set here on the server; credits are added only after Paystack itself
confirms the payment (webhook, or the check made when the buyer returns)."""
import hashlib
import hmac
import os
import secrets

import requests
from flask import Blueprint, g, jsonify, request

import db
from accounts import body, err, login_required, text, too_many

bp = Blueprint("payments", __name__)
KEY = os.environ.get("PAYSTACK_SECRET_KEY", "")
API = "https://api.paystack.co"
SITE_URL = ""  # set by app.py
PACKS = {  # change prices here
    "one": {"label": "1 report", "naira": 5000, "credits": 1},
    "ten": {"label": "10 reports", "naira": 35000, "credits": 10},
}


class PaystackError(Exception):
    pass


def paystack(method, path, **kwargs):
    try:
        r = requests.request(method, API + path, headers={"Authorization": f"Bearer {KEY}"}, timeout=20, **kwargs)
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        raise PaystackError(f"{type(e).__name__}")
    if r.status_code >= 300 or not data.get("status"):
        raise PaystackError(f"{r.status_code}: {str(data.get('message'))[:200]}")
    return data["data"]


def settle(reference):
    """Ask Paystack about a payment and add the credits if it succeeded. Safe to call repeatedly."""
    rows = db.select("payments", "reference,amount_kobo,status", reference=reference)
    if not rows:
        return "unknown"
    if rows[0]["status"] == "paid":
        return "paid"
    tx = paystack("GET", f"/transaction/verify/{reference}")  # reference comes from our own table
    if tx.get("status") != "success" or tx.get("currency") != "NGN" or tx.get("amount") != rows[0]["amount_kobo"]:
        return "pending"
    db.rpc("complete_payment", p_reference=reference, p_amount=tx["amount"])
    return "paid"


@bp.errorhandler(PaystackError)
def paystack_problem(e):
    print(f"paystack: {e}", flush=True)
    return err("The payment service did not respond. Please try again in a moment.", 502)


@bp.get("/api/packs")
def packs():
    return jsonify(packs=[{"id": k, **v} for k, v in PACKS.items()] if KEY else [])


@bp.post("/api/checkout")
@login_required
def checkout():
    pack = text(body(), "pack", 20)
    if not KEY or pack not in PACKS:
        return err("That package is not available.")
    if too_many(("checkout", g.user["id"]), limit=10):
        return err("Too many attempts. Wait 15 minutes and try again.", 429)
    p = PACKS[pack]
    reference = "ctb-" + secrets.token_hex(12)
    amount = p["naira"] * 100  # Paystack counts in kobo
    db.insert("payments", {"reference": reference, "account_id": g.user["id"], "pack": pack,
                           "amount_kobo": amount, "credits": p["credits"]})
    tx = paystack("POST", "/transaction/initialize", json={
        "email": g.user["email"], "amount": amount, "currency": "NGN", "reference": reference,
        "callback_url": f"{SITE_URL}/"})
    return jsonify(url=tx["authorization_url"])


@bp.post("/api/payment/verify")
@login_required
def verify():
    reference = text(body(), "reference", 60)
    if not KEY or not db.select("payments", "reference", reference=reference, account_id=g.user["id"]):
        return err("Payment not found.", 404)
    return jsonify(status=settle(reference))


@bp.post("/api/paystack/webhook")
def webhook():
    expected = hmac.new(KEY.encode(), request.get_data(), hashlib.sha512).hexdigest()
    sent = request.headers.get("x-paystack-signature", "")
    if not (KEY and hmac.compare_digest(expected.encode(), sent.encode())):
        return err("Bad signature.", 401)
    event = body()
    if event.get("event") == "charge.success":
        # an error here returns non-200, so Paystack sends the event again later
        settle(str((event.get("data") or {}).get("reference") or "")[:60])
    return jsonify(ok=True)
