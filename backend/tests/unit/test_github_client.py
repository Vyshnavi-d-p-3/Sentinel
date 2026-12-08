"""
Tests for GithubClient — comment formatting, batch review, and per-comment fallback.

The fallback path only runs when GitHub rejects the batched review (most often
because one comment anchors to a line outside the diff), so it is exactly the
path that never gets exercised by hand.
"""

from __future__ import annotations

import httpx
import pytest

from app.models.review_output import CommentCategory, ReviewComment, Severity
from app.services import github_client as gh_module
from app.services.github_client import GithubClient, _format_comment_body


def _comment(line: int = 10, severity: Severity = Severity.HIGH) -> ReviewComment:
    return ReviewComment(
        file_path="app/api.py",
        line_number=line,
        category=CommentCategory.SECURITY,
        severity=severity,
        title="SQL injection",
        body="User input is interpolated into the query.",
        suggestion="Use a bound parameter.",
        confidence=0.9,
    )


class _Recorder:
    """Stand-in for httpx.AsyncClient that scripts responses per URL suffix."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        self.calls.append((url, json))
        for suffix, handler in self.routes.items():
            if url.endswith(suffix):
                return handler()
        raise AssertionError(f"unexpected URL {url}")


def _ok(payload):
    return lambda: httpx.Response(200, json=payload, request=httpx.Request("POST", "https://x"))


def _fail(status=422):
    return lambda: httpx.Response(
        status, json={"message": "bad"}, request=httpx.Request("POST", "https://x")
    )


@pytest.fixture
def patch_client(monkeypatch):
    def _install(recorder):
        monkeypatch.setattr(gh_module.httpx, "AsyncClient", lambda **kw: recorder)
        return recorder

    return _install


class TestCommentFormatting:
    def test_body_contains_category_title_and_suggestion_block(self):
        body = _format_comment_body(_comment())
        assert "[security]" in body
        assert "SQL injection" in body
        assert "```suggestion" in body
        assert "Use a bound parameter." in body

    def test_confidence_is_rendered_as_a_percentage(self):
        body = _format_comment_body(_comment())
        assert "90%" in body

    def test_comment_without_suggestion_has_no_suggestion_block(self):
        c = _comment()
        c.suggestion = None
        assert "```suggestion" not in _format_comment_body(c)


class TestPublishing:
    @pytest.mark.asyncio
    async def test_batch_review_posts_once_and_returns_review_id(self, patch_client):
        rec = patch_client(_Recorder({"/reviews": _ok({"id": 555})}))
        ids = await GithubClient("tok").post_inline_comments(
            repo_full_name="o/r", pr_number=3, head_sha="abc", comments=[_comment(), _comment(20)]
        )
        assert ids == [555]
        assert len(rec.calls) == 1, "both comments must go in a single review"

    @pytest.mark.asyncio
    async def test_high_severity_requests_changes(self, patch_client):
        rec = patch_client(_Recorder({"/reviews": _ok({"id": 1})}))
        await GithubClient("tok").post_inline_comments(
            repo_full_name="o/r", pr_number=3, head_sha="abc", comments=[_comment()]
        )
        assert rec.calls[0][1]["event"] == "REQUEST_CHANGES"

    @pytest.mark.asyncio
    async def test_low_severity_only_comments(self, patch_client):
        rec = patch_client(_Recorder({"/reviews": _ok({"id": 1})}))
        await GithubClient("tok").post_inline_comments(
            repo_full_name="o/r",
            pr_number=3,
            head_sha="abc",
            comments=[_comment(severity=Severity.LOW)],
        )
        assert rec.calls[0][1]["event"] == "COMMENT"

    @pytest.mark.asyncio
    async def test_batch_failure_falls_back_to_individual_comments(self, patch_client):
        rec = patch_client(
            _Recorder({"/reviews": _fail(), "/comments": _ok({"id": 42})})
        )
        ids = await GithubClient("tok").post_inline_comments(
            repo_full_name="o/r", pr_number=3, head_sha="abc", comments=[_comment(), _comment(20)]
        )
        assert ids == [42, 42]
        assert len(rec.calls) == 3, "one failed batch plus one call per comment"

    @pytest.mark.asyncio
    async def test_one_bad_comment_does_not_drop_the_others(self, patch_client):
        state = {"n": 0}

        def flaky():
            state["n"] += 1
            if state["n"] == 1:
                return httpx.Response(
                    422, json={}, request=httpx.Request("POST", "https://x")
                )
            return httpx.Response(
                200, json={"id": 7}, request=httpx.Request("POST", "https://x")
            )

        patch_client(_Recorder({"/reviews": _fail(), "/comments": flaky}))
        ids = await GithubClient("tok").post_inline_comments(
            repo_full_name="o/r", pr_number=3, head_sha="abc", comments=[_comment(), _comment(20)]
        )
        assert ids == [7]

    @pytest.mark.asyncio
    async def test_no_comments_makes_no_requests(self, patch_client):
        rec = patch_client(_Recorder({}))
        ids = await GithubClient("tok").post_inline_comments(
            repo_full_name="o/r", pr_number=3, head_sha="abc", comments=[]
        )
        assert ids == []
        assert rec.calls == []


class TestCheckRun:
    @pytest.mark.asyncio
    async def test_check_run_returns_id(self, patch_client):
        patch_client(_Recorder({"/check-runs": _ok({"id": 99})}))
        got = await GithubClient("tok").create_check_run(
            repo_full_name="o/r", head_sha="abc", summary="done", conclusion="success"
        )
        assert got == 99

    @pytest.mark.asyncio
    async def test_check_run_failure_is_swallowed(self, patch_client):
        """A failed check run must not take down a review that already succeeded."""
        patch_client(_Recorder({"/check-runs": _fail(500)}))
        got = await GithubClient("tok").create_check_run(
            repo_full_name="o/r", head_sha="abc", summary="done", conclusion="success"
        )
        assert got is None

    @pytest.mark.asyncio
    async def test_summary_is_truncated_to_github_limit(self, patch_client):
        rec = patch_client(_Recorder({"/check-runs": _ok({"id": 1})}))
        await GithubClient("tok").create_check_run(
            repo_full_name="o/r", head_sha="abc", summary="x" * 70_000, conclusion="neutral"
        )
        assert len(rec.calls[0][1]["output"]["summary"]) <= 65535
