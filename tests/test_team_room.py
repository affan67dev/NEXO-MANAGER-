from __future__ import annotations

import importlib.util
import os
import unittest
from unittest.mock import patch

import httpx

from services.llm_provider import LLMConfig, OpenRouterProvider
from services.team_room import TeamRoom

FASTAPI_AVAILABLE = importlib.util.find_spec("fastapi") is not None
if FASTAPI_AVAILABLE:
    from fastapi.testclient import TestClient
    import team_room_api


class FakeProvider:
    name = "fake"
    model = "fake/base"

    def __init__(self, fail_for: str | None = None):
        self.calls: list[tuple[str, list]] = []
        self.fail_for = fail_for

    def with_model(self, model):
        clone = FakeProvider(self.fail_for)
        clone.model = model
        clone.calls = self.calls
        return clone

    def complete(self, messages, tools=None, max_tokens=256):
        assert tools is None, "team agents must never receive tools"
        system = messages[0]["content"]
        self.calls.append((self.model, messages))
        if self.fail_for and self.fail_for in system:
            raise RuntimeError("llm_provider_unavailable")
        return {"choices": [{"message": {"content": f"reply from {self.model}"}}]}


class TeamRoomTests(unittest.TestCase):
    def room(self, provider):
        return TeamRoom(provider_factory=lambda: provider)

    def test_config_has_all_eleven_specialists(self):
        room = self.room(FakeProvider())
        self.assertEqual(len(room.agents), 11)
        self.assertEqual({a.family for a in room.agents}, {"gemini", "claude", "chatgpt"})

    def test_speaker_selection_explicit_mentions_keywords_and_default(self):
        room = self.room(FakeProvider())
        self.assertEqual([a.id for a in room.select_speakers("anything", ["design", "nope", "design"])], ["design"])
        self.assertEqual([a.id for a in room.select_speakers("@video and @copywriting help")], ["video", "copywriting"])
        self.assertEqual(len(room.select_speakers("@all ideas?")), 11)
        picked = [a.id for a in room.select_speakers("Make an Instagram reel script with a catchy headline")]
        self.assertIn("social", picked)
        self.assertIn("video", picked)
        self.assertLessEqual(len(picked), room.max_speakers)
        self.assertEqual([a.id for a in room.select_speakers("hello")], ["strategy", "research"])

    def test_meeting_uses_family_models_and_chair_summary(self):
        provider = FakeProvider()
        env = {"NEXO_TEAM_MODEL_GEMINI": "google/gemini-x", "NEXO_TEAM_MODEL_CHATGPT": "openai/gpt-x", "NEXO_TEAM_MODEL_CLAUDE": ""}
        with patch.dict(os.environ, env):
            result = self.room(provider).meeting("plan", agent_ids=["research", "copywriting", "strategy"])
        models = {r["id"]: r["text"] for r in result["replies"]}
        self.assertEqual(models["research"], "reply from google/gemini-x")
        self.assertEqual(models["copywriting"], "reply from openai/gpt-x")
        self.assertEqual(models["strategy"], "reply from fake/base")
        self.assertEqual(result["summary"]["status"], "ok")
        self.assertEqual(len(provider.calls), 4)

    def test_failing_agent_is_reported_not_fabricated(self):
        provider = FakeProvider(fail_for="Design")
        result = self.room(provider).meeting("x", agent_ids=["design", "growth"])
        by_id = {r["id"]: r for r in result["replies"]}
        self.assertEqual(by_id["design"]["status"], "error")
        self.assertEqual(by_id["design"]["text"], "")
        self.assertEqual(by_id["growth"]["status"], "ok")
        self.assertIsNone(result["summary"])  # summary needs at least two successful seats

    def test_empty_message_rejected(self):
        with self.assertRaises(ValueError):
            self.room(FakeProvider()).meeting("   ")


class ProviderWithModelTests(unittest.TestCase):
    def test_with_model_keeps_verified_endpoint_and_changes_payload_model(self):
        env = {"LLM_PROVIDER": "openrouter", "LLM_API_KEY": "k", "LLM_MODEL": "base/m",
               "LLM_BASE_URL": "https://openrouter.ai/api/v1", "LLM_FALLBACK_MODELS": "other/m"}
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["body"] = request.read().decode()
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

        with patch.dict(os.environ, env, clear=True):
            base = OpenRouterProvider(LLMConfig.from_env(), client=httpx.Client(transport=httpx.MockTransport(handler)))
        self.assertIs(base.with_model(""), base)
        alt = base.with_model("other/m")
        self.assertEqual(alt.model, "other/m")
        self.assertEqual(alt.config.fallback_models, ())
        alt.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(seen["url"], "https://openrouter.ai/api/v1/chat/completions")
        self.assertIn('"model":"other/m"', seen["body"].replace(" ", ""))


@unittest.skipUnless(FASTAPI_AVAILABLE, "FastAPI is not installed")
class TeamRoomAPITests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(team_room_api.app)
        self.patch = patch.object(team_room_api, "team_room", TeamRoom(provider_factory=FakeProvider))
        self.patch.start()
        team_room_api._failed.clear()

    def tearDown(self):
        self.patch.stop()

    def test_disabled_without_strong_token(self):
        with patch.dict(os.environ, {"NEXO_TEAM_ROOM_TOKEN": "short"}):
            self.assertEqual(self.client.get("/api/team/agents", headers={"Authorization": "Bearer short"}).status_code, 503)

    def test_requires_matching_token(self):
        with patch.dict(os.environ, {"NEXO_TEAM_ROOM_TOKEN": "a-very-long-test-token"}):
            self.assertEqual(self.client.get("/api/team/agents").status_code, 401)
            self.assertEqual(self.client.get("/api/team/agents", headers={"Authorization": "Bearer wrong-token-xxxxx"}).status_code, 401)
            ok = self.client.get("/api/team/agents", headers={"Authorization": "Bearer a-very-long-test-token"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(len(ok.json()["agents"]), 11)
            res = self.client.post("/api/team/meeting", headers={"Authorization": "Bearer a-very-long-test-token"},
                                   json={"message": "@design logo idea", "summarize": False})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()["speakers"], ["design"])

    def test_repeated_wrong_tokens_are_locked_out(self):
        with patch.dict(os.environ, {"NEXO_TEAM_ROOM_TOKEN": "a-very-long-test-token"}):
            for _ in range(team_room_api.MAX_FAILED_ATTEMPTS):
                self.assertEqual(self.client.get("/api/team/agents", headers={"Authorization": "Bearer guess-guess-guess"}).status_code, 401)
            locked = self.client.get("/api/team/agents", headers={"Authorization": "Bearer a-very-long-test-token"})
            self.assertEqual(locked.status_code, 429)

    def test_page_is_served(self):
        res = self.client.get("/team")
        self.assertEqual(res.status_code, 200)
        self.assertIn("NEXO Team Room", res.text)


if __name__ == "__main__":
    unittest.main()
