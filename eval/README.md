# Sentinel evaluation harness

## What the corpus is

41 fixtures. Every diff is byte-faithful output from `git diff` against a public
open-source repository at a pinned commit. No diff in this directory is written
by hand.

| | count |
|---|---|
| Labeled defects | 22 |
| Clean (no comment expected) | 19 |
| security / bug / performance labels | 10 / 7 / 5 |
| Source repositories | 10 |

Source repos: flask, werkzeug, jinja, requests, urllib3, starlette, fastapi,
express, body-parser, axios.

## How labels are produced

**Labeled fixtures are reverted fixes.** For a real upstream fix commit `SHA`,
the fixture's diff is `git diff SHA SHA^` — the fix, inverted. The new side of
that diff therefore contains the defect exactly as it existed in that project
before maintainers fixed it, and the expected comment describes the defect that
commit removed. Every fixture carries `provenance.source_url` pointing at the
fix, so any label can be checked against the project's own fix rather than
against someone's opinion.

**Clean fixtures are real commits applied forward** — documentation, comments,
typing, and refactors that provably do not change behaviour. They exist to
measure false positives, which is the metric most AI review tools quietly skip.

**Expected line numbers come from git, not from estimation.** `build_corpus.py`
refuses to emit a fixture whose labeled line is not present on the new side of
its own diff.

## Scoring

- **Strict match** — same file, same category, and line within `--line-tolerance`
  (default 5). The tolerance exists because a reviewer may reasonably anchor a
  finding a line or two from the exact statement.
- **Soft match** — same file and category, line ignored.
- **Clean-PR false-positive rate** — share of clean fixtures that drew any comment.
- **Confidence calibration** — predicted confidence bucketed against realized accuracy.

### Only three categories are labeled

`security`, `bug`, and `performance` carry labels. `style` and `suggestion` do
not. Whether a real diff deserves a style note is a matter of a team's house
convention, not ground truth, and inventing those labels would inflate the score
without evidence behind it. Those two categories are still scored and reported;
they simply have no ground truth to score against.

Related: `--min-support` (default 5). A category with fewer labeled examples than
this is reported but **not gated**, because F1 over one or two labels moves in
whole fractions and would make the build fail on noise.

## The two gates

They measure different things and must not be confused.

| Gate | Baseline | What a failure means |
|---|---|---|
| Mock | `baselines/baseline.mock.json` | The pipeline changed shape. The mock gateway emits one fixed comment per reviewed file, so these numbers describe the stub, not review quality. This is a plumbing guard and it runs on every CI build. |
| Real LLM | `baselines/baseline.json` | Review quality regressed. Runs only when `ANTHROPIC_API_KEY` is configured. |

The runner **refuses to compare a mock run against a real-LLM baseline**, or the
reverse, and refuses to gate against a placeholder baseline at all. Before this
was enforced, `baseline.json` held all zeros, which meant no run could ever fail
the gate — no F1 can drop below zero.

A missing baseline is a failure by default. `--save-baseline` mints one, and is
meant to be used deliberately rather than by a CI job that would otherwise
enshrine whatever the behaviour happened to be that day.

## Commands

```bash
# Rebuild the fixtures from upstream git history (needs network on first run)
python eval/scripts/build_corpus.py

# Confirm the committed fixtures still match the manifest
python eval/scripts/build_corpus.py --verify

# Schema and malformed-diff checks (runs in CI, no network)
python eval/scripts/consistency_check.py --fixtures eval/fixtures

# Mock plumbing gate
python eval/scripts/eval_runner.py \
  --fixtures eval/fixtures \
  --baseline eval/baselines/baseline.mock.json \
  --output eval/results.mock.json --gate

# Real-LLM run; mint the quality baseline the first time
ANTHROPIC_API_KEY=... python eval/scripts/eval_runner.py \
  --fixtures eval/fixtures --no-mock \
  --baseline eval/baselines/baseline.json \
  --output eval/results.json --save-baseline

# Retrieval ablation (no-context vs fixture-supplied context)
python eval/scripts/ablation.py --fixtures eval/fixtures --output eval/ablation_results.json
```

## Known limits

Stated plainly, because an evaluation you cannot argue against is not an
evaluation.

- **Reverted fixes are not a random sample.** Every labeled defect is one a
  maintainer eventually judged worth fixing. Real review streams contain far more
  ambiguous code than this corpus does.
- **Clean fixtures skew toward documentation and typing changes.** They include
  some genuine source edits (an `elif` to `if` where the prior branch raises,
  redundant parentheses, a type-alias swap), but a harder negative set would
  include behaviour-preserving refactors of real logic.
- **22 labels is small.** Per-category support ranges from 5 to 10. That is
  enough to catch a pipeline that stops working and not enough to separate two
  prompts that differ by a few points of F1.
- **Single annotator.** The labels and the system were produced by the same
  person. A second annotator on a held-out slice is the next thing this needs.
- **No multi-file defects.** Every fixture touches one file, so the pipeline's
  cross-reference step is exercised but never actually tested against a defect
  that spans files.
- **Mock-mode numbers describe the stub.** The mock gateway comments on every
  reviewed file unconditionally, which is why its clean-PR false-positive rate is
  100%. Do not quote mock-mode figures as results.

## Fixture format

```jsonc
{
  "pr_id": "express_open_redirect",
  "repo": "expressjs/express",
  "is_clean": false,
  "diff": "diff --git ...",              // verbatim git output
  "expected_comments": [
    { "file": "lib/response.js", "line": 915, "category": "security",
      "severity": "critical", "description": "..." }
  ],
  "expected_no_comments": [],
  "context_files": { "lib/response.js": ["...", "..."] },  // real repo context, for ablation
  "provenance": {
    "source_commit": "0867302...",
    "source_url": "https://github.com/expressjs/express/commit/0867302...",
    "direction": "revert",
    "upstream_subject": "Prevent open redirect allow list bypass due to encodeurl",
    "label_basis": "..."
  }
}
```

`fixtures/legacy/` holds the small hand-written rubric examples from the original
build. They are not part of the scored set.
