import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from werkzeug.security import generate_password_hash

import app as assistant


class AppAuthAndDataTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "app-test.sqlite")
        self.original_config = {
            "TESTING": assistant.app.config["TESTING"],
            "DATABASE": assistant.app.config["DATABASE"],
            "SECRET_KEY": assistant.app.config["SECRET_KEY"],
        }
        assistant.app.config.update(
            TESTING=True,
            DATABASE=self.db_path,
            SECRET_KEY="test-session-secret",
        )
        self.client = assistant.app.test_client()

    def tearDown(self):
        assistant.app.config.update(self.original_config)
        assistant._initialized_db_paths.discard(self.db_path)
        self.temp_dir.cleanup()

    def _csrf_from_html(self, html):
        marker = 'name="csrf_token" value="'
        start = html.find(marker)
        self.assertNotEqual(start, -1)
        start += len(marker)
        end = html.find('"', start)
        return html[start:end]

    def _register_and_login(self, username="alice_01", password="password123"):
        reg_page = self.client.get("/register").get_data(as_text=True)
        token = self._csrf_from_html(reg_page)
        reg_resp = self.client.post(
            "/register",
            data={"csrf_token": token, "username": username, "password": password},
            follow_redirects=True,
        )
        self.assertEqual(reg_resp.status_code, 200)

        login_page = self.client.get("/login").get_data(as_text=True)
        login_token = self._csrf_from_html(login_page)
        login_resp = self.client.post(
            "/login",
            data={"csrf_token": login_token, "username": username, "password": password},
            follow_redirects=False,
        )
        self.assertEqual(login_resp.status_code, 302)
        self.assertIn("/dashboard", login_resp.headers["Location"])

    def test_register_login_logout_and_session_expiry(self):
        self._register_and_login("bob_user", "secretpass99")
        dash = self.client.get("/dashboard")
        self.assertEqual(dash.status_code, 200)
        self.assertIn("bob_user", dash.get_data(as_text=True))

        # Logout clears session; subsequent API call returns 401 JSON.
        token = self._csrf_from_html(dash.get_data(as_text=True))
        logout_resp = self.client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
        self.assertEqual(logout_resp.status_code, 302)

        with self.client.session_transaction() as sess:
            sess["csrf_token"] = "expired-session-csrf"
        api_resp = self.client.post(
            "/api/ai",
            json={"message": "hello", "mode": "chat"},
            headers={"X-CSRF-Token": "expired-session-csrf"},
        )
        self.assertEqual(api_resp.status_code, 401)
        self.assertIn("expired", api_resp.get_json()["error"].lower())

    def test_legacy_email_table_migration_and_registration_preserves_data(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.execute(
            "INSERT INTO users(name, email, password_hash) VALUES(?,?,?)",
            ("Legacy", "legacy.person@example.com", generate_password_hash("oldpassword1")),
        )
        conn.commit()
        conn.close()

        with assistant.app.app_context():
            db = assistant.get_db()
            row = db.execute("SELECT username FROM users WHERE id=1").fetchone()
            self.assertEqual(row["username"], "legacy.person")

        # Registering a new user works even with legacy email NOT NULL constraint.
        self._register_and_login("new_user2", "newpassword2")
        self.assertEqual(self.client.get("/dashboard").status_code, 200)

    def test_tasks_habits_goals_crud_and_user_isolation(self):
        self._register_and_login("user_one", "password111")
        page = self.client.get("/tasks").get_data(as_text=True)
        token = self._csrf_from_html(page)

        self.client.post(
            "/tasks",
            data={"csrf_token": token, "title": "User one task", "priority": "high", "due_date": "2026-12-20"},
        )
        self.client.post("/habits", data={"csrf_token": token, "name": "Read 15m"})
        self.client.post("/goals", data={"csrf_token": token, "title": "Ship fix"})

        with assistant.app.app_context():
            db = assistant.get_db()
            task_id = db.execute("SELECT id FROM tasks WHERE title='User one task'").fetchone()["id"]
            habit_id = db.execute("SELECT id FROM habits WHERE name='Read 15m'").fetchone()["id"]
            goal_id = db.execute("SELECT id FROM goals WHERE title='Ship fix'").fetchone()["id"]

        self.client.post(f"/tasks/{task_id}/toggle", data={"csrf_token": token})
        self.client.post(f"/habits/{habit_id}/check", data={"csrf_token": token})
        self.client.post(f"/goals/{goal_id}/progress", data={"csrf_token": token, "progress": "75"})

        # Register & log in as a second user in a fresh client (simulates second device).
        other_client = assistant.app.test_client()
        reg_html = other_client.get("/register").get_data(as_text=True)
        other_token = self._csrf_from_html(reg_html)
        other_client.post("/register", data={"csrf_token": other_token, "username": "user_two", "password": "password222"})
        login_html = other_client.get("/login").get_data(as_text=True)
        other_login_token = self._csrf_from_html(login_html)
        other_client.post("/login", data={"csrf_token": other_login_token, "username": "user_two", "password": "password222"})
        other_tasks_html = other_client.get("/tasks").get_data(as_text=True)
        other_csrf = self._csrf_from_html(other_tasks_html)

        self.assertNotIn("User one task", other_tasks_html)
        self.assertEqual(other_client.post(f"/tasks/{task_id}/toggle", data={"csrf_token": other_csrf}).status_code, 404)
        self.assertEqual(other_client.post(f"/habits/{habit_id}/check", data={"csrf_token": other_csrf}).status_code, 404)
        self.assertEqual(other_client.post(f"/goals/{goal_id}/progress", data={"csrf_token": other_csrf, "progress": "10"}).status_code, 404)

    def test_ai_quick_action_modes_and_invalid_json_shape(self):
        self._register_and_login("ai_tester", "password333")
        ai_html = self.client.get("/ai").get_data(as_text=True)
        csrf = self._csrf_from_html(ai_html)

        bad_shape = self.client.post("/api/ai", json=["not", "an", "object"], headers={"X-CSRF-Token": csrf})
        self.assertEqual(bad_shape.status_code, 400)

        bad_mode = self.client.post("/api/ai", json={"message": "hi", "mode": "unknown"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(bad_mode.status_code, 400)

        with patch.object(assistant, "ask_ai", return_value="1. Finish priority task"):
            for mode in ("daily_plan", "weekly_analysis", "suggestions"):
                resp = self.client.post("/api/ai", json={"message": "", "mode": mode}, headers={"X-CSRF-Token": csrf})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_json()["answer"], "1. Finish priority task")

    def test_frontend_script_has_timeout_and_failure_recovery(self):
        script = (Path(__file__).resolve().parents[1] / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("AbortController", script)
        self.assertIn("REQUEST_TIMEOUT_MS", script)
        self.assertIn("input.value = message", script)
        self.assertIn("userItem?.remove()", script)

    def test_health_endpoint_reports_non_secret_runtime_status(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "top-secret-key", "GEMINI_MODEL": "gemini-3.5-flash-lite"}, clear=False):
            resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["db"], "ok")
        self.assertEqual(data["gemini_model"], "gemini-3.5-flash-lite")
        self.assertTrue(data["gemini_configured"])
        self.assertNotIn("top-secret-key", str(data))

    def test_api_404_returns_json_and_nested_db_path_creates_parent_dir(self):
        nested_db = os.path.join(self.temp_dir.name, "nested", "disk", "assistant.sqlite")
        assistant.app.config["DATABASE"] = nested_db
        try:
            resp = self.client.get("/api/nonexistent-endpoint")
            self.assertEqual(resp.status_code, 404)
            self.assertIn("error", resp.get_json())
            with assistant.app.app_context():
                db = assistant.get_db()
                db.execute("INSERT INTO users(name,username,password_hash) VALUES(?,?,?)", ("Disk", "diskuser", "hash"))
                db.commit()
            self.assertTrue(os.path.exists(nested_db))
        finally:
            assistant._initialized_db_paths.discard(nested_db)

    def test_procfile_and_wsgi_entrypoint_are_production_ready(self):
        root = Path(__file__).resolve().parents[1]
        procfile = (root / "Procfile").read_text(encoding="utf-8").strip()
        self.assertIn("gunicorn app:app", procfile)
        self.assertIn("--workers 1", procfile)
        self.assertIn("--timeout 45", procfile)
        self.assertTrue(callable(assistant.app))
        self.assertEqual(self.client.get("/login").status_code, 200)


if __name__ == "__main__":
    unittest.main()
