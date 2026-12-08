"""
Tests for LLMGateway — mock mode, provider failover, and token accounting.

This module had no coverage before: every LLM call in the product goes through
it, including the retry-then-fallback path that only runs when a provider is
already failing.
"""

from __future__ import annotations

import pytest

from app.models.review_output import FileReviewOutput, ReviewSynthesis, TriageReport
from app.services.llm_gateway import LLMGateway, LLMGatewayError, LLMUsage


class _Usage:
    def __init__(self, inp: int, out: int, cache_read: int = 0, cache_write: int = 0):
        self.input_tokens = inp
        self.output_tokens = out
        self.cache_read_input_tokens = cache_read
        self.cache_creation_input_tokens = cache_write


class _Msg:
    def __init__(self, usage):
        self.usage = usage


class _OpenAIUsage:
    def __init__(self, prompt: int, completion: int):
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.prompt_tokens_details = None


class _OpenAIResp:
    def __init__(self, usage):
        self.usage = usage


SYNTHESIS_JSON = (
    '{"summary": "ok", "pr_quality_score": 7.0, "review_focus_areas": ["Tests"]}'
)


@pytest.fixture
def live_gateway(monkeypatch):
    """A gateway that believes it has provider credentials."""
    gw = LLMGateway()
    monkeypatch.setattr(gw, "_use_mock", lambda: False)
    return gw


class TestMockMode:
    @pytest.mark.asyncio
    async def test_mock_returns_parsed_schema_and_estimated_usage(self, monkeypatch):
        gw = LLMGateway()
        monkeypatch.setattr(gw, "_use_mock", lambda: True)
        parsed, usage, model = await gw.generate("sys", "user", ReviewSynthesis)
        assert isinstance(parsed, ReviewSynthesis)
        assert model == "mock"
        assert usage.estimated is True
        assert usage.total_tokens > 0

    @pytest.mark.asyncio
    async def test_mock_triage_marks_every_file_in_payload(self, monkeypatch):
        gw = LLMGateway()
        monkeypatch.setattr(gw, "_use_mock", lambda: True)
        prompt = 'Triage\n{"pr_title": "t", "files": [{"path": "a.py"}, {"path": "b.py"}]}'
        parsed, _usage, _model = await gw.generate("sys", prompt, TriageReport)
        assert {f.file_path for f in parsed.files} == {"a.py", "b.py"}

    @pytest.mark.asyncio
    async def test_unknown_schema_is_rejected_rather_than_guessed(self, monkeypatch):
        from pydantic import BaseModel

        class Unsupported(BaseModel):
            x: int

        gw = LLMGateway()
        monkeypatch.setattr(gw, "_use_mock", lambda: True)
        with pytest.raises(NotImplementedError):
            await gw.generate("sys", "user", Unsupported)


class TestFailover:
    @pytest.mark.asyncio
    async def test_primary_success_skips_fallback(self, live_gateway, monkeypatch):
        calls = {"primary": 0, "fallback": 0}

        async def primary(system, user, temp):
            calls["primary"] += 1
            return SYNTHESIS_JSON, LLMUsage(10, 5, estimated=False)

        async def fallback(system, user, temp):
            calls["fallback"] += 1
            raise AssertionError("fallback must not run when primary succeeds")

        monkeypatch.setattr(live_gateway, "_call_primary", primary)
        monkeypatch.setattr(live_gateway, "_call_fallback", fallback)

        _parsed, usage, model = await live_gateway.generate("s", "u", ReviewSynthesis)
        assert calls == {"primary": 1, "fallback": 0}
        assert usage.input_tokens == 10 and usage.output_tokens == 5
        assert model == live_gateway._primary_model

    @pytest.mark.asyncio
    async def test_primary_retries_then_falls_back(self, live_gateway, monkeypatch):
        attempts = {"n": 0}

        async def primary(system, user, temp):
            attempts["n"] += 1
            raise RuntimeError("upstream 500")

        async def fallback(system, user, temp):
            return SYNTHESIS_JSON, LLMUsage(7, 3, estimated=False)

        monkeypatch.setattr(live_gateway, "_call_primary", primary)
        monkeypatch.setattr(live_gateway, "_call_fallback", fallback)

        _parsed, usage, model = await live_gateway.generate("s", "u", ReviewSynthesis)
        assert attempts["n"] == LLMGateway.MAX_RETRIES
        assert model == live_gateway._fallback_model
        assert usage.total_tokens == 10

    @pytest.mark.asyncio
    async def test_both_providers_failing_raises_gateway_error(self, live_gateway, monkeypatch):
        async def boom(system, user, temp):
            raise RuntimeError("down")

        monkeypatch.setattr(live_gateway, "_call_primary", boom)
        monkeypatch.setattr(live_gateway, "_call_fallback", boom)

        with pytest.raises(LLMGatewayError):
            await live_gateway.generate("s", "u", ReviewSynthesis)

    @pytest.mark.asyncio
    async def test_malformed_primary_response_falls_back(self, live_gateway, monkeypatch):
        async def primary(system, user, temp):
            return "not json at all", LLMUsage(1, 1, estimated=False)

        async def fallback(system, user, temp):
            return SYNTHESIS_JSON, LLMUsage(2, 2, estimated=False)

        monkeypatch.setattr(live_gateway, "_call_primary", primary)
        monkeypatch.setattr(live_gateway, "_call_fallback", fallback)

        _parsed, _usage, model = await live_gateway.generate("s", "u", ReviewSynthesis)
        assert model == live_gateway._fallback_model


