import unittest

import httpx
from google import genai
from google.genai import types

from app import GEMINI_REQUEST_TIMEOUT_MS, gemini_http_options


class GeminiRetryTests(unittest.TestCase):
    def test_http_503_is_retried_and_successful_response_is_parsed(self):
        attempts = 0

        def respond(request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(
                    503,
                    json={"error": {"code": 503, "message": "temporary overload", "status": "UNAVAILABLE"}},
                    request=request,
                )
            return httpx.Response(
                200,
                json={
                    "candidates": [{
                        "content": {"parts": [{"text": "recovered"}], "role": "model"},
                        "finishReason": "STOP",
                        "index": 0,
                    }],
                    "usageMetadata": {
                        "promptTokenCount": 1,
                        "candidatesTokenCount": 1,
                        "totalTokenCount": 2,
                    },
                    "modelVersion": "gemini-3.5-flash-lite",
                },
                request=request,
            )

        http_client = httpx.Client(transport=httpx.MockTransport(respond))
        options = gemini_http_options(types)
        options.httpx_client = http_client
        # Keep the test fast while retaining the production retry count and status list.
        options.retry_options.initial_delay = 0.001
        options.retry_options.max_delay = 0.002
        options.retry_options.jitter = 0
        options.timeout = 1000
        client = genai.Client(api_key="test-key", http_options=options)
        try:
            result = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents="test prompt",
            )
        finally:
            client.close()
            http_client.close()

        self.assertEqual(result.text, "recovered")
        self.assertEqual(attempts, 2)

    def test_retry_budget_stays_within_gunicorn_default_timeout(self):
        options = gemini_http_options(types)
        self.assertEqual(options.retry_options.attempts, 2)
        self.assertIn(503, options.retry_options.http_status_codes)
        self.assertNotIn(429, options.retry_options.http_status_codes)
        self.assertEqual(options.timeout, GEMINI_REQUEST_TIMEOUT_MS)
        self.assertLessEqual(2 * options.timeout + 1000, 30_000)


if __name__ == "__main__":
    unittest.main()
