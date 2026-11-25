"""Runs the Scratch runner's Node behaviour tests under pytest.

The dart/button ABI and the letterbox geometry live in the runner's JavaScript,
so they are asserted there rather than re-implemented in Python. This exists so
the whole suite stays reachable through one command, and so a machine without
Node skips cleanly instead of failing for the wrong reason.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NODE_TEST_DIR = REPO_ROOT / "tests" / "scratch"


def _node() -> str | None:
    return shutil.which("node")


@pytest.mark.skipif(_node() is None, reason="node is not installed")
def test_scratch_runner_contract() -> None:
    node = _node()
    assert node is not None
    files = sorted(str(p) for p in NODE_TEST_DIR.glob("*.test.js"))
    # `node --test` with no inputs exits 0, so a renamed or moved test file
    # would leave this wrapper green while asserting nothing -- and it is the
    # only pytest-visible coverage of the dart ABI and the letterbox math.
    assert files, f"no Node tests found in {NODE_TEST_DIR}"

    result = subprocess.run(
        [node, "--test", *files],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        pytest.fail("runner contract tests failed:\n" + output)
    # Belt and braces: require the runner to report a non-zero test count.
    assert re.search(r"^.\s*(tests|pass)\s+[1-9]", output, re.MULTILINE), (
        "node reported no tests:\n" + output
    )
