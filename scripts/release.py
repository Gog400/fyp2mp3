#!/usr/bin/env python3
"""Build the release artifacts for fyp2mp3 (wheel + sdist) in ``dist/``.

    python scripts/release.py              # tests, then wheel + sdist
    python scripts/release.py --check-only # run the unit tests and stop
    python scripts/release.py --skip-tests # build only

``build`` is installed into a throwaway directory when it is missing, so the
project venv stays clean. The wheel is smoke-checked to contain the bundled web
UI (``fyp2mp3/web/...``) — that is what makes ``pip install fyp2mp3[api]`` and
``fyp2mp3 web`` work with no source checkout.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"

WHEEL_MUST_HAVE = [
    "fyp2mp3/web/index.html",
    "fyp2mp3/web/app.js",
    "fyp2mp3/web/app.helpers.js",
    "fyp2mp3/web/vendor/g6.min.js",
    "fyp2mp3/web/vendor/dagre.min.js",
    "fyp2mp3/web/github-mark.svg",
]


def _run(cmd: list[str], **kw) -> int:
    print("  $", " ".join(str(c) for c in cmd))
    return subprocess.call([str(c) for c in cmd], **kw)


def _build_cmd() -> tuple[list[str], dict]:
    """The ``python -m build`` command plus the env it needs."""
    env = dict(os.environ)
    if subprocess.run([sys.executable, "-c", "import build"],
                      capture_output=True).returncode == 0:
        return [sys.executable, "-m", "build"], env
    scratch = Path(tempfile.mkdtemp(prefix="fyp2mp3-build-"))
    print(f"# installing `build` into {scratch}")
    if _run([sys.executable, "-m", "pip", "install", "--quiet",
             "--target", str(scratch), "build"]) != 0:
        raise SystemExit("could not install the `build` package")
    env["PYTHONPATH"] = str(scratch) + os.pathsep + env.get("PYTHONPATH", "")
    return [sys.executable, "-m", "build"], env


def _check_wheel(wheel: Path) -> bool:
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
    missing = [n for n in WHEEL_MUST_HAVE if n not in names]
    if missing:
        print(f"! wheel is missing packaged assets: {missing}", file=sys.stderr)
        return False
    print(f"# wheel ok: {wheel.name} ({wheel.stat().st_size // 1024} KB, "
          f"web UI bundled)")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check-only", action="store_true",
                    help="run the unit tests and stop (no build)")
    ap.add_argument("--skip-tests", action="store_true",
                    help="build without running the test suite first")
    args = ap.parse_args(argv)

    if not args.skip_tests:
        print("# running unit tests")
        if _run([sys.executable, "-m", "pytest", "tests/",
                 "--ignore=tests/test_e2e.py", "-q"], cwd=ROOT) != 0:
            print("tests failed - not building a release.", file=sys.stderr)
            return 1
    if args.check_only:
        return 0

    DIST.mkdir(exist_ok=True)
    for stale in list(DIST.glob("*.whl")) + list(DIST.glob("*.tar.gz")):
        stale.unlink()

    cmd, env = _build_cmd()
    print("# building wheel + sdist")
    if subprocess.call(cmd + ["--outdir", str(DIST)], cwd=ROOT, env=env) != 0:
        print("build failed.", file=sys.stderr)
        return 1

    wheels = sorted(DIST.glob("*.whl"))
    if not wheels or not _check_wheel(wheels[-1]):
        return 1
    print(f"# artifacts in {DIST}")
    for p in sorted(DIST.glob("*")):
        print(f"  {p.name} ({p.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
