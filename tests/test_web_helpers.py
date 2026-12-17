"""Node-based unit tests for the pure frontend helpers (src/fyp2mp3/web).

These run the helpers file in Node (no DOM, no G6) and assert the exact
clamp/split/format/escape contracts the G6 node renderer and the track widget
depend on — so a refactor of either side cannot silently change what users see.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

from steps import case

HELPER_RUNNER = Path(__file__).parent / "web_helpers.mjs"


@case("web.helpers.pure-functions",
      "all src/fyp2mp3/web/app.helpers.js pure functions hold their contracts in Node",
      "web", "positive")
@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_web_helpers():
    res = subprocess.run([shutil.which("node"), str(HELPER_RUNNER)],
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, f"helper tests failed:\n{res.stdout}\n{res.stderr}"
    assert "FAIL" not in res.stdout