class TestUsageAccounting:
    def test_anthropic_usage_is_taken_from_the_response(self):
        usage = LLMGateway._anthropic_usage(_Msg(_Usage(120, 40, 9, 3)), "s", "u", "out")
        assert usage.estimated is False
        assert (usage.input_tokens, usage.output_tokens) == (120, 40)
        assert (usage.cache_read_tokens, usage.cache_write_tokens) == (9, 3)

    def test_anthropic_usage_falls_back_when_absent(self):
        usage = LLMGateway._anthropic_usage(_Msg(None), "s" * 400, "u" * 400, "o" * 400)
        assert usage.estimated is True
        assert usage.total_tokens > 0

    def test_openai_usage_is_taken_from_the_response(self):
        usage = LLMGateway._openai_usage(_OpenAIResp(_OpenAIUsage(80, 20)), "s", "u", "o")
        assert usage.estimated is False
        assert (usage.input_tokens, usage.output_tokens) == (80, 20)

    def test_estimate_is_flagged_as_an_estimate(self):
        usage = LLMUsage.estimate("a" * 100, "b" * 100)
        assert usage.estimated is True
        assert usage.total_tokens == usage.input_tokens + usage.output_tokens


class TestPromptCaps:
    @pytest.mark.asyncio
    async def test_oversized_prompts_are_truncated_not_rejected(self, live_gateway, monkeypatch):
        seen: dict[str, int] = {}

        async def primary(system, user, temp):
            seen["system"] = len(system)
            seen["user"] = len(user)
            return SYNTHESIS_JSON, LLMUsage(1, 1, estimated=False)

        monkeypatch.setattr(live_gateway, "_call_primary", primary)
        await live_gateway.generate("s" * 100_000, "u" * 500_000, ReviewSynthesis)
        assert seen["system"] <= 32_000
        assert seen["user"] <= 200_000


class TestResponseParsing:
    @pytest.mark.asyncio
    async def test_fenced_json_is_unwrapped(self, live_gateway, monkeypatch):
        fenced = "```json\n" + SYNTHESIS_JSON + "\n```"

        async def primary(system, user, temp):
            return fenced, LLMUsage(1, 1, estimated=False)

        monkeypatch.setattr(live_gateway, "_call_primary", primary)
        parsed, _usage, _model = await live_gateway.generate("s", "u", ReviewSynthesis)
        assert parsed.summary == "ok"

    @pytest.mark.asyncio
    async def test_file_review_mock_uses_the_file_under_review(self, monkeypatch):
        gw = LLMGateway()
        monkeypatch.setattr(gw, "_use_mock", lambda: True)
        prompt = "## File under review\nsrc/pkg/mod.py\n\n## Unified diff\n+++ b/other.py\n"
        parsed, _usage, _model = await gw.generate("s", prompt, FileReviewOutput)
        assert parsed.file_path == "src/pkg/mod.py"
