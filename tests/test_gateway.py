import os
import unittest
from dataclasses import replace
from decimal import Decimal
from tempfile import TemporaryDirectory

import httpx
from fastapi.testclient import TestClient

from app.config import DEMO_KEY, Model, Settings
from app.main import create_app
from app.providers import complete
from app.schemas import CompletionRequest


ADMIN = "admin-only-test-credential-for-gateway"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def settings(database_url, redis_url=""):
    return Settings(
        "mock", True, ADMIN, database_url, redis_url, 30, 2, 60,
        {
            "openai/default": Model("openai/default", "openai", "mock-openai", Decimal("0.4"), Decimal("1.6")),
            "gemini/default": Model("gemini/default", "gemini", "mock-gemini", Decimal("0.3"), Decimal("2.5")),
        },
        {},
    )


class GatewayTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.settings = settings(
            os.getenv("TEST_DATABASE_URL", f"sqlite:///{directory}/test.db"),
            os.getenv("TEST_REDIS_URL", ""),
        )
        self.client = self.enterContext(TestClient(create_app(self.settings)))
        self.key = self.create_key()

    def create_key(self):
        response = self.client.post("/v1/keys", headers=bearer(ADMIN), json={"name": "Test client"})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def chat(self, **options):
        return self.client.post("/v1/chat/completions", headers=bearer(self.key["api_key"]), json={
            "model": "openai/default", "messages": [{"role": "user", "content": "Hello"}], **options,
        })

    def test_key_lifecycle_and_usage_isolation(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/assets/dashboard.js").status_code, 200)
        self.assertEqual(self.client.get("/v1/models").status_code, 401)
        self.assertEqual(self.client.get("/v1/keys", headers=bearer(self.key["api_key"])).status_code, 403)
        self.assertEqual(self.chat().status_code, 200)
        second = self.create_key()
        self.assertEqual(self.client.get("/v1/usage", headers=bearer(second["api_key"])).json()["requests"], 0)
        listed = self.client.get("/v1/keys", headers=bearer(ADMIN)).json()
        self.assertNotIn(self.key["api_key"], str(listed))
        self.assertEqual(self.client.delete(f"/v1/keys/{self.key['id']}", headers=bearer(ADMIN)).status_code, 204)
        self.assertEqual(self.chat().status_code, 401)

    def test_routing_usage_and_fallback_pricing(self):
        first = self.chat()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["model"], "openai/default")
        recovered = self.chat(simulate="timeout")
        self.assertEqual(recovered.status_code, 200, recovered.text)
        body = recovered.json()
        self.assertEqual(body["model"], "gemini/default")
        self.assertTrue(body["fallback"])
        self.assertEqual([attempt["status"] for attempt in body["attempts"]], ["provider_timeout", "success"])
        usage = body["usage"]
        expected = (usage["prompt_tokens"] * Decimal("0.3") + usage["completion_tokens"] * Decimal("2.5")) / 1_000_000
        self.assertEqual(Decimal(body["estimated_cost_usd"]), expected)
        report = self.client.get("/v1/usage", headers=bearer(self.key["api_key"])).json()
        self.assertEqual(report["fallbacks"], 1)
        self.assertEqual(report["requests"], 2)
        self.assertEqual(report["provider_tokens"], first.json()["usage"]["total_tokens"] + usage["total_tokens"])

    def test_failure_paths(self):
        rejected = self.chat(simulate="bad_request")
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(len(rejected.json()["attempts"]), 1)
        self.assertEqual(self.chat(simulate="timeout", allow_fallback=False).status_code, 504)
        outage = self.chat(simulate="outage")
        self.assertEqual(outage.status_code, 503)
        self.assertEqual(len(outage.json()["attempts"]), 2)
        self.assertEqual(self.chat(model="unconfigured").status_code, 404)
        self.assertEqual(self.chat(messages=[{"role": "assistant", "content": "Invalid"}]).status_code, 422)

    def test_cache_counts_only_fresh_provider_usage(self):
        original = self.chat(cache=True).json()
        replay = self.chat(cache=True).json()
        self.assertFalse(original["cached"])
        self.assertTrue(replay["cached"])
        self.assertEqual(replay["choices"], original["choices"])
        self.assertEqual(replay["usage"]["total_tokens"], 0)
        report = self.client.get("/v1/usage", headers=bearer(self.key["api_key"])).json()
        self.assertEqual(report["cache_hits"], 1)
        self.assertEqual(report["provider_tokens"], original["usage"]["total_tokens"])
        for _ in range(2):
            demo = self.client.post("/v1/chat/completions", headers=bearer(DEMO_KEY), json={
                "model": "openai/default", "messages": [{"role": "user", "content": "Demo"}], "cache": True,
            })
            self.assertEqual(demo.status_code, 200, demo.text)
            self.assertFalse(demo.json()["cached"])

    def test_rate_limit_returns_reset(self):
        with TestClient(create_app(replace(self.settings, rate_limit=1))) as client:
            key = client.post("/v1/keys", headers=bearer(ADMIN), json={"name": "Limited"}).json()["api_key"]
            body = {"model": "gemini/default", "messages": [{"role": "user", "content": "Hello"}]}
            for _ in range(3):
                response = client.post("/v1/chat/completions", headers=bearer(key), json=body)
                if response.status_code == 429:
                    break
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.json()["error"], "gateway_rate_limited")
            self.assertEqual(response.headers["X-RateLimit-Remaining"], "0")
            self.assertIn(int(response.headers["Retry-After"]), range(1, 61))


class ProviderContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_adapters_with_stubbed_http(self):
        config = replace(settings("sqlite://"), mode="live", demo=False,
                         provider_keys={"openai": "stub-openai", "gemini": "stub-gemini"})
        request = CompletionRequest.model_validate({
            "model": "openai/default",
            "messages": [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Hello"}],
        })

        def reply(outgoing):
            import json
            payload = json.loads(outgoing.content)
            if outgoing.url.host == "api.openai.com":
                self.assertEqual(outgoing.headers["Authorization"], "Bearer stub-openai")
                self.assertEqual(payload["max_completion_tokens"], 256)
                return httpx.Response(200, json={
                    "choices": [{"message": {"content": "OpenAI text"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                })
            self.assertEqual(outgoing.url.host, "generativelanguage.googleapis.com")
            self.assertEqual(outgoing.headers["x-goog-api-key"], "stub-gemini")
            self.assertEqual(payload["systemInstruction"]["parts"][0]["text"], "Be brief")
            return httpx.Response(200, json={
                "candidates": [{"content": {"parts": [{"text": "Gemini text"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "thoughtsTokenCount": 3,
                                  "totalTokenCount": 10},
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            openai = await complete(client, config, config.models["openai/default"], request, True)
            gemini = await complete(client, config, config.models["gemini/default"], request, True)
        self.assertEqual((openai.text, openai.usage.total_tokens), ("OpenAI text", 7))
        self.assertEqual((gemini.text, gemini.usage.completion_tokens), ("Gemini text", 5))
