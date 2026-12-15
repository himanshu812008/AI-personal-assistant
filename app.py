import json
import logging
import os
import re
import socket
import sqlite3
import secrets
import threading
import uuid
from datetime import date, datetime, timedelta
from functools import wraps

from dotenv import load_dotenv
from flask import Flask, flash, g, has_request_context, jsonify, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

def _clean_env_value(value):
    cleaned = (value or "").strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned

load_dotenv()
_env_secret = _clean_env_value(os.getenv("SECRET_KEY", ""))
app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SECRET_KEY=_env_secret or secrets.token_urlsafe(32),
    DATABASE=_clean_env_value(os.getenv("DATABASE", "life_assistant.db")) or "life_assistant.db",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(
        os.getenv("SESSION_COOKIE_SECURE", "").lower() in ("1", "true", "yes")
        or bool(os.getenv("RENDER"))
    ),
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)
if app.logger.level == logging.NOTSET or app.logger.level > logging.INFO:
    app.logger.setLevel(logging.INFO)
if not _env_secret:
    app.logger.warning("SECRET_KEY is not set; using an ephemeral key. Sessions will reset on restart or across workers.")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, username TEXT NOT NULL COLLATE NOCASE UNIQUE, password_hash TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL, description TEXT DEFAULT '', priority TEXT NOT NULL DEFAULT 'medium', due_date TEXT, completed INTEGER NOT NULL DEFAULT 0, completed_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(user_id) REFERENCES users(id));
