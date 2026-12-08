"""Tests for the token to USD conversion used by the ledger and dashboards."""

import pytest

from app.services.pricing import estimate_llm_cost_usd, split_estimated_tokens


class TestCost:
    def test_mock_model_is_free(self):
        assert estimate_llm_cost_usd("mock", 1_000_000, 1_000_000) == 0.0

    def test_zero_tokens_cost_nothing(self):
        assert estimate_llm_cost_usd("claude-sonnet-4-20250514", 0, 0) == 0.0

    def test_output_tokens_cost_more_than_input(self):
        model = "claude-sonnet-4-20250514"
        assert estimate_llm_cost_usd(model, 0, 1000) > estimate_llm_cost_usd(model, 1000, 0)

    def test_gpt4o_is_priced_separately_from_claude(self):
        claude = estimate_llm_cost_usd("claude-sonnet-4-20250514", 1_000_000, 1_000_000)
        gpt = estimate_llm_cost_usd("gpt-4o", 1_000_000, 1_000_000)
        assert claude != gpt

    def test_model_matching_is_case_insensitive(self):
        assert estimate_llm_cost_usd("GPT-4o", 1_000_000, 0) == estimate_llm_cost_usd(
            "gpt-4o", 1_000_000, 0
        )

    def test_unknown_model_falls_back_rather_than_reporting_zero(self):
        """An unpriced model must not silently make spend look free."""
        assert estimate_llm_cost_usd("some-new-model", 1_000_000, 1_000_000) > 0

    def test_cost_scales_linearly(self):
        model = "gpt-4o"
        one = estimate_llm_cost_usd(model, 10_000, 10_000)
        two = estimate_llm_cost_usd(model, 20_000, 20_000)
        assert two == pytest.approx(one * 2)


class TestSplit:
    def test_split_sums_to_total(self):
        for total in (1, 7, 100, 12_345):
            inp, out = split_estimated_tokens(total)
            assert inp + out == total

    def test_split_is_input_heavy(self):
        inp, out = split_estimated_tokens(1000)
        assert inp > out, "review prompts are dominated by the diff, not the reply"

    def test_non_positive_total_is_zero(self):
        assert split_estimated_tokens(0) == (0, 0)
        assert split_estimated_tokens(-5) == (0, 0)
