"""
Tests for the CI regression gate.

The gate is the only thing standing between a prompt change and a silent
quality drop, so its failure modes matter more than its happy path. The cases
below are the ones that previously let a gate pass when it should not have: an
all-zero placeholder baseline, a mock run compared against a real-LLM baseline,
and a category whose F1 moved only because it has one labeled example.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "eval" / "scripts"))

from eval_runner import check_regression  # noqa: E402
from scoring import CategoryMetrics, CleanPRMetrics, DualEvalResult, EvalResult  # noqa: E402

CATEGORIES = ("security", "bug", "performance", "style", "suggestion")


def _result(per_cat: dict[str, tuple[int, int, int]], fp_rate: float = 0.0) -> DualEvalResult:
    """Build a DualEvalResult from {category: (tp, fp, fn)}."""
    strict = EvalResult(per_category={}, total_prs=10)
    for cat in CATEGORIES:
        tp, fp, fn = per_cat.get(cat, (0, 0, 0))
        strict.per_category[cat] = CategoryMetrics(
            category=cat, true_positives=tp, false_positives=fp, false_negatives=fn
        )
    clean = CleanPRMetrics(
        total_clean_prs=10,
        clean_prs_with_any_comment=int(fp_rate * 10),
        total_false_positive_comments=int(fp_rate * 10),
    )
    return DualEvalResult(strict=strict, soft=strict, clean_pr=clean, calibration=[], total_prs=10)


def _write_baseline(tmp_path: Path, per_cat: dict[str, float], *, model: str, mock: bool,
                    fp_rate: float = 0.0) -> Path:
    payload = {
        "_meta": {"model": model, "mock_mode": mock},
        "strict": {
            "per_category": {cat: {"f1": per_cat.get(cat, 0.0)} for cat in CATEGORIES}
        },
        "clean_pr": {"clean_pr_fp_rate": fp_rate},
    }
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(payload))
    return path


def _gate(current, baseline_path, *, mock=True, threshold=0.05, min_support=5, save=False):
    return check_regression(
        current,
        baseline_path=baseline_path,
        threshold=threshold,
        save_if_missing=save,
        mock_mode=mock,
        min_support=min_support,
    )


class TestMissingBaseline:
    def test_missing_baseline_fails_by_default(self, tmp_path):
        assert _gate(_result({}), tmp_path / "nope.json") is False

    def test_missing_baseline_can_be_minted_explicitly(self, tmp_path):
        path = tmp_path / "nope.json"
        assert _gate(_result({}), path, save=True) is True
        assert path.exists()


class TestPlaceholderBaseline:
    def test_placeholder_baseline_is_refused(self, tmp_path):
        """
        An all-zero 'pending_real_run' baseline cannot fail, because no F1 can
        drop below zero. The gate must say so rather than reporting a pass.
        """
        path = _write_baseline(tmp_path, {}, model="pending_real_run", mock=False)
        payload = json.loads(path.read_text())
        payload["_meta"].pop("mock_mode")
        path.write_text(json.dumps(payload))
        assert _gate(_result({"security": (5, 0, 0)}), path) is False


class TestModelClassMismatch:
    def test_mock_run_is_not_gated_against_live_baseline(self, tmp_path):
        path = _write_baseline(tmp_path, {"security": 0.9}, model="claude-sonnet-4", mock=False)
        assert _gate(_result({"security": (9, 1, 1)}), path, mock=True) is False

    def test_live_run_is_not_gated_against_mock_baseline(self, tmp_path):
        path = _write_baseline(tmp_path, {"security": 0.2}, model="mock", mock=True)
        assert _gate(_result({"security": (9, 1, 1)}), path, mock=False) is False

    def test_matching_classes_are_compared(self, tmp_path):
        path = _write_baseline(tmp_path, {"security": 0.5}, model="mock", mock=True)
        assert _gate(_result({"security": (10, 0, 0)}), path, mock=True) is True


class TestRegressionDetection:
    def test_clean_run_passes(self, tmp_path):
        path = _write_baseline(tmp_path, {"security": 0.80}, model="mock", mock=True)
        # 8 tp / 2 fp / 2 fn -> F1 0.80
        assert _gate(_result({"security": (8, 2, 2)}), path) is True

    def test_broken_run_fails(self, tmp_path):
        path = _write_baseline(tmp_path, {"security": 0.80}, model="mock", mock=True)
        # Recall collapses: 2 tp / 2 fp / 8 fn -> F1 0.29
        assert _gate(_result({"security": (2, 2, 8)}), path) is False

    def test_drop_within_threshold_passes(self, tmp_path):
        path = _write_baseline(tmp_path, {"security": 0.82}, model="mock", mock=True)
        assert _gate(_result({"security": (8, 2, 2)}), path, threshold=0.05) is True

    def test_improvement_never_fails(self, tmp_path):
        path = _write_baseline(tmp_path, {"security": 0.40}, model="mock", mock=True)
        assert _gate(_result({"security": (10, 0, 0)}), path) is True


class TestMinSupport:
    def test_thin_category_is_not_gated(self, tmp_path):
        """
        One labeled example means F1 can only be 0 or 1. Gating on that turns
        the build into a coin flip rather than a quality signal.
        """
        path = _write_baseline(tmp_path, {"style": 1.0}, model="mock", mock=True)
        # Support here is tp + fn = 1, below min_support, so the category is skipped
        # even though its F1 fell from 1.0 to 0.0.
        assert _gate(_result({"style": (0, 1, 1)}), path, min_support=5) is True

    def test_well_supported_category_is_gated(self, tmp_path):
        path = _write_baseline(tmp_path, {"style": 1.0}, model="mock", mock=True)
        assert _gate(_result({"style": (0, 1, 8)}), path, min_support=5) is False


class TestCleanPrRate:
    def test_rising_false_positive_rate_fails(self, tmp_path):
        """A change that starts commenting on clean PRs is a regression even if F1 holds."""
        path = _write_baseline(tmp_path, {"security": 0.8}, model="mock", mock=True, fp_rate=0.1)
        current = _result({"security": (8, 2, 2)}, fp_rate=0.9)
        assert _gate(current, path) is False

    def test_steady_false_positive_rate_passes(self, tmp_path):
        path = _write_baseline(tmp_path, {"security": 0.8}, model="mock", mock=True, fp_rate=0.5)
        current = _result({"security": (8, 2, 2)}, fp_rate=0.5)
        assert _gate(current, path) is True


@pytest.mark.parametrize("threshold", [0.0, 0.01, 0.10])
def test_threshold_is_honoured(tmp_path, threshold):
    path = _write_baseline(tmp_path, {"bug": 0.90}, model="mock", mock=True)
    current = _result({"bug": (8, 2, 2)})  # F1 0.80, a 0.10 drop
    expected = threshold >= 0.10
    assert _gate(current, path, threshold=threshold) is expected
