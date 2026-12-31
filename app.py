"""Credit Cowboy Guide — clickable prototype (mock payments)."""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
import sqlite3
import secrets
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "data" / "guide.db"

app = Flask(__name__)
app.secret_key = os.environ.get("CC_SECRET") or os.environ.get("SECRET_KEY") or "cc-guide-dev-secret-change-me"

NAVY = "#1F2244"

SECTIONS = {
    "qas": {
        "title": "Q&As",
        "blurb": "Interview questions and how to think through them.",
        "placeholder": [
            "What Makes a Good Credit (the 5 things).",
            "Credit vs. IB on day 1.",
            "Storytelling when you broke in from a non-target.",
        ],
    },
    "paper-lbo": {
        "title": "Paper LBO",
        "blurb": "Practice template plus a step-by-step walkthrough.",
        "placeholder": [
            "Downloadable Paper LBO template (Excel).",
            "Step-by-step walkthrough of the template.",
            "Common mistakes and how interviewers catch them.",
        ],
    },
    "model-tests": {
        "title": "Model Tests",
        "blurb": "Timed drills that mirror what desks actually send.",
        "placeholder": [
            "Credit memo outline drill.",
            "Simple returns / leverage check.",
            "Industry case prompts (no sample answers yet).",
        ],
    },
    "resume-builder": {
        "title": "Resume Builder",
        "blurb": "Structure built from resumes that cleared elite screens.",
        "placeholder": [
            "Resume structure checklist.",
            "Bullet rewrite patterns (anonymized).",
            "Before / after examples (content TBD from Nate).",
        ],
    },
}


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS funnel_leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT UNIQUE,
            first_name TEXT,
            email TEXT,
            phone TEXT,
            where_now TEXT,
            school_or_title TEXT,
            hear_about TEXT,
            answers_json TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS waitlist_signups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            first_name TEXT,
            role TEXT,
            source TEXT,
            provider TEXT,
            provider_status TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            first_name TEXT,
            lead_id INTEGER,
            paid_mock INTEGER DEFAULT 0,
            created_at TEXT
        );
        """
    )
    # Safe migration: add role to waitlist_signups on older databases.
    cols = {r[1] for r in db.execute("PRAGMA table_info(waitlist_signups)").fetchall()}
    if "role" not in cols:
        db.execute("ALTER TABLE waitlist_signups ADD COLUMN role TEXT")
    db.commit()
    db.close()


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("account_id"):
            return redirect(url_for("paywall"))
        return fn(*args, **kwargs)

    return wrapper


@app.route("/")
def index():
    if session.get("account_id"):
        return redirect(url_for("home"))
    return render_template("funnel.html")


@app.route("/api/funnel", methods=["POST"])
def api_funnel():
    data = request.get_json(force=True) or {}
    sid = session.get("funnel_sid") or secrets.token_hex(16)
    session["funnel_sid"] = sid
    now = datetime.utcnow().isoformat() + "Z"

    def _clean(v):
        if v is None:
            return None
        v = str(v).strip()
        return v or None

    fields = {
        "first_name": _clean(data.get("first_name")),
        "email": _clean(data.get("email")),
        "phone": _clean(data.get("phone")),
        "where_now": _clean(data.get("where_now")),
        "school_or_title": _clean(data.get("school_or_title")),
        "hear_about": _clean(data.get("hear_about")),
    }
    answers = data.get("answers") or fields

    db = get_db()
    row = db.execute(
        "SELECT id FROM funnel_leads WHERE session_id = ?", (sid,)
    ).fetchone()
    if row:
        db.execute(
            """
            UPDATE funnel_leads SET
              first_name = COALESCE(?, first_name),
              email = COALESCE(?, email),
              phone = COALESCE(?, phone),
              where_now = COALESCE(?, where_now),
              school_or_title = COALESCE(?, school_or_title),
              hear_about = COALESCE(?, hear_about),
              answers_json = ?,
              updated_at = ?
            WHERE session_id = ?
            """,
            (
                fields["first_name"],
                fields["email"],
                fields["phone"],
                fields["where_now"],
                fields["school_or_title"],
                fields["hear_about"],
                json.dumps(answers),
                now,
                sid,
            ),
        )
    else:
        db.execute(
            """
            INSERT INTO funnel_leads
              (session_id, first_name, email, phone, where_now,
               school_or_title, hear_about, answers_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                fields["first_name"],
                fields["email"],
                fields["phone"],
                fields["where_now"],
                fields["school_or_title"],
                fields["hear_about"],
                json.dumps(answers),
                now,
                now,
            ),
        )
    db.commit()

    if fields.get("email"):
        session["lead_email"] = fields["email"]
    if fields.get("first_name"):
        session["lead_first_name"] = fields["first_name"]

    return jsonify({"ok": True, "session_id": sid})


