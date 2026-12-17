"""fyp2mp3 FastAPI package.

``python -m fyp2mp3.api`` starts a local uvicorn server (host 127.0.0.1) for
the AntV G6 frontend; ``fyp2mp3.api.create_app`` is the importable app
factory used by tests.
"""
from __future__ import annotations

DEFAULT_HOST = "127.0.0.1"


def run_server(*, host: str = DEFAULT_HOST, port: int | None = None,
               reload: bool = False, cfg: dict | None = None) -> None:
    """Serve the API over uvicorn (the one launcher both the CLI command and
    ``python -m fyp2mp3.api`` use).

    With ``reload`` uvicorn re-imports the app in a watcher subprocess, so the
    factory resolves config from env/config.yaml there (an app object can't
    cross the process boundary); otherwise the pre-loaded ``cfg`` is used.
    """
    import uvicorn

    from .app import DEFAULT_PORT, create_app

    uvicorn.run(
        "fyp2mp3.api.app:create_app" if reload else create_app(cfg),
        factory=reload,
        host=host,
        port=port if port is not None else DEFAULT_PORT,
        reload=reload,
        log_level="info",
    )


def main() -> int:  # pragma: no cover - convenience launcher
    import argparse

    from .app import DEFAULT_PORT

    parser = argparse.ArgumentParser(
        prog="python -m fyp2mp3.api",
        description="fyp2mp3 local API server (FastAPI + uvicorn)",
    )
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help=f"bind host (default {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"bind port (default {DEFAULT_PORT})")
    parser.add_argument("--reload", action="store_true",
                        help="auto-reload on code changes (development)")
    args = parser.parse_args()

    run_server(host=args.host, port=args.port, reload=args.reload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