CREATE TABLE IF NOT EXISTS habits (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL, description TEXT DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(user_id) REFERENCES users(id));
CREATE TABLE IF NOT EXISTS habit_checks (id INTEGER PRIMARY KEY AUTOINCREMENT, habit_id INTEGER NOT NULL, check_date TEXT NOT NULL, UNIQUE(habit_id, check_date), FOREIGN KEY(habit_id) REFERENCES habits(id));
CREATE TABLE IF NOT EXISTS goals (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL, description TEXT DEFAULT '', progress INTEGER NOT NULL DEFAULT 0 CHECK(progress BETWEEN 0 AND 100), target_date TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(user_id) REFERENCES users(id));
CREATE TABLE IF NOT EXISTS chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(user_id) REFERENCES users(id));
"""

_db_init_lock = threading.Lock()
_initialized_db_paths = set()

def _ensure_db_initialized(db, db_path):
    with _db_init_lock:
        if db_path != ":memory:" and db_path in _initialized_db_paths:
            return
        if db_path != ":memory:":
            try:
                db.execute("PRAGMA journal_mode = WAL")
            except sqlite3.DatabaseError:
                pass
        db.executescript(SCHEMA)
        migrate_users(db)
        db.commit()
        if db_path != ":memory:":
            _initialized_db_paths.add(db_path)

def get_db():
    if "db" not in g:
        db_path = app.config["DATABASE"]
        if db_path != ":memory:":
            parent_dir = os.path.dirname(db_path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
        needs_init = db_path == ":memory:" or not os.path.exists(db_path) or db_path not in _initialized_db_paths
        g.db = sqlite3.connect(db_path, timeout=15.0)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        g.db.execute("PRAGMA busy_timeout = 5000")
        if needs_init:
            _ensure_db_initialized(g.db, db_path)
    return g.db

@app.teardown_appcontext
def close_db(_error=None):
    db = g.pop("db", None)
    if db: db.close()

def init_db():
    get_db()

@app.cli.command("init-db")
def init_db_command():
    init_db(); print("Database initialized.")

def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session or current_user() is None:
            session.clear()
            if request.path.startswith("/api/"):
                return jsonify(error="Your session has expired. Please log in again."), 401
            flash("Please log in first.", "error"); return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped

def current_user():
    return get_db().execute("SELECT * FROM users WHERE id=?", (session["user_id"],)).fetchone()

def owned(table, item_id):
    allowed = {"tasks", "habits", "goals"}
    if table not in allowed: return None
    return get_db().execute(f"SELECT * FROM {table} WHERE id=? AND user_id=?", (item_id, session["user_id"])).fetchone()

def parse_date(value):
    if not value: return None
    try: return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError: return None

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")

def valid_username(value):
    return bool(USERNAME_RE.fullmatch(value))

def migration_username(value, user_id):
    """Produce a readable, valid username for a legacy email-based account."""
    local_part = (value or "").split("@", 1)[0].lower()
    cleaned = re.sub(r"[^a-z0-9_.-]+", "-", local_part).strip(".-_")
    candidate = cleaned[:32] if len(cleaned) >= 3 else f"user{user_id}"
    return candidate

def migrate_users(db):
    """Add usernames to pre-existing databases without removing user-owned data."""
    columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
    if "username" not in columns:
        db.execute("ALTER TABLE users ADD COLUMN username TEXT")
        columns.add("username")

    rows = db.execute("SELECT id, username, email FROM users" if "email" in columns else "SELECT id, username FROM users").fetchall()
    for row in rows:
        if row["username"]:
            continue
        candidate = migration_username(row["email"] if "email" in columns else "", row["id"])
        suffix = 1
        unique_candidate = candidate
        while db.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (unique_candidate,)).fetchone():
            suffix_text = f"-{suffix}"
            unique_candidate = f"{candidate[:32-len(suffix_text)]}{suffix_text}"
            suffix += 1
        db.execute("UPDATE users SET username=? WHERE id=?", (unique_candidate, row["id"]))
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_username_unique ON users(username COLLATE NOCASE)")

def legacy_email_for(username):
    """Only used when registering against an old table whose email is NOT NULL."""
    return f"{username}.{secrets.token_hex(8)}@legacy.local"

def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]

@app.context_processor
def inject_template_helpers():
    return {"csrf_token": csrf_token}

@app.before_request
def assign_request_id():
    # Accept a bounded browser-generated ID so frontend errors and server logs correlate.
    supplied_id = request.headers.get("X-Request-ID", "")
    g.request_id = supplied_id if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", supplied_id) else uuid.uuid4().hex
    if request.path == "/api/ai":
        app.logger.info(
            "AI request received: id=%s method=%s path=%s content_type=%s session_present=%s csrf_present=%s",
            g.request_id,
            request.method,
            request.path,
            request.mimetype or "unknown",
            bool(session.get("user_id")),
            bool(request.headers.get("X-CSRF-Token")),
        )

@app.after_request
def expose_request_id(response):
    request_id = getattr(g, "request_id", None)
    if request_id:
        response.headers["X-Request-ID"] = request_id
        if request.path == "/api/ai" and response.is_json:
            payload = response.get_json(silent=True)
            if isinstance(payload, dict):
                payload.setdefault("request_id", request_id)
                response.set_data(json.dumps(payload))
                response.content_type = "application/json"
    return response

@app.before_request
def protect_unsafe_requests():
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        submitted = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
        if not submitted or not secrets.compare_digest(submitted, csrf_token()):
            if request.path.startswith("/api/"):
                if request.path == "/api/ai":
                    app.logger.warning("AI request rejected before endpoint: id=%s reason=csrf", g.request_id)
                return jsonify(error="Your session form token is missing or expired. Refresh the page and try again."), 400
            flash("Your form expired. Please try again.", "error")
            return redirect(request.referrer or url_for("index"))

def data_context():
    db, uid, today = get_db(), session["user_id"], date.today().isoformat()
    tasks = db.execute("SELECT * FROM tasks WHERE user_id=? ORDER BY completed, CASE priority WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, due_date", (uid,)).fetchall()
    habits = db.execute("SELECT h.*, EXISTS(SELECT 1 FROM habit_checks c WHERE c.habit_id=h.id AND c.check_date=?) checked_today FROM habits h WHERE h.user_id=? ORDER BY h.created_at DESC", (today, uid)).fetchall()
    goals = db.execute("SELECT * FROM goals WHERE user_id=? ORDER BY progress DESC", (uid,)).fetchall()
    return tasks, habits, goals

@app.route("/")
def index():
    if "user_id" in session:
        if current_user() is not None:
            return redirect(url_for("dashboard"))
        session.clear()
    has_users = get_db().execute("SELECT 1 FROM users LIMIT 1").fetchone()
    return redirect(url_for("login" if has_users else "register"))

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if not valid_username(username) or len(password) < 8:
            flash("Choose a username with 3–32 letters, numbers, dots, hyphens, or underscores, and a password with at least 8 characters.", "error")
        else:
            try:
                db = get_db()
                columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
                if "email" in columns:
                    db.execute("INSERT INTO users(name,username,email,password_hash) VALUES(?,?,?,?)", (username, username, legacy_email_for(username), generate_password_hash(password)))
                else:
                    db.execute("INSERT INTO users(name,username,password_hash) VALUES(?,?,?)", (username, username, generate_password_hash(password)))
                db.commit()
                flash("Account created. Please log in.", "success"); return redirect(url_for("login"))
            except sqlite3.IntegrityError: flash("That username is already taken. Please choose another one.", "error")
    return render_template("auth.html", mode="register")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        user=get_db().execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
            session.clear(); session.permanent = True; session["user_id"] = user["id"]; return redirect(url_for("dashboard"))
        flash("Incorrect username or password.", "error")
    return render_template("auth.html", mode="login")

@app.post("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/dashboard")
@login_required
def dashboard():
    tasks, habits, goals = data_context(); today=date.today().isoformat()
    done_today=sum(1 for t in tasks if t["completed_at"] and t["completed_at"][:10] == today)
    total=len(tasks); complete=sum(t["completed"] for t in tasks)
    seven=[]
    for offset in range(6,-1,-1):
        day=(date.today()-timedelta(days=offset)).isoformat()
        seven.append({"day": datetime.strptime(day,"%Y-%m-%d").strftime("%a"), "count": sum(1 for t in tasks if t["completed_at"] and t["completed_at"][:10]==day)})
    return render_template("dashboard.html", user=current_user(), tasks=tasks, habits=habits, goals=goals, done_today=done_today, total=total, complete=complete, chart=seven)

@app.route("/tasks", methods=["GET", "POST"])
@login_required
def tasks():
    if request.method == "POST":
        title=request.form.get("title", "").strip(); priority=request.form.get("priority", "medium")
        if not title: flash("Task title is required.", "error")
        elif priority not in ("low","medium","high"): flash("Invalid priority.", "error")
        else:
            get_db().execute("INSERT INTO tasks(user_id,title,description,priority,due_date) VALUES(?,?,?,?,?)", (session["user_id"],title,request.form.get("description","").strip(),priority,parse_date(request.form.get("due_date")))); get_db().commit(); flash("Task added.", "success")
        return redirect(url_for("tasks"))
    return render_template("tasks.html", tasks=data_context()[0], user=current_user())

@app.post("/tasks/<int:item_id>/toggle")
@login_required
def toggle_task(item_id):
    task=owned("tasks",item_id)
    if not task: return ("Not found",404)
    completed=0 if task["completed"] else 1; stamp=datetime.now().isoformat(timespec="seconds") if completed else None
    get_db().execute("UPDATE tasks SET completed=?,completed_at=? WHERE id=?",(completed,stamp,item_id)); get_db().commit(); return redirect(request.referrer or url_for("tasks"))

@app.route("/tasks/<int:item_id>/edit", methods=["GET", "POST"])
@login_required
def edit_task(item_id):
    task=owned("tasks",item_id)
    if not task: return ("Not found",404)
    if request.method=="POST":
        title=request.form.get("title","").strip(); priority=request.form.get("priority","medium")
        if title and priority in ("low","medium","high"):
            get_db().execute("UPDATE tasks SET title=?,description=?,priority=?,due_date=? WHERE id=?",(title,request.form.get("description","").strip(),priority,parse_date(request.form.get("due_date")),item_id));get_db().commit();flash("Task updated.","success");return redirect(url_for("tasks"))
        flash("Please enter a title and valid priority.","error")
    return render_template("task_edit.html", task=task, user=current_user())

@app.post("/tasks/<int:item_id>/delete")
@login_required
def delete_task(item_id):
    if owned("tasks",item_id): get_db().execute("DELETE FROM tasks WHERE id=?",(item_id,));get_db().commit();flash("Task deleted.","success")
    return redirect(url_for("tasks"))

@app.route("/habits", methods=["GET","POST"])
@login_required
def habits():
    if request.method=="POST":
        name=request.form.get("name","").strip()
        if name: get_db().execute("INSERT INTO habits(user_id,name,description) VALUES(?,?,?)",(session["user_id"],name,request.form.get("description","").strip()));get_db().commit();flash("Habit added.","success")
        else: flash("Habit name is required.","error")
        return redirect(url_for("habits"))
    rows=data_context()[1]; db=get_db()
    enriched=[]
    for h in rows:
        checks={r["check_date"] for r in db.execute("SELECT check_date FROM habit_checks WHERE habit_id=?",(h["id"],))}; streak=0; cursor=date.today()
        while cursor.isoformat() in checks: streak+=1;cursor-=timedelta(days=1)
        enriched.append((h,streak))
    return render_template("habits.html", habits=enriched, user=current_user())

@app.post("/habits/<int:item_id>/check")
@login_required
def check_habit(item_id):
    if not owned("habits",item_id): return ("Not found",404)
    db=get_db(); today=date.today().isoformat(); exists=db.execute("SELECT id FROM habit_checks WHERE habit_id=? AND check_date=?",(item_id,today)).fetchone()
    if exists: db.execute("DELETE FROM habit_checks WHERE id=?",(exists["id"],))
    else: db.execute("INSERT INTO habit_checks(habit_id,check_date) VALUES(?,?)",(item_id,today))
    db.commit();return redirect(url_for("habits"))

@app.post("/habits/<int:item_id>/delete")
@login_required
def delete_habit(item_id):
    if owned("habits",item_id):
        db=get_db();db.execute("DELETE FROM habit_checks WHERE habit_id=?",(item_id,));db.execute("DELETE FROM habits WHERE id=?",(item_id,));db.commit();flash("Habit deleted.","success")
    return redirect(url_for("habits"))

@app.route("/goals", methods=["GET","POST"])
@login_required
def goals():
    if request.method=="POST":
        title=request.form.get("title","").strip()
        if title: get_db().execute("INSERT INTO goals(user_id,title,description,target_date) VALUES(?,?,?,?)",(session["user_id"],title,request.form.get("description","").strip(),parse_date(request.form.get("target_date"))));get_db().commit();flash("Goal added.","success")
        else: flash("Goal title is required.","error")
        return redirect(url_for("goals"))
    return render_template("goals.html", goals=data_context()[2], user=current_user())

@app.post("/goals/<int:item_id>/progress")
@login_required
def goal_progress(item_id):
    if not owned("goals",item_id): return ("Not found",404)
    try: progress=max(0,min(100,int(request.form.get("progress",0))))
    except ValueError: progress=0
    get_db().execute("UPDATE goals SET progress=? WHERE id=?",(progress,item_id));get_db().commit();return redirect(url_for("goals"))

@app.post("/goals/<int:item_id>/delete")
@login_required
def delete_goal(item_id):
    if owned("goals",item_id): get_db().execute("DELETE FROM goals WHERE id=?",(item_id,));get_db().commit();flash("Goal deleted.","success")
    return redirect(url_for("goals"))

def user_summary():
    tasks,habits,goals=data_context(); return {"tasks": [{"title":t["title"],"priority":t["priority"],"due":t["due_date"],"done":bool(t["completed"])} for t in tasks], "habits":[h["name"] for h in habits], "goals":[{"title":g["title"],"progress":g["progress"],"target":g["target_date"]} for g in goals]}

class AIConfigurationError(RuntimeError):
    pass

class AIServiceError(RuntimeError):
    pass

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_REQUEST_TIMEOUT_MS = 10_000
GEMINI_RETRY_ATTEMPTS = 2
MAX_AI_MESSAGE_CHARS = 2000
MAX_AI_HISTORY_MESSAGES = 8

def gemini_http_options(types):
    """Bound retry time so transient upstream errors can recover before Gunicorn times out."""
    return types.HttpOptions(
        timeout=GEMINI_REQUEST_TIMEOUT_MS,
        retry_options=types.HttpRetryOptions(
            attempts=GEMINI_RETRY_ATTEMPTS,
            initial_delay=0.5,
            max_delay=1.0,
            exp_base=2.0,
            jitter=0.2,
            # Do not blindly retry 429 quota exhaustion; retry transient upstream faults only.
            http_status_codes=[408, 500, 502, 503, 504],
        ),
    )

def _gemini_error_details(exc, api_key):
    """Extract diagnostics across google-genai and transport exceptions."""
    response = getattr(exc, "response", None)
    status = (getattr(exc, "code", None) or getattr(exc, "status_code", None)
              or getattr(response, "status_code", None))
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    if api_key:
        message = message.replace(api_key, "[REDACTED]")
    message = re.sub(r"(?i)(key\s*[=:]\s*)[^\s,;]+", r"\1[REDACTED]", message)
    return status, message[:500]

def _gemini_model_candidates():
    primary = _clean_env_value(os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)) or DEFAULT_GEMINI_MODEL
    raw_fallbacks = os.getenv("GEMINI_FALLBACK_MODELS", "")
    candidates = [primary]
    for item in raw_fallbacks.split(","):
        model_name = _clean_env_value(item)
        if model_name and model_name not in candidates:
            candidates.append(model_name)
    return candidates

def _gemini_config_status():
    raw_env_model = _clean_env_value(os.getenv("GEMINI_MODEL", ""))
    candidates = _gemini_model_candidates()
    return {
        "selected_model": candidates[0],
        "candidates": candidates,
        "env_model_set": bool(raw_env_model),
        "fallback_count": len(candidates) - 1,
        "key_configured": bool(_clean_env_value(os.getenv("GEMINI_API_KEY", ""))),
    }

def _build_gemini_contents(types, prompt, history=None):
    if not history:
        return prompt
    contents = []
    for item in history:
        text = (item.get("content") or "").strip() if isinstance(item, dict) else (item["content"] or "").strip()
        if not text:
            continue
        role = item.get("role") if isinstance(item, dict) else item["role"]
        gemini_role = "model" if role == "assistant" else "user"
        contents.append(types.Content(role=gemini_role, parts=[types.Part.from_text(text=text)]))
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=prompt)]))
    return contents

def _map_gemini_exception(exc, model, key):
    status, diagnostic = _gemini_error_details(exc, key)
    app.logger.warning(
        "Gemini request failed: id=%s type=%s status=%s model=%s message=%s",
        getattr(g, "request_id", "unknown") if has_request_context() else "unknown",
        type(exc).__name__, status or "unknown", model, diagnostic,
    )
    lower_diag = diagnostic.lower()
    if status in (401, 403):
        return AIConfigurationError("Gemini rejected the API key or this key lacks permission. Check GEMINI_API_KEY in your deployment environment.")
    if status == 429:
        if any(marker in lower_diag for marker in ("per day", "freetier", "generaterequestsperday", "free_tier")):
            return AIServiceError(
                f"Gemini quota or rate limit reached: the daily free-tier quota for model '{model}' is exhausted. "
                "Wait for the daily reset, switch GEMINI_MODEL (for example gemini-3.5-flash-lite), or check billing in Google AI Studio."
            )
        return AIServiceError("Gemini quota or rate limit reached. Please wait a moment and try again.")
    if status == 404:
        return AIConfigurationError(f"Gemini model '{model}' was not found or is unavailable to this API key. Check GEMINI_MODEL.")
    if status == 400:
        return AIServiceError(f"Gemini rejected the request (HTTP 400). Check the model and request configuration. {diagnostic}")
    if status == 504 or "deadline_exceeded" in lower_diag or isinstance(exc, (TimeoutError, socket.timeout)) or "timeout" in type(exc).__name__.lower():
        return AIServiceError("Gemini timed out before completing the response. Please try again.")
    if status and status >= 500:
        return AIServiceError("Gemini is temporarily unavailable. Please try again shortly.")
    if isinstance(exc, (ConnectionError, OSError)) or any(word in type(exc).__name__.lower() for word in ("connect", "transport", "network")):
        return AIServiceError("Could not connect to Gemini. Check the server's network connection and try again.")
    return AIServiceError("Gemini could not complete the request. Please try again. If this continues, check the server log for the diagnostic.")

def ask_ai(prompt, history=None):
    key = _clean_env_value(os.getenv("GEMINI_API_KEY", ""))
    if not key:
        raise AIConfigurationError("Gemini is not configured. Set GEMINI_API_KEY in Render Environment Variables (or in .env for local development).")
    system = (
        "You are AI Life Assistant, a helpful and concise productivity coach. "
        "Reply in the same language as the user: English, Hindi, or Hinglish. "
        "Help with daily planning, task management, habit tracking, goal setting, "
        "productivity, and progress analysis. Use only the supplied private data and "
        "never claim that you performed actions in the app."
    )
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise AIConfigurationError("Gemini support is not installed. Run: python -m pip install -r requirements.txt") from exc

    models = _gemini_model_candidates()
    contents = _build_gemini_contents(types, prompt, history)
    request_id = getattr(g, "request_id", "unknown") if has_request_context() else "unknown"
    last_mapped = None
    with genai.Client(api_key=key, http_options=gemini_http_options(types)) as client:
        for index, model in enumerate(models):
            app.logger.info(
                "Gemini request starting: id=%s model=%s attempt=%d/%d",
                request_id, model, index + 1, len(models),
            )
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(system_instruction=system, temperature=0.7),
                )
                answer = (response.text or "").strip()
                if not answer:
                    raise AIServiceError("Gemini returned an empty response. Please try again.")
                app.logger.info("Gemini response succeeded: id=%s model=%s", request_id, model)
                return answer
            except (AIConfigurationError, AIServiceError):
                raise
            except Exception as exc:
                status, _ = _gemini_error_details(exc, key)
                mapped = _map_gemini_exception(exc, model, key)
                last_mapped = (mapped, exc)
                can_fallback = (index + 1 < len(models)) and (status in (404, 429, 500, 502, 503, 504) or isinstance(exc, (TimeoutError, socket.timeout)))
                if can_fallback:
                    app.logger.info("Falling back from Gemini model '%s' to '%s'", model, models[index + 1])
                    continue
                raise mapped from exc
    if last_mapped:
        raise last_mapped[0] from last_mapped[1]

_startup_gemini = _gemini_config_status()
app.logger.info(
    "Startup configuration: model=%s env_model_set=%s fallback_count=%d key_configured=%s secret_key_set=%s render=%s",
    _startup_gemini["selected_model"],
    _startup_gemini["env_model_set"],
    _startup_gemini["fallback_count"],
    _startup_gemini["key_configured"],
    bool(_env_secret),
    bool(os.getenv("RENDER")),
)

@app.route("/health")
def health():
    config_status = _gemini_config_status()
    db_ok = True
    try:
        get_db().execute("SELECT 1").fetchone()
    except sqlite3.Error as exc:
        db_ok = False
        app.logger.error("Health check DB failure: %s", type(exc).__name__)
    payload = {
        "status": "ok" if db_ok else "degraded",
        "db": "ok" if db_ok else "error",
        "gemini_model": config_status["selected_model"],
        "gemini_env_model_set": config_status["env_model_set"],
        "gemini_configured": config_status["key_configured"],
        "secret_key_configured": bool(_env_secret),
    }
    return jsonify(payload), (200 if db_ok else 503)

@app.errorhandler(HTTPException)
def handle_http_exception(exc):
    if request.path.startswith("/api/"):
        return jsonify(error=exc.description or "Request error."), exc.code or 400
    return exc

@app.errorhandler(Exception)
def handle_unexpected_exception(exc):
    app.logger.exception("Unhandled error: id=%s path=%s type=%s", getattr(g, "request_id", "unknown"), request.path, type(exc).__name__)
    if request.path.startswith("/api/"):
        return jsonify(error="An unexpected server error occurred. Please try again."), 500
    return ("Internal Server Error", 500)

@app.route("/ai")
@login_required
def ai_page():
    messages=get_db().execute("SELECT role,content,created_at FROM chat_messages WHERE user_id=? ORDER BY id DESC LIMIT 30",(session["user_id"],)).fetchall()
    return render_template("ai.html", messages=reversed(messages), user=current_user())

@app.post("/api/ai")
@login_required
def ai_api():
    request_id = g.request_id
    body=request.get_json(silent=True)
    if not isinstance(body, dict):
        app.logger.warning("AI request rejected in endpoint: id=%s reason=invalid_json_shape", request_id)
        return jsonify(error="Send a JSON object containing a message and mode."),400
    raw_message = body.get("message", "")
    message = raw_message.strip() if isinstance(raw_message, str) else ""
    mode=body.get("mode","chat")
    valid_modes = ("chat", "daily_plan", "weekly_analysis", "suggestions")
    safe_mode = mode if isinstance(mode, str) and mode in valid_modes else "invalid"
    app.logger.info("AI endpoint entered: id=%s mode=%s message_chars=%d", request_id, safe_mode, len(message))
    if mode not in valid_modes: return jsonify(error="Unknown AI action."),400
    if mode=="chat" and not message: return jsonify(error="Please write a message."),400
    if mode=="chat" and len(message) > MAX_AI_MESSAGE_CHARS:
        return jsonify(error=f"Message is too long. Please keep it under {MAX_AI_MESSAGE_CHARS} characters."),400
    context=json.dumps(user_summary(),ensure_ascii=False)
    prompts={"daily_plan":"Create a realistic prioritized daily plan using this saved data. Include time blocks only as flexible suggestions.","weekly_analysis":"Analyze this saved data for weekly progress. Mention wins, blockers, and 3 practical next steps.","suggestions":"Give 4 personalized productivity suggestions based on this actual saved data."}
    query=message if mode=="chat" else prompts[mode]
    full=f"User data: {context}\n\nRequest: {query}"
    db=get_db()
    recent_rows=db.execute("SELECT role,content FROM chat_messages WHERE user_id=? ORDER BY id DESC LIMIT ?",(session["user_id"],MAX_AI_HISTORY_MESSAGES)).fetchall()
    history=list(reversed(recent_rows))
    app.logger.info("AI forwarding to Gemini: id=%s", request_id)
    try:
        answer=ask_ai(full, history=history) if history else ask_ai(full)
    except (AIConfigurationError, AIServiceError) as exc:
        app.logger.warning("AI request failed: id=%s error_type=%s", request_id, type(exc).__name__)
        return jsonify(error=str(exc)),503
    app.logger.info("AI response received: id=%s answer_chars=%d", request_id, len(answer))
    db.execute("INSERT INTO chat_messages(user_id,role,content) VALUES(?,?,?)",(session["user_id"],"user",query));db.execute("INSERT INTO chat_messages(user_id,role,content) VALUES(?,?,?)",(session["user_id"],"assistant",answer));db.commit()
    return jsonify(answer=answer)

if __name__ == "__main__":
    with app.app_context(): init_db()
    app.run(debug=True)
