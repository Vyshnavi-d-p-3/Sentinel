"""
LLM Gateway — Claude primary, GPT-4o fallback, structured JSON → Pydantic.

When no API keys are configured (or ``llm_mock_mode`` is True), returns a
deterministic stub so the pipeline runs in CI and local dev without cloud calls.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TypeVar

from pydantic import BaseModel

from app.config import settings
from app.models.review_output import (
    CrossReferenceOutput,
    FileReviewOutput,
    FileRisk,
    FileTriageItem,
    ReviewComment,
    ReviewOutput,
    ReviewSynthesis,
    TriageReport,
)
from app.models.test_output import GeneratedTest, TestGenerationOutput
from app.observability.langfuse_client import get_langfuse
from app.services.mock_label_anchor import category_severity_for_anchor

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class LLMGatewayError(Exception):
    """Raised when all LLM providers fail after retries."""

    pass


@dataclass(frozen=True)
class LLMUsage:
    """
    Token accounting for one LLM call.

    ``estimated`` is True only when the provider gave us no usage block and we
    fell back to a character heuristic. Anything downstream that reports cost
    should surface that distinction rather than presenting a guess as a measurement.
    """

    input_tokens: int
    output_tokens: int
    estimated: bool
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @classmethod
    def estimate(cls, *prompt_parts: str) -> LLMUsage:
        """Character/4 fallback, split input-heavy the way a review prompt actually is."""
        total = max(1, sum(len(p) for p in prompt_parts) // 4)
        from app.services.pricing import split_estimated_tokens

        in_tok, out_tok = split_estimated_tokens(total)
        return cls(input_tokens=in_tok, output_tokens=out_tok, estimated=True)


# Hard caps on prompt size — keeps a runaway upstream from feeding us a 10 MB
# diff that would blow our token budget and provider limits in one shot.
_MAX_SYSTEM_PROMPT_CHARS = 32_000
_MAX_USER_PROMPT_CHARS = 200_000

# Cap payload size sent to Langfuse (traces are for debugging, not full prompt archive).
_LANGFUSE_IO_MAX_CHARS = 24_000


def _langfuse_usage(usage: LLMUsage):
    from langfuse.model import ModelUsage

    return ModelUsage(
        input=max(0, usage.input_tokens),
        output=max(0, usage.output_tokens),
        total=max(1, usage.total_tokens),
        unit="TOKENS",
    )


def _clip_for_langfuse(text: str) -> str:
    if len(text) <= _LANGFUSE_IO_MAX_CHARS:
        return text
    return text[:_LANGFUSE_IO_MAX_CHARS] + "\n…[truncated]"


class LLMGateway:
    MAX_RETRIES = 3

    def __init__(self) -> None:
        self._primary_model = settings.default_model
        self._fallback_model = settings.fallback_model
        self._timeout = float(getattr(settings, "llm_call_timeout_sec", 60.0))

    def _use_mock(self) -> bool:
        if settings.llm_mock_mode:
            return True
        return not (settings.anthropic_api_key.strip() or settings.openai_api_key.strip())

    async def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        output_schema: type[T],
        temperature: float = 0.0,
    ) -> tuple[T, LLMUsage, str]:
        """
        Returns the parsed ``output_schema`` instance, the call's token usage, and the model id.

        Usage is taken from the provider's own response when it reports one, so
        cost figures downstream are measured rather than inferred. Only the mock
        path and providers that omit a usage block fall back to an estimate.
        """
        # Defensive truncation — prompts that come in larger than these caps
        # are almost certainly a bug or an attack. We trim rather than reject
        # because the orchestrator already pre-bounds these in normal flow.
        if len(system_prompt) > _MAX_SYSTEM_PROMPT_CHARS:
            logger.warning(
                "System prompt truncated from %s to %s chars",
                len(system_prompt),
                _MAX_SYSTEM_PROMPT_CHARS,
            )
            system_prompt = system_prompt[:_MAX_SYSTEM_PROMPT_CHARS]
        if len(user_prompt) > _MAX_USER_PROMPT_CHARS:
            logger.warning(
                "User prompt truncated from %s to %s chars",
                len(user_prompt),
                _MAX_USER_PROMPT_CHARS,
            )
            user_prompt = user_prompt[:_MAX_USER_PROMPT_CHARS]

        if self._use_mock():
            raw = self._mock_json_response(user_prompt, output_schema)
            usage = LLMUsage.estimate(system_prompt, user_prompt, raw)
            parsed = self._parse_response(raw, output_schema)
            self._langfuse_finish_mock(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                output_schema=output_schema,
                raw_output=raw,
                usage=usage,
                temperature=temperature,
            )
            return parsed, usage, "mock"

        lf = get_langfuse()
        gen = None
        if lf:
            try:
                gen = lf.generation(
                    name="llm.generate",
                    model=self._primary_model,
                    model_parameters={
                        "temperature": temperature,
                        "schema": output_schema.__name__,
                    },
                    input=[
                        {"role": "system", "content": _clip_for_langfuse(system_prompt)},
                        {"role": "user", "content": _clip_for_langfuse(user_prompt)},
                    ],
                )
            except Exception as e:
                logger.warning("Langfuse generation start failed: %s", e)

        last_err: Exception | None = None
        for attempt in range(self.MAX_RETRIES):
            try:
                raw, usage = await asyncio.wait_for(
                    self._call_primary(system_prompt, user_prompt, temperature),
                    timeout=self._timeout,
                )
                parsed = self._parse_response(raw, output_schema)
                self._langfuse_end_success(
                    gen, raw_output=raw, usage=usage, model_id=self._primary_model
                )
                return parsed, usage, self._primary_model
            except TimeoutError as e:
                last_err = e
                logger.warning("Primary LLM attempt %s timed out after %ss", attempt + 1, self._timeout)
            except Exception as e:
                last_err = e
                logger.warning("Primary LLM attempt %s failed: %s", attempt + 1, e)

        try:
            raw, usage = await asyncio.wait_for(
                self._call_fallback(system_prompt, user_prompt, temperature),
                timeout=self._timeout,
            )
            parsed = self._parse_response(raw, output_schema)
            self._langfuse_end_success(
                gen, raw_output=raw, usage=usage, model_id=self._fallback_model
            )
            return parsed, usage, self._fallback_model
        except Exception as e:
            self._langfuse_end_error(gen, e)
            raise LLMGatewayError(f"All providers failed: {e}") from (last_err or e)

    async def call_structured(
        self,
        *,
        step_name: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        temperature: float = 0.0,
    ) -> tuple[T, LLMUsage, str]:
        """
        Structured-call wrapper used by service-layer steps.

        ``step_name`` is used by deterministic mock-mode branching.
        """
        if self._use_mock():
            raw = self._mock_json_response(user_prompt, response_model, step_name=step_name)
            usage = LLMUsage.estimate(system_prompt, user_prompt, raw)
            parsed = self._parse_response(raw, response_model)
            return parsed, usage, "mock"
        return await self.generate(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            output_schema=response_model,
            temperature=temperature,
        )

    def _langfuse_finish_mock(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        output_schema: type[T],
        raw_output: str,
        usage: LLMUsage,
        temperature: float,
    ) -> None:
        """Log deterministic mock invocations when Langfuse keys are configured."""
        lf = get_langfuse()
        if not lf:
            return
        try:
            g = lf.generation(
                name="llm.generate",
                model="mock",
                model_parameters={"temperature": temperature, "schema": output_schema.__name__},
                input=[
                    {"role": "system", "content": _clip_for_langfuse(system_prompt)},
                    {"role": "user", "content": _clip_for_langfuse(user_prompt)},
                ],
            )
            g.end(
                output=_clip_for_langfuse(raw_output),
                usage=_langfuse_usage(usage),
            )
        except Exception:  # noqa: S110 — observability must not break the pipeline
            logger.debug("Langfuse mock generation log failed", exc_info=True)

    def _langfuse_end_success(
        self,
        gen: object | None,
        *,
        raw_output: str,
        usage: LLMUsage,
        model_id: str,
    ) -> None:
        if gen is None:
            return
        try:
            gen.end(  # type: ignore[union-attr]
                output=_clip_for_langfuse(raw_output),
                usage=_langfuse_usage(usage),
                model=model_id,
            )
        except Exception:  # noqa: S110
            logger.debug("Langfuse success end() failed", exc_info=True)

    def _langfuse_end_error(self, gen: object | None, err: Exception) -> None:
        if gen is None:
            return
        try:
            msg = f"{type(err).__name__}: {err}"[:2_000]
            gen.end(level="ERROR", status_message=msg)  # type: ignore[union-attr]
        except Exception:  # noqa: S110
            logger.debug("Langfuse error end() failed", exc_info=True)

    async def _call_primary(self, system: str, user: str, temp: float) -> tuple[str, LLMUsage]:
        import anthropic

        client = anthropic.AsyncAnthropic(
            api_key=settings.anthropic_api_key,
            timeout=self._timeout,
        )
        msg = await client.messages.create(
            model=self._primary_model,
            max_tokens=8192,
            temperature=temp,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        block = msg.content[0]
        if block.type != "text":
            raise RuntimeError(f"Unexpected Anthropic block type: {block.type}")
        return block.text, self._anthropic_usage(msg, system, user, block.text)

    @staticmethod
    def _anthropic_usage(msg: object, system: str, user: str, text: str) -> LLMUsage:
        reported = getattr(msg, "usage", None)
        if reported is None:
            return LLMUsage.estimate(system, user, text)
        return LLMUsage(
            input_tokens=int(getattr(reported, "input_tokens", 0) or 0),
            output_tokens=int(getattr(reported, "output_tokens", 0) or 0),
            estimated=False,
            cache_read_tokens=int(getattr(reported, "cache_read_input_tokens", 0) or 0),
            cache_write_tokens=int(getattr(reported, "cache_creation_input_tokens", 0) or 0),
        )

    async def _call_fallback(self, system: str, user: str, temp: float) -> tuple[str, LLMUsage]:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=settings.openai_api_key, timeout=self._timeout)
        resp = await client.chat.completions.create(
            model=self._fallback_model,
            temperature=temp,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        choice = resp.choices[0].message.content
        if not choice:
            raise RuntimeError("OpenAI returned empty content")
        return choice, self._openai_usage(resp, system, user, choice)

    @staticmethod
    def _openai_usage(resp: object, system: str, user: str, text: str) -> LLMUsage:
        reported = getattr(resp, "usage", None)
        if reported is None:
            return LLMUsage.estimate(system, user, text)
        details = getattr(reported, "prompt_tokens_details", None)
        return LLMUsage(
            input_tokens=int(getattr(reported, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(reported, "completion_tokens", 0) or 0),
            estimated=False,
            cache_read_tokens=int(getattr(details, "cached_tokens", 0) or 0) if details else 0,
        )

    def _parse_response(self, raw_json: str, schema: type[T]) -> T:
        cleaned = raw_json.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0]
        return schema.model_validate_json(cleaned)

    def _mock_json_response(self, user_prompt: str, schema: type[T], step_name: str | None = None) -> str:
        """Deterministic stub output for every schema the pipeline emits."""
        if step_name == "testgen":
            return self._mock_test_generation(user_prompt).model_dump_json()
        if schema is ReviewOutput:
            return self._mock_review_output(user_prompt).model_dump_json()
        if schema is FileReviewOutput:
            return self._mock_file_review(user_prompt).model_dump_json()
        if schema is TriageReport:
            return self._mock_triage(user_prompt).model_dump_json()
        if schema is CrossReferenceOutput:
            return CrossReferenceOutput(comments=[]).model_dump_json()
        if schema is ReviewSynthesis:
            return self._mock_synthesis(user_prompt).model_dump_json()
        if schema is TestGenerationOutput:
            return self._mock_test_generation(user_prompt).model_dump_json()
        raise NotImplementedError(f"Mock LLM has no stub for schema {schema}")

    @staticmethod
    def _first_file_from_diff(text: str) -> tuple[str, int]:
        """Best-effort extraction of (file_path, first_changed_line) from a diff blob."""
        path = "src/example.py"
        m = re.search(r"^\+\+\+ b/(.+)$", text, re.MULTILINE)
        if m:
            path = m.group(1).strip()
        line = 1
        m2 = re.search(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", text, re.MULTILINE)
        if m2:
            try:
                line = int(m2.group(1))
            except ValueError:
                line = 1
        return path, line

    def _mock_review_output(self, user_prompt: str) -> ReviewOutput:
        path, line = self._first_file_from_diff(user_prompt)
        cat, sev = category_severity_for_anchor(path, line)
        return ReviewOutput(
            summary=(
                f"Mock review (no LLM keys configured): scanned `{path}`. "
                "Replace stub output by setting ANTHROPIC_API_KEY or OPENAI_API_KEY."
            ),
            comments=[
                ReviewComment(
                    file_path=path,
                    line_number=line,
                    category=cat,
                    severity=sev,
                    title="Verify behavior against requirements",
                    body=(
                        "This is deterministic scaffold output. "
                        "Wire real LLM keys to generate actionable review comments."
                    ),
                    suggestion="Run with API keys and re-check findings.",
                    confidence=0.3,
                )
            ],
            pr_quality_score=7.0,
            review_focus_areas=["Correctness", "Security", "Tests"],
        )

    def _mock_file_review(self, user_prompt: str) -> FileReviewOutput:
        path, line = self._first_file_from_diff(user_prompt)
        m = re.search(r"^## File under review\n(.+)$", user_prompt, re.MULTILINE)
        if m:
            path = m.group(1).strip() or path
        cat, sev = category_severity_for_anchor(path, line)
        return FileReviewOutput(
            file_path=path,
            comments=[
                ReviewComment(
                    file_path=path,
                    line_number=line,
                    category=cat,
                    severity=sev,
                    title=f"Mock review for {path}",
                    body="Deterministic stub output from the mock LLM gateway.",
                    suggestion=None,
                    confidence=0.3,
                )
            ],
        )

    def _mock_triage(self, user_prompt: str) -> TriageReport:
        """Triage every file mentioned in the JSON payload as ``medium`` risk."""
        files: list[FileTriageItem] = []
        try:
            import json as _json

            start = user_prompt.find("{")
            payload = _json.loads(user_prompt[start:]) if start >= 0 else {}
            for f in payload.get("files", []):
                if not isinstance(f, dict):
                    continue
                files.append(
                    FileTriageItem(
                        file_path=str(f.get("path") or f.get("file_path") or "unknown"),
                        risk=FileRisk.MEDIUM,
                        reasoning="Mock triage: deterministic medium risk for every file.",
                        lines_changed=int(f.get("additions", 0)) + int(f.get("deletions", 0)),
                    )
                )
        except Exception:  # noqa: S110 — mock path, swallow malformed prompts intentionally
            logger.debug("Mock triage failed to parse prompt; returning empty triage")
        return TriageReport(
            files=files,
            total_files=len(files),
            files_to_review=len(files),
        )

    def _mock_synthesis(self, user_prompt: str) -> ReviewSynthesis:
        return ReviewSynthesis(
            summary=(
                "Mock synthesis: pipeline ran in deterministic mode without an LLM provider. "
                "Set ANTHROPIC_API_KEY or OPENAI_API_KEY to produce real summaries."
            ),
            pr_quality_score=7.0,
            review_focus_areas=["Correctness", "Security", "Tests"],
        )

    def _mock_test_generation(self, user_prompt: str) -> TestGenerationOutput:
        first_file, _ = self._first_file_from_diff(user_prompt)
        basename = (first_file or "file").split("/")[-1]
        return TestGenerationOutput(
            tests=[
                GeneratedTest(
                    comment_title="Mock test for review finding",
                    file_path=first_file or "test_file.py",
                    test_file_path=f"tests/test_{basename}",
                    framework="pytest",
                    test_code=(
                        "import pytest\n\n"
                        "def test_mock_finding():\n"
                        "    # Generated by Sentinel\n"
                        "    assert True  # Replace with actual assertion\n"
                    ),
                    test_name="test_mock_finding",
                    description="Deterministic mock test from the test generator.",
                    category="bug",
                    setup_notes="No extra setup required in mock mode.",
                    confidence=0.3,
                )
            ],
            total_comments_eligible=1,
            total_tests_generated=1,
            skipped_reasons=[],
        )
