"""The Doctor Assistant client script's unit tests run under Node (tests/js/assistant.test.mjs).

Skipped when Node.js is not installed, like the document poller's."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_the_assistant_script_unit_tests_pass_under_node():
    run = subprocess.run(
        ["node", "--test", str(ROOT / "tests" / "js" / "assistant.test.mjs")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
