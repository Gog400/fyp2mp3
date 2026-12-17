"""Pydantic request/response schemas for the fyp2mp3 API.

The response models are deliberately **loose** (``dict`` fields typed as
``dict[str, Any]``) where the payload is a domain dict from the service layer
— the service layer is the source of truth for shape, and these models exist
for OpenAPI documentation, validation of *inputs*, and G6 contract checking of
*outputs* (``G6Node``/``G6Edge``/``G6GraphData`` enforce the string-id +
``data``-object contract statically).
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------- #
# generic envelopes
# --------------------------------------------------------------------------- #
class EventsResponse(BaseModel):
    events: list[dict[str, Any]]
    count: int
    cursor: Optional[int] = None


# --------------------------------------------------------------------------- #
# registry / library
# --------------------------------------------------------------------------- #
class TrackOut(BaseModel):
    """One permanent-registry track record (all DB columns preserved).

    ``artist`` is NULL-able in the schema (v2 relaxed the NOT NULL) so the
    response model mirrors that instead of failing serialization on unknown
    artists.
    """
    id: str
    state: Literal["downloaded", "blacklisted", "previously_seen"]
    title: str = ""
    artist: Optional[str] = None
    url: str = ""
    source: str = ""
    album: str = ""
    genre: str = ""
    file_path: str = ""
    first_seen_at: str = ""
    downloaded_at: Optional[str] = None
    blacklisted_at: Optional[str] = None
    created_at: str = ""

    model_config = {"extra": "allow"}


class TrackListResponse(BaseModel):
    tracks: list[dict[str, Any]]
    count: int


class StateChangeRequest(BaseModel):
    state: Literal["downloaded", "blacklisted", "previously_seen"]


class ScanRequest(BaseModel):
    folder: str = Field(..., min_length=1, description="Media folder to scan")


class LibraryPathRequest(BaseModel):
    path: str = Field(..., min_length=1,
                      description="A library scan folder (absolute path)")


class SettingsUpdateRequest(BaseModel):
    """A (partial) set of runtime-setting updates, keyed by editable key."""
    values: dict[str, Any] = Field(
        default_factory=dict,
        description="key -> value for each setting to validate + persist")


class ArtistEnrichRequest(BaseModel):
    """Which artist-less tracks a recovery pass should consider."""
    ids: list[str] = Field(
        default_factory=list,
        description="Track ids to consider (empty = any missing-artist track)")
    limit: int | None = Field(
        None, ge=1, le=50,
        description="Max tracks to check in this pass (defaults to the setting)")


# --------------------------------------------------------------------------- #
# discovery
# --------------------------------------------------------------------------- #
class FindRequest(BaseModel):
    seeds: list[str] = Field(..., min_length=1,
                             description="Seed URLs or video ids")
    limit: int = Field(25, ge=1, le=100, description="Candidates per seed")
    max_total: int = Field(50, ge=1, le=200, description="Cap on total results")


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1)
    count: int = Field(20, ge=1, le=50)


class FetchTrackRequest(BaseModel):
    video_id: str = Field(..., min_length=1)


class RadioRequest(BaseModel):
    seed_id: str = Field(..., min_length=1)
    limit: int = Field(25, ge=1, le=100)


class ExpandFolderRequest(BaseModel):
    folder: str = Field(..., min_length=1)
    per_seed: int = Field(10, ge=1, le=50)
    max_total: int = Field(50, ge=1, le=200)


# --------------------------------------------------------------------------- #
# downloads
# --------------------------------------------------------------------------- #
class DownloadRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)
    tracks: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Candidate track dicts (id/url/title/artist/source)")
    model_config = {"extra": "forbid"}


class QueueEnqueueRequest(BaseModel):
    """Track ids (or YouTube URLs) to add to the background download queue."""
    track_ids: list[str] = Field(..., min_length=1,
                                  description="YouTube URLs or video ids")


class QueueDestinationRequest(BaseModel):
    """Choose the folder the current batch will be downloaded into."""
    folder: str = Field("", description="Absolute download folder path "
                                         "(empty clears the destination)")


class QueueItem(BaseModel):
    """One persisted download-queue row (metadata is a stored snapshot)."""
    id: int
    track_id: str
    status: Literal["pending", "downloading", "completed",
                    "failed", "paused", "cancelled"]
    title: str = ""
    artist: str = ""
    url: str = ""
    error_message: str = ""
    added_at: str = ""
    completed_at: Optional[str] = None


class QueueStatusResponse(BaseModel):
    """The frontend's queue payload: counters + worker state + all rows."""
    items: list[QueueItem] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    downloaded: int = 0
    not_downloaded: int = 0
    total: int = 0
    last_completed: Optional[str] = Field(
        None, description="Track id of the most recently completed download "
                          "(drives the panel's open-in-finder button)")
    output_dir: str = Field(
        "", description="The download destination chosen for the queue "
                        "('' until the user sets one; downloads are paused/wait "
                        "until it is set)")
    worker: dict[str, bool] = Field(
        default_factory=dict,
        description="{running, paused} — running means the API worker "
                    "last polled within the heartbeat TTL")
    download_delay: list[float] = Field(
        default_factory=list,
        description="[base, jitter] of the explicit inter-download pause "
                    "(seconds); base 0 = no explicit pause")


