"""Tiny Supabase (PostgREST) client. The secret key stays on the server; the browser never sees it."""
import os

import requests

URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")


class DbError(Exception):
    pass


def configured():
    return bool(URL and KEY)


def _call(method, path, params=None, body=None):
    headers = {"apikey": KEY, "Content-Type": "application/json", "Prefer": "return=representation"}
    if KEY.startswith("eyJ"):  # legacy service_role keys are JWTs and also go in Authorization
        headers["Authorization"] = f"Bearer {KEY}"
    try:
        r = requests.request(method, f"{URL}/rest/v1/{path}", params=params, json=body, headers=headers, timeout=20)
    except requests.RequestException as e:
        raise DbError(f"database unreachable: {type(e).__name__}")
    if r.status_code >= 300:
        raise DbError(f"database error {r.status_code}: {r.text[:200]}")
    return r.json() if r.text else None


def rpc(name, **args):
    return _call("POST", f"rpc/{name}", body=args)


def select(table, columns="*", order=None, limit=500, **eq):
    params = {"select": columns, "limit": limit, **{k: f"eq.{v}" for k, v in eq.items()}}
    if order:
        params["order"] = order
    return _call("GET", table, params=params)


def insert(table, row):
    return _call("POST", table, body=row)


def update(table, values, **eq):
    assert eq, "refusing to update every row"
    return _call("PATCH", table, params={k: f"eq.{v}" for k, v in eq.items()}, body=values)


def delete(table, **eq):
    assert eq, "refusing to delete every row"
    return _call("DELETE", table, params={k: f"eq.{v}" for k, v in eq.items()})
