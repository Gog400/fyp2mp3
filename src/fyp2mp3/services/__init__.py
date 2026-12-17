"""Service layer: CLI/HTTP-agnostic orchestration of the domain modules.

Everything terminal-specific (argparse, printing, progress bars, prompts)
stays in ``cli.py``; everything HTTP-specific (status codes, Pydantic request
models) stays in ``api/``. This package holds the *domain workflows* both of
them share: registry/library management, graph workspaces, YouTube discovery
pulls, downloads and system info.

Conventions
-----------
* Service functions take the effective ``cfg`` dict (see ``config.load_config``)
  and open **short-lived connections** via ``db.open_db`` — one transaction per
  call, commit/rollback/close handled by the context manager. That is the same
  pattern the CLI uses, and it is what makes the service layer safe under
  concurrent HTTP requests (WAL: many readers, one writer, 5s busy timeout).
* Functions return **pure Python objects** — dicts of plain values, or the
  domain dataclasses from ``finder``/``expander`` — never rendered strings.
* Errors are raised as :class:`ServiceError` subclasses so both surfaces can
  translate them (CLI → message + exit code, API → HTTP status):

    - :class:`NotFoundError`   → CLI exit 1  / HTTP 404
    - :class:`ConflictError`   → CLI exit 1  / HTTP 409
    - :class:`InvalidInputError` → CLI exit 1 / HTTP 400
"""
from __future__ import annotations


class ServiceError(Exception):
    """Base class for service-layer errors (safe to show to a caller)."""


class NotFoundError(ServiceError):
    """A requested entity (track/session/file) does not exist."""


class ConflictError(ServiceError):
    """The request conflicts with existing state (e.g. non-empty session)."""


class InvalidInputError(ServiceError, ValueError):
    """The request payload/input is invalid (bad id, missing folder, ...)."""


from . import (library, graphs, discovery, downloads, enrich, queue, system,  # noqa: E402,F401
               settings)

__all__ = [
    "ServiceError",
    "NotFoundError",
    "ConflictError",
    "InvalidInputError",
    "library",
    "graphs",
    "discovery",
    "downloads",
    "enrich",
    "queue",
    "system",
    "settings",
]
