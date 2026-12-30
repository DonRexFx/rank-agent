"""Trust pages: terms, privacy, refunds and contact. Contact details come from the server settings."""
import os
import re

from flask import Blueprint, render_template

bp = Blueprint("legal", __name__)
PAGES = {"terms": "Terms of Use", "privacy": "Privacy Policy", "refunds": "Refund Policy", "contact": "Contact Us"}
UPDATED = "30 December 2026"


def page(name):
    return render_template("legal.html", page=name, title=PAGES[name], pages=PAGES, updated=UPDATED,
                           email=os.environ.get("SUPPORT_EMAIL", "").strip(),
                           whatsapp=re.sub(r"\D", "", os.environ.get("SUPPORT_WHATSAPP", "")))


for _name in PAGES:
    bp.add_url_rule(f"/{_name}", _name, page, defaults={"name": _name})
