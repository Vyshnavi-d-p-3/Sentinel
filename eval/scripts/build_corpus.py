"""
Build the evaluation fixture set from real open-source commits.

Every fixture's diff is produced by ``git diff`` against a public repository at a
pinned commit. Nothing in a diff is written by hand, so a reviewer can reproduce
the whole corpus and check that each label matches the upstream project's own
fix.

Two directions:

``revert``   The diff is the INVERSE of a real fix commit (``git diff SHA SHA^``).
             The new side of the diff therefore contains the defect exactly as it
             existed before the project fixed it, and the expected comment
             describes that defect.

``forward``  The diff is the commit as it landed (``git diff SHA^ SHA``). Used for
             clean fixtures: real changes that should draw no review comment.

Usage::

    # Build fixtures into eval/fixtures/ (clones into a local cache on first run)
    python eval/scripts/build_corpus.py

    # Rebuild into a temp dir and diff against what is committed
    python eval/scripts/build_corpus.py --verify

Requires network access on first run to clone the upstream repositories. CI does
not run this; it consumes the committed fixtures.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST = REPO_ROOT / "eval" / "corpus" / "manifest.json"
DEFAULT_OUT = REPO_ROOT / "eval" / "fixtures"
DEFAULT_CACHE = REPO_ROOT / "eval" / "corpus" / ".cache"

CLONE_DEPTH = 2500
MODULE_HEADER_LINES = 40
NEIGHBOUR_LINES = 60

logging.basicConfig(level=logging.INFO, format="%(levelname)s build_corpus: %(message)s")
logger = logging.getLogger("build_corpus")

EXIT_OK = 0
EXIT_BUILD_ERROR = 1
EXIT_VERIFY_FAILED = 2

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def git(repo_dir: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args], capture_output=True, text=True
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo_dir}: {proc.stderr.strip()}")
    return proc.stdout


def ensure_repo(cache: Path, repo: str, url: str, commit: str) -> Path:
    """Clone the repo into the cache if needed, deepening until ``commit`` exists."""
    repo_dir = cache / repo.replace("/", "_")
    if not (repo_dir / ".git").exists():
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        logger.info("cloning %s", repo)
        subprocess.run(
            ["git", "clone", "--quiet", "--single-branch", f"--depth={CLONE_DEPTH}", url, str(repo_dir)],
            check=True,
            env={"GIT_LFS_SKIP_SMUDGE": "1", "PATH": "/usr/bin:/bin:/usr/local/bin"},
        )
    have = subprocess.run(
        ["git", "-C", str(repo_dir), "cat-file", "-e", f"{commit}^{{commit}}"],
        capture_output=True,
    )
    if have.returncode != 0:
        logger.info("deepening %s for %s", repo, commit[:12])
        git(repo_dir, "fetch", f"--depth={CLONE_DEPTH * 4}", "origin", check=False)
    return repo_dir


def build_diff(repo_dir: Path, commit: str, direction: str, path: str) -> str:
    """Byte-faithful unified diff for one file, in the requested direction."""
    if direction == "revert":
        left, right = commit, f"{commit}^"
    else:
        left, right = f"{commit}^", commit
    return git(repo_dir, "diff", "--no-color", "-U3", left, right, "--", path)


def new_side_lines(diff: str) -> set[int]:
    """Line numbers present on the new side of the diff (added plus context)."""
    lines: set[int] = set()
    current = 0
    for line in diff.splitlines():
        m = _HUNK.match(line)
        if m:
            current = int(m.group(1))
            continue
        if line.startswith(("+++", "---", "diff ", "index ", "similarity ", "rename ")):
            continue
        if line.startswith("-"):
            continue
        if line.startswith("+") or not line.startswith("\\"):
            lines.add(current)
            current += 1
    return lines


def added_line_numbers(diff: str) -> set[int]:
    lines: set[int] = set()
    current = 0
    for line in diff.splitlines():
        m = _HUNK.match(line)
        if m:
            current = int(m.group(1))
            continue
        if line.startswith(("+++", "---", "diff ", "index ")):
            continue
        if line.startswith("-"):
            continue
        if line.startswith("+"):
            lines.add(current)
        if line.startswith("+") or not line.startswith("\\"):
            current += 1
    return lines


def context_chunks(repo_dir: Path, commit: str, direction: str, path: str, diff: str) -> list[str]:
    """
    Real repository context a retriever would plausibly surface for this file.

    Chunk 1 is the file's module header (imports and top-of-file definitions).
    Chunk 2 is the region immediately above the first hunk. Both are taken from
    the same tree the diff's new side comes from, so nothing is invented.
    """
    tree = commit if direction == "revert" else commit
    # New side of a revert is the parent; new side of a forward diff is the commit.
    tree = f"{commit}^" if direction == "revert" else commit
    try:
        content = git(repo_dir, "show", f"{tree}:{path}")
    except RuntimeError:
        return []
    lines = content.splitlines()
    chunks: list[str] = []
    header = "\n".join(lines[:MODULE_HEADER_LINES]).strip()
    if header:
        chunks.append(f"# {path} (module header, lines 1-{min(MODULE_HEADER_LINES, len(lines))})\n{header}")
    first_hunk = min(new_side_lines(diff), default=0)
    if first_hunk > 6:
        start = max(0, first_hunk - NEIGHBOUR_LINES - 1)
        end = max(0, first_hunk - 2)
        body = "\n".join(lines[start:end]).strip()
        if body:
            chunks.append(f"# {path} (lines {start + 1}-{end})\n{body}")
    return chunks


def build_fixture(manifest: dict, entry: dict, cache: Path) -> dict:
    repo = entry["repo"]
    url = manifest["repos"][repo]
    repo_dir = ensure_repo(cache, repo, url, entry["commit"])
    diff = build_diff(repo_dir, entry["commit"], entry["direction"], entry["path"])
    if not diff.strip():
        raise RuntimeError(f"{entry['id']}: empty diff for {entry['path']} at {entry['commit'][:12]}")

    is_clean = bool(entry.get("is_clean"))
    expected = entry.get("expected_comments", [])

    # Every labeled line must actually exist on the new side of the diff.
    present = new_side_lines(diff)
    for comment in expected:
        if comment["line"] not in present:
            raise RuntimeError(
                f"{entry['id']}: expected line {comment['line']} is not on the new side of the diff "
                f"(new-side range {min(present, default=0)}-{max(present, default=0)})"
            )
        if comment["file"] != entry["path"]:
            raise RuntimeError(f"{entry['id']}: expected file {comment['file']} != manifest path {entry['path']}")

    subject = entry.get("upstream_subject", "")
    title = f"Revert: {subject}" if entry["direction"] == "revert" else subject

    return {
        "pr_id": entry["id"],
        "repo": repo,
        "pr_number": 0,
        "pr_title": title,
        "is_clean": is_clean,
        "diff": diff,
        "expected_comments": expected,
        "expected_no_comments": entry.get("expected_no_comments", []),
        "context_files": {entry["path"]: context_chunks(repo_dir, entry["commit"], entry["direction"], entry["path"], diff)},
        "provenance": {
            "source_repo": repo,
            "source_commit": entry["commit"],
            "source_url": entry["source_url"],
            "direction": entry["direction"],
            "upstream_subject": subject,
            "label_basis": (
                "Diff is the inverse of the cited fix commit; the expected comment describes the "
                "defect that commit removed."
                if entry["direction"] == "revert"
                else "Real upstream commit that does not change behaviour; no comment expected."
            ),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Sentinel eval fixtures from real OSS commits")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--verify", action="store_true", help="Rebuild and compare against committed fixtures")
    args = parser.parse_args()

    manifest = json.loads(args.manifest.read_text())
    out_dir = args.out
    built: dict[str, dict] = {}

    for entry in manifest["fixtures"]:
        try:
            built[entry["id"]] = build_fixture(manifest, entry, args.cache)
        except Exception as exc:
            logger.error("%s", exc)
            return EXIT_BUILD_ERROR

    labeled = sum(1 for f in built.values() if not f["is_clean"])
    logger.info("built %d fixtures (%d labeled, %d clean)", len(built), labeled, len(built) - labeled)

    if args.verify:
        failed = False
        for fid, payload in built.items():
            path = out_dir / f"{fid}.json"
            if not path.exists():
                logger.error("missing committed fixture %s", path.name)
                failed = True
                continue
            if json.loads(path.read_text()) != payload:
                logger.error("committed fixture differs from rebuild: %s", path.name)
                failed = True
        extra = {p.stem for p in out_dir.glob("*.json")} - set(built)
        for name in sorted(extra):
            logger.error("fixture not in manifest: %s.json", name)
            failed = True
        if failed:
            return EXIT_VERIFY_FAILED
        logger.info("verify OK: committed fixtures match the manifest")
        return EXIT_OK

    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("*.json"):
        stale.unlink()
    for fid, payload in built.items():
        (out_dir / f"{fid}.json").write_text(json.dumps(payload, indent=2) + "\n")
    logger.info("wrote %d fixtures to %s", len(built), out_dir)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
