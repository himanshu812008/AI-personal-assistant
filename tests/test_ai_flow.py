import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as assistant


class AIFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config = {
            "TESTING": assistant.app.config["TESTING"],
            "DATABASE": assistant.app.config["DATABASE"],
            "SECRET_KEY": assistant.app.config["SECRET_KEY"],
        }
        assistant.app.config.update(
            TESTING=True,
            DATABASE=os.path.join(self.temp_dir.name, "assistant-test.sqlite"),
            SECRET_KEY="test-session-secret",
        )
        with assistant.app.app_context():
            db = assistant.get_db()
            db.execute(
                "INSERT INTO users(name,username,password_hash) VALUES(?,?,?)",
                ("Test User", "testuser", "unused-test-hash"),
            )
            db.commit()
        self.client = assistant.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = 1
            session["csrf_token"] = "test-csrf"

    def tearDown(self):
        assistant.app.config.update(self.original_config)
        self.temp_dir.cleanup()

    def post_chat(self, message="Plan btao aaj ka"):
        return self.client.post(
            "/api/ai",
            json={"message": message, "mode": "chat"},
            headers={"X-CSRF-Token": "test-csrf"},
        )

    def test_flask_starts_and_ai_page_has_expected_elements(self):
        self.assertEqual(self.client.get("/ai").status_code, 200)
        page = self.client.get("/ai").get_data(as_text=True)
        self.assertIn('id="chat-form"', page)
        self.assertIn('id="chat-input"', page)
        self.assertIn('id="messages"', page)

    def test_frontend_uses_ai_endpoint_and_expected_json_shape(self):
        script = (Path(__file__).resolve().parents[1] / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("fetch('/api/ai'", script)
        self.assertIn("JSON.stringify({ message, mode })", script)
        self.assertIn("'X-CSRF-Token': csrf", script)
        self.assertIn("credentials: 'same-origin'", script)
        self.assertIn("'X-Request-ID': requestId", script)

    def test_ai_request_logs_are_correlated_and_return_request_id(self):
        with patch.object(assistant, "ask_ai", return_value="Aaj ke 3 kaam prioritize karein."):
            with self.assertLogs(assistant.app.logger, "INFO") as logs:
                response = self.client.post(
                    "/api/ai",
                    json={"message": "Plan btao aaj ka", "mode": "chat"},
                    headers={"X-CSRF-Token": "test-csrf", "X-Request-ID": "web-test-123"},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Request-ID"], "web-test-123")
        self.assertEqual(response.get_json()["request_id"], "web-test-123")
        joined_logs = "\n".join(logs.output)
        self.assertIn("AI request received: id=web-test-123", joined_logs)
        self.assertIn("AI endpoint entered: id=web-test-123", joined_logs)
        self.assertIn("AI forwarding to Gemini: id=web-test-123", joined_logs)
        self.assertIn("AI response received: id=web-test-123", joined_logs)
        self.assertNotIn("Plan btao aaj ka", joined_logs)

    def test_csrf_rejection_is_logged_before_route_and_correlated(self):
        with self.assertLogs(assistant.app.logger, "WARNING") as logs:
            response = self.client.post(
                "/api/ai",
                json={"message": "test", "mode": "chat"},
                headers={"X-Request-ID": "web-csrf-check"},
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["request_id"], "web-csrf-check")
        self.assertTrue(any("AI request rejected before endpoint: id=web-csrf-check reason=csrf" in line for line in logs.output))

    def test_upstream_error_log_uses_frontend_request_id_and_status(self):
        class UpstreamUnavailable(Exception):
            code = 503
            message = "temporary overload"

        class Models:
            def generate_content(self, **_kwargs):
                raise UpstreamUnavailable("temporary overload")

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-server-key"}, clear=False):
            with patch("google.genai.Client", Client):
                with self.assertLogs(assistant.app.logger, "WARNING") as logs:
                    response = self.client.post(
                        "/api/ai",
                        json={"message": "test", "mode": "chat"},
                        headers={"X-CSRF-Token": "test-csrf", "X-Request-ID": "web-upstream-503"},
                    )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["request_id"], "web-upstream-503")
        joined_logs = "\n".join(logs.output)
        self.assertIn("Gemini request failed: id=web-upstream-503 type=UpstreamUnavailable status=503", joined_logs)
        self.assertIn("AI request failed: id=web-upstream-503", joined_logs)
        self.assertNotIn("test-server-key", joined_logs)

    def test_api_success_returns_answer_and_persists_scoped_history(self):
        with patch.object(assistant, "ask_ai", return_value="Aaj ke 3 kaam prioritize karein."):
            response = self.post_chat()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["answer"], "Aaj ke 3 kaam prioritize karein.")
        with assistant.app.app_context():
            rows = assistant.get_db().execute(
                "SELECT role,content FROM chat_messages WHERE user_id=1 ORDER BY id"
            ).fetchall()
        self.assertEqual([row["role"] for row in rows], ["user", "assistant"])
        self.assertEqual(rows[0]["content"], "Plan btao aaj ka")

    def test_api_returns_service_error_as_json(self):
        with patch.object(assistant, "ask_ai", side_effect=assistant.AIServiceError("Gemini timed out.")):
            response = self.post_chat()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["error"], "Gemini timed out.")
        self.assertEqual(response.get_json()["request_id"], response.headers["X-Request-ID"])

    def test_missing_key_is_configuration_error(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            with self.assertRaisesRegex(assistant.AIConfigurationError, "GEMINI_API_KEY"):
                assistant.ask_ai("test")

    def test_ask_ai_uses_server_key_default_model_and_closes_client(self):
        state = {"closed": False, "model": None, "key": None}

        class Models:
            def generate_content(self, **kwargs):
                state["model"] = kwargs["model"]
                return type("Response", (), {"text": "  Gemini answer  "})()

        class Client:
            def __init__(self, **kwargs):
                state["key"] = kwargs["api_key"]
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                state["closed"] = True

        with patch.dict(os.environ, {"GEMINI_API_KEY": "server-only-test-key"}, clear=True):
            with patch("google.genai.Client", Client):
                self.assertEqual(assistant.ask_ai("test"), "Gemini answer")
        self.assertTrue(state["closed"])
        self.assertEqual(state["key"], "server-only-test-key")
        self.assertEqual(state["model"], assistant.DEFAULT_GEMINI_MODEL)

    def test_invalid_key_is_mapped_without_echoing_key(self):
        secret = "mock-key-that-must-not-be-logged"

        class Unauthorized(Exception):
            code = 401

            def __init__(self):
                self.message = f"invalid key={secret}"
                super().__init__(self.message)

        class Models:
            def generate_content(self, **_kwargs):
                raise Unauthorized()

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        with patch.dict(os.environ, {"GEMINI_API_KEY": secret}, clear=False):
            with patch("google.genai.Client", Client), self.assertLogs(assistant.app.logger, "WARNING") as logs:
                with self.assertRaisesRegex(assistant.AIConfigurationError, "rejected"):
                    assistant.ask_ai("test")
        self.assertTrue(any("status=401" in line for line in logs.output))
        self.assertNotIn(secret, "\n".join(logs.output))

    def test_timeout_is_reported(self):
        class Models:
            def generate_content(self, **_kwargs):
                raise TimeoutError("request timeout")

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False):
            with patch("google.genai.Client", Client):
                with self.assertRaisesRegex(assistant.AIServiceError, "timed out"):
                    assistant.ask_ai("test")

    def test_quota_limit_is_reported(self):
        class RateLimited(Exception):
            code = 429
            message = "quota exceeded"

        class Models:
            def generate_content(self, **_kwargs):
                raise RateLimited("quota exceeded")

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False):
            with patch("google.genai.Client", Client):
                with self.assertRaisesRegex(assistant.AIServiceError, "quota or rate limit"):
                    assistant.ask_ai("test")

    def test_unsupported_model_is_reported(self):
        class ModelNotFound(Exception):
            code = 404
            message = "model not found"

        class Models:
            def generate_content(self, **_kwargs):
                raise ModelNotFound("model not found")

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False):
            with patch("google.genai.Client", Client):
                with self.assertRaisesRegex(assistant.AIConfigurationError, "model.*not found"):
                    assistant.ask_ai("test")

    def test_504_deadline_exceeded_is_mapped_to_timeout_error(self):
        class DeadlineExceeded(Exception):
            code = 504
            message = "Deadline expired before operation could complete. DEADLINE_EXCEEDED"

        class Models:
            def generate_content(self, **_kwargs):
                raise DeadlineExceeded()

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False):
            with patch("google.genai.Client", Client):
                with self.assertRaisesRegex(assistant.AIServiceError, "timed out"):
                    assistant.ask_ai("test")

    def test_daily_free_tier_quota_is_reported_clearly(self):
        class DailyQuotaExceeded(Exception):
            code = 429
            message = "Generate content requests per day limit exceeded on Free Tier. GenerateRequestsPerDayPerProjectPerModel-FreeTier"

        class Models:
            def generate_content(self, **_kwargs):
                raise DailyQuotaExceeded()

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False):
            with patch("google.genai.Client", Client):
                with self.assertRaisesRegex(assistant.AIServiceError, "daily free-tier quota"):
                    assistant.ask_ai("test")

    def test_fallback_model_succeeds_when_primary_hits_429(self):
        tried_models = []

        class RateLimited(Exception):
            code = 429
            message = "quota exceeded"

        class Models:
            def generate_content(self, **kwargs):
                tried_models.append(kwargs["model"])
                if kwargs["model"] == "gemini-3.5-flash":
                    raise RateLimited()
                return type("Response", (), {"text": "fallback ok"})()

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        env = {"GEMINI_API_KEY": "test-key", "GEMINI_MODEL": "gemini-3.5-flash", "GEMINI_FALLBACK_MODELS": "gemini-3.5-flash-lite"}
        with patch.dict(os.environ, env, clear=False):
            with patch("google.genai.Client", Client):
                self.assertEqual(assistant.ask_ai("test"), "fallback ok")
        self.assertEqual(tried_models, ["gemini-3.5-flash", "gemini-3.5-flash-lite"])

    def test_overlong_message_is_rejected_and_history_is_forwarded(self):
        too_long = "a" * (assistant.MAX_AI_MESSAGE_CHARS + 1)
        resp_long = self.post_chat(too_long)
        self.assertEqual(resp_long.status_code, 400)

        with assistant.app.app_context():
            db = assistant.get_db()
            db.execute("INSERT INTO chat_messages(user_id,role,content) VALUES(?,?,?)", (1, "user", "First question"))
            db.execute("INSERT INTO chat_messages(user_id,role,content) VALUES(?,?,?)", (1, "assistant", "First reply"))
            db.commit()

        captured = {}

        def fake_ask_ai(prompt, history=None):
            captured["prompt"] = prompt
            captured["history"] = history
            return "Second reply"

        with patch.object(assistant, "ask_ai", side_effect=fake_ask_ai):
            resp = self.post_chat("Follow up")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([h["role"] for h in captured["history"]], ["user", "assistant"])
        self.assertEqual([h["content"] for h in captured["history"]], ["First question", "First reply"])

    def test_gemini_model_env_is_authoritative_and_strips_quotes(self):
        seen_models = []

        class Models:
            def generate_content(self, **kwargs):
                seen_models.append(kwargs["model"])
                return type("Response", (), {"text": "ok"})()

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        env = {"GEMINI_API_KEY": "secret-key-val", "GEMINI_MODEL": ' "gemini-3.5-flash-lite" ', "GEMINI_FALLBACK_MODELS": ""}
        with patch.dict(os.environ, env, clear=True):
            with patch("google.genai.Client", Client), self.assertLogs(assistant.app.logger, "INFO") as logs:
                ans = assistant.ask_ai("private prompt text")
        self.assertEqual(ans, "ok")
        self.assertEqual(seen_models, ["gemini-3.5-flash-lite"])
        joined = "\n".join(logs.output)
        self.assertIn("model=gemini-3.5-flash-lite", joined)
        self.assertNotIn("secret-key-val", joined)
        self.assertNotIn("private prompt text", joined)

    def test_no_silent_fallback_when_fallback_models_unset(self):
        seen_models = []

        class RateLimited(Exception):
            code = 429
            message = "quota exceeded"

        class Models:
            def generate_content(self, **kwargs):
                seen_models.append(kwargs["model"])
                raise RateLimited()

        class Client:
            def __init__(self, **_kwargs):
                self.models = Models()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

        env = {"GEMINI_API_KEY": "test-key", "GEMINI_MODEL": "gemini-3.5-flash-lite"}
        with patch.dict(os.environ, env, clear=True):
            with patch("google.genai.Client", Client):
                with self.assertRaises(assistant.AIServiceError):
                    assistant.ask_ai("test")
        self.assertEqual(seen_models, ["gemini-3.5-flash-lite"])

    def test_load_dotenv_does_not_override_existing_render_env_model(self):
        from dotenv import load_dotenv

        env_file = Path(self.temp_dir.name) / ".env"
        env_file.write_text("GEMINI_MODEL=gemini-3.5-flash\n", encoding="utf-8")
        with patch.dict(os.environ, {"GEMINI_MODEL": "gemini-3.5-flash-lite"}, clear=False):
            load_dotenv(env_file)
            self.assertEqual(assistant._gemini_model_candidates(), ["gemini-3.5-flash-lite"])


if __name__ == "__main__":
    unittest.main()