@app.route("/paywall")
def paywall():
    if session.get("account_id"):
        return redirect(url_for("home"))
    return render_template(
        "paywall.html",
        prefill_email=session.get("lead_email", ""),
        first_name=session.get("lead_first_name", ""),
    )


@app.route("/api/account", methods=["POST"])
def api_account():
    """Create account + mock payment. Stripe Checkout hook lives here later."""
    data = request.get_json(force=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    mock_pay = bool(data.get("mock_pay", True))

    if not email or "@" not in email:
        return jsonify({"ok": False, "error": "Enter a valid email."}), 400
    if len(password) < 6:
        return jsonify({"ok": False, "error": "Password needs at least 6 characters."}), 400

    # Placeholder for Stripe Checkout Session creation:
    # stripe.checkout.Session.create(... success_url=..., cancel_url=...)
    # For now we only mark paid_mock=1 when the test button is used.

    now = datetime.utcnow().isoformat() + "Z"
    # Intentionally trivial hash for prototype only (NOT production).
    password_hash = "proto:" + secrets.token_hex(8) + ":" + str(abs(hash(password + email)))

    db = get_db()
    lead = None
    sid = session.get("funnel_sid")
    if sid:
        lead = db.execute(
            "SELECT * FROM funnel_leads WHERE session_id = ?", (sid,)
        ).fetchone()

    first_name = (lead["first_name"] if lead else None) or session.get(
        "lead_first_name"
    )

    existing = db.execute(
        "SELECT id FROM accounts WHERE email = ?", (email,)
    ).fetchone()
    if existing:
        db.execute(
            "UPDATE accounts SET password_hash = ?, paid_mock = ?, first_name = COALESCE(?, first_name) WHERE id = ?",
            (password_hash, 1 if mock_pay else 0, first_name, existing["id"]),
        )
        account_id = existing["id"]
    else:
        cur = db.execute(
            """
            INSERT INTO accounts (email, password_hash, first_name, lead_id, paid_mock, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                email,
                password_hash,
                first_name,
                lead["id"] if lead else None,
                1 if mock_pay else 0,
                now,
            ),
        )
        account_id = cur.lastrowid
    db.commit()

    session["account_id"] = account_id
    session["account_email"] = email
    session["account_name"] = first_name or ""
    return jsonify({"ok": True, "redirect": url_for("home")})


@app.route("/home")
@login_required
def home():
    return render_template(
        "home.html",
        name=session.get("account_name") or "",
        sections=SECTIONS,
    )


@app.route("/section/<slug>")
@login_required
def section(slug: str):
    info = SECTIONS.get(slug)
    if not info:
        return redirect(url_for("home"))
    return render_template("section.html", slug=slug, section=info)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/api/leads")
def api_leads():
    """Dev helper only. Disabled unless LEADS_TOKEN is set and matches ?token=."""
    expected = os.environ.get("LEADS_TOKEN", "").strip()
    if not expected or request.args.get("token") != expected:
        return jsonify({"error": "Not found"}), 404
    rows = get_db().execute(
        "SELECT id, first_name, email, phone, where_now, school_or_title, hear_about, created_at FROM funnel_leads ORDER BY id DESC"
    ).fetchall()
    return jsonify([dict(r) for r in rows])



# ---------------------------------------------------------------------------
# Waitlist (/waitlist)
# ---------------------------------------------------------------------------

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
log = logging.getLogger(__name__)


def _save_waitlist_sqlite(email, first_name, provider, provider_status, role=None):
    """Always keep a local copy of the signup. Returns 'created' or 'existing'."""
    now = datetime.utcnow().isoformat() + "Z"
    db = get_db()
    row = db.execute("SELECT id FROM waitlist_signups WHERE email = ?", (email,)).fetchone()
    if row:
        db.execute(
            """UPDATE waitlist_signups
               SET first_name = COALESCE(?, first_name),
                   role = COALESCE(?, role),
                   updated_at = ?
               WHERE id = ?""",
            (first_name, role, now, row["id"]),
        )
        db.commit()
        return "existing"
    db.execute(
        """INSERT INTO waitlist_signups
             (email, first_name, role, source, provider, provider_status, created_at, updated_at)
           VALUES (?, ?, ?, 'waitlist', ?, ?, ?, ?)""",
        (email, first_name, role, provider, provider_status, now, now),
    )
    db.commit()
    return "created"


def _mark_provider_status(email, provider, status):
    db = get_db()
    db.execute(
        "UPDATE waitlist_signups SET provider = ?, provider_status = ? WHERE email = ?",
        (provider, status, email),
    )
    db.commit()


def add_to_beehiiv(email, first_name=None, role=None):
    """Push a signup to Beehiiv API v2. Returns a status string.

    Needs BEEHIIV_API_KEY and BEEHIIV_PUB_ID. Never raises.
    """
    api_key = os.environ.get("BEEHIIV_API_KEY", "").strip()
    pub_id = os.environ.get("BEEHIIV_PUB_ID", "").strip()
    if not api_key or not pub_id:
        return "not_configured"
    payload = {
        "email": email,
        "reactivate_existing": False,
        "send_welcome_email": True,
        "utm_source": "waitlist",
    }
    if role:
        payload["custom_fields"] = [{"name": "Role", "value": role}]
    req = urllib.request.Request(
        f"https://api.beehiiv.com/v2/publications/{pub_id}/subscriptions",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return "sent" if 200 <= resp.status < 300 else f"error_{resp.status}"
    except urllib.error.HTTPError as e:
        log.warning("Beehiiv rejected signup (%s)", e.code)
        return f"error_{e.code}"
    except Exception as e:  # network, timeout, etc.
        log.warning("Beehiiv signup failed: %s", e)
        return "error_network"


def _waitlist_provider():
    """WAITLIST_PROVIDER picks the provider: 'beehiiv' (default) or 'sqlite'."""
    return (os.environ.get("WAITLIST_PROVIDER") or "beehiiv").strip().lower()


def save_signup(email, first_name=None, role=None):
    """Store a waitlist signup. Sqlite copy always; provider sync when configured."""
    provider = _waitlist_provider()
    local = _save_waitlist_sqlite(email, first_name, "sqlite", "stored", role)
    if provider == "beehiiv":
        status = add_to_beehiiv(email, first_name, role)
        if status == "not_configured":
            log.info("Waitlist signup stored locally (email provider not configured).")
            _mark_provider_status(email, "sqlite", "stored_local_only")
        else:
            _mark_provider_status(email, "beehiiv", status)
    elif provider != "sqlite":
        log.warning("Unknown WAITLIST_PROVIDER %r; stored locally only.", provider)
        _mark_provider_status(email, "sqlite", "stored_local_only")
    return {"ok": True, "local": local}


def _wants_json():
    if request.is_json:
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept


WAITLIST_THEMES = {"a", "b", "c"}
WAITLIST_ROLES = (
    "Student",
    "Sell-Side (IB, LevFin, CB, etc.)",
    "Buyside (Credit, PE, HF, etc.)",
    "Other",
)


def _waitlist_theme(value):
    value = (value or "").strip().lower()
    return value if value in WAITLIST_THEMES else "c"


@app.route("/waitlist")
def waitlist():
    # Default is theme C (navy with cream form card). ?theme=a|b previews other variants.
    return render_template("waitlist.html", theme=_waitlist_theme(request.args.get("theme")))


@app.route("/api/waitlist", methods=["POST"])
def api_waitlist():
    if request.is_json:
        data = request.get_json(silent=True) or {}
    else:
        data = request.form

    def clean(v, limit):
        v = "" if v is None else str(v)
        return v.strip()[:limit]

    email = clean(data.get("email"), 254).lower()
    first_name = clean(data.get("first_name"), 80) or None
    role = clean(data.get("role"), 80)
    role = role if role in WAITLIST_ROLES else None  # ignore anything not on the list
    honeypot = clean(data.get("website"), 200)
    theme = _waitlist_theme(data.get("theme") or request.args.get("theme"))
    extra = {"theme": theme} if theme else {}

    def fail(msg, code):
        if _wants_json():
            return jsonify({"ok": False, "error": msg}), 400
        return redirect(url_for("waitlist", error=code, **extra))

    def done():
        if _wants_json():
            return jsonify({"ok": True, "message": "You're on the list."})
        return redirect(url_for("waitlist", joined=1, **extra) + "#signup")

    # Bot filled the hidden field: act like it worked, store nothing.
    if honeypot:
        return done()

    if not email:
        return fail("Enter your email.", "missing")
    if not EMAIL_RE.match(email):
        return fail("That email doesn\u2019t look right. Check it and try again.", "invalid")

    save_signup(email, first_name, role)
    return done()


# Production entry: gunicorn app:app
init_db()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5055"))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1")
