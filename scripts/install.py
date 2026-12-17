#!/usr/bin/env python3
"""One-command setup for fyp2mp3 on Windows, macOS and Linux.

    python scripts/install.py            # create .venv + install with the UI
    python scripts/install.py --recreate # rebuild the venv from scratch
    python scripts/install.py --extras api   # CLI + web UI, no bundled ffmpeg

What it does, in order:
  1. checks the Python version (3.10+);
  2. creates ``.venv`` next to the repo (unless ``--no-venv``);
  3. ``pip install -e ".[all]"`` (editable, so ``git pull`` updates the code);
  4. copies ``config.example.yaml`` -> ``config.yaml`` on first run;
  5. prints the exact command to launch the UI or the CLI on this OS.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIN_PY = (3, 10)


def _venv_python(venv: Path) -> Path:
    if sys.platform.startswith("win"):
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _run(cmd: list[str], **kw) -> int:
    print("  $", " ".join(str(c) for c in cmd))
    return subprocess.call([str(c) for c in cmd], **kw)


def _launch_hint() -> str:
    if sys.platform.startswith("win"):
        return "fyp2mp3.cmd web          (or: .venv\\Scripts\\fyp2mp3.exe web)"
    return "./fyp2mp3.sh web          (or: .venv/bin/fyp2mp3 web)"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--recreate", action="store_true",
                    help="delete and rebuild .venv first")
    ap.add_argument("--no-venv", action="store_true",
                    help="install into the current interpreter instead of .venv")
    ap.add_argument("--extras", default="all",
                    help="optional extras to install: all|api|ffmpeg|none "
                         "(default: all)")
    args = ap.parse_args(argv)

    if sys.version_info < MIN_PY:
        print(f"fyp2mp3 needs Python {MIN_PY[0]}.{MIN_PY[1]}+, "
              f"this is {sys.version.split()[0]}.", file=sys.stderr)
        return 1
    print(f"# Python {sys.version.split()[0]} on {sys.platform}")

    venv = ROOT / ".venv"
    if args.recreate and venv.exists():
        print(f"# removing {venv}")
        shutil.rmtree(venv, ignore_errors=True)

    py = Path(sys.executable)
    if not args.no_venv:
        if not venv.exists():
            print(f"# creating virtualenv at {venv}")
            if _run([sys.executable, "-m", "venv", str(venv)]) != 0:
                print("could not create the virtualenv.", file=sys.stderr)
                return 1
        py = _venv_python(venv)
        if not py.exists():
            print(f"virtualenv python not found at {py}", file=sys.stderr)
            return 1

    extras = "" if args.extras in ("", "none") else f"[{args.extras}]"
    print("# installing fyp2mp3" + extras)
    if _run([str(py), "-m", "pip", "install", "--upgrade", "pip"]) != 0:
        print("! pip self-upgrade failed - continuing", file=sys.stderr)
    if _run([str(py), "-m", "pip", "install", "-e", f".{extras}"], cwd=ROOT) != 0:
        print("install failed.", file=sys.stderr)
        return 1

    cfg = ROOT / "config.yaml"
    example = ROOT / "config.example.yaml"
    if not cfg.exists() and example.exists():
        shutil.copyfile(example, cfg)
        print(f"# created {cfg.name} from the example - edit it to taste")

    print()
    print("# done. Next steps")
    print(f"  start the UI:   {_launch_hint()}")
    print("  CLI help:       "
          + ("fyp2mp3.cmd --help" if sys.platform.startswith("win")
             else "./fyp2mp3.sh --help"))
    print("  config:         edit config.yaml (cookies / proxy / output_dir)")
    print("  ffmpeg:         if it is not installed, run "
          "`pip install fyp2mp3[ffmpeg]` for a bundled binary")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