# --------------------------------------------------------------------------- #
# graph workspaces
# --------------------------------------------------------------------------- #
class GraphNewRequest(BaseModel):
    seeds: list[str] = Field(..., min_length=1,
                             description="Seed URLs / video ids")
    session: Optional[str] = Field(
        None, description="Explicit session name; omit to mint a new auto-named one")
    force: bool = Field(False, description="Rewrite a non-empty existing session")


class MixedSessionRequest(BaseModel):
    """Create a session from mixed sources (links + library + folders)."""
    links: list[str] = Field(
        default_factory=list, description="YouTube URLs or video ids")
    library_ids: list[str] = Field(
        default_factory=list, description="Local-library track ids (video ids)")
    folders: list[str] = Field(
        default_factory=list,
        description="Folder paths to scan recursively for supported audio files")
    session: Optional[str] = Field(
        None, description="Explicit session name; omit to mint a new auto-named one")
    force: bool = Field(False, description="Rewrite a non-empty existing session")


class GraphExpandRequest(BaseModel):
    track_id: str = Field(..., min_length=1,
                          description="Track id (or URL) of the node to expand")
    count: Optional[int] = Field(
        None, ge=1, le=50,
        description="Children to attach; omitted = the configured "
                    "branching_count")
    session: Optional[str] = None


class GraphDiscardRequest(BaseModel):
    track_ids: list[str] = Field(..., min_length=1)
    session: Optional[str] = None


class GraphCreateRequest(BaseModel):
    name: Optional[str] = Field(
        None, description="session name; omit to auto-name (graph_N)")


class GraphRenameRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)


class GraphImportRequest(BaseModel):
    session: Optional[str] = None
    # Inline snapshot alternative to a server-side path:
    snapshot: Optional[Any] = None
    path: Optional[str] = None
    # Import-as-a-new-session: the name to mint (auto-suffixed when taken).
    name: Optional[str] = None
    force: bool = False


class SessionExportRequest(BaseModel):
    """Options for a shareable session export (see ``session_io``)."""
    session: Optional[str] = None
    # When set, the payload is written server-side to this path (CLI parity);
    # otherwise the payload itself is returned for the browser to download.
    path: Optional[str] = None
    downloaded_only: bool = False
    exclude_blacklisted: bool = False
    include_discards: bool = False


# --------------------------------------------------------------------------- #
# AntV G6 payload contract (enforced statically in responses)
# --------------------------------------------------------------------------- #
class G6NodeData(BaseModel):
    """Everything a G6 custom node / popup needs, in one place."""
    label: str = ""
    title: str = ""
    artist: str = ""
    trackId: str = ""
    nodeId: Optional[str] = None
    state: str = "previously_seen"
    downloaded: bool = False
    blacklisted: bool = False
    artworkUrl: str = ""
    thumbnail: str = ""
    watchUrl: str = ""
    file_path: str = ""
    source: str = ""
    album: str = ""
    genre: str = ""
    firstSeenAt: str = ""
    downloadedAt: Optional[str] = None
    blacklistedAt: Optional[str] = None
    model_config = {"extra": "allow"}


class G6Node(BaseModel):
    id: str
    data: G6NodeData


class G6EdgeData(BaseModel):
    relationship: str = "recommended"
    rank: Optional[int] = None
    recommendedAt: Optional[str] = None
    model_config = {"extra": "allow"}


class G6Edge(BaseModel):
    id: str
    source: str
    target: str
    data: G6EdgeData


class G6GraphData(BaseModel):
    """The strict G6 ``GraphData`` envelope the frontend consumes."""
    nodes: list[G6Node] = Field(default_factory=list)
    edges: list[G6Edge] = Field(default_factory=list)
    session: Optional[dict[str, Any]] = None
    roots: list[str] = Field(default_factory=list)
    discards: list[str] = Field(default_factory=list)
    stats: Optional[dict[str, Any]] = None
