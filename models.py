from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

HISTORY_LIMIT = 100


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass
class Song:
    path: Path
    file_hash: str
    title: str
    artist: str | None
    album: str | None
    genre: str | None
    year: int | None
    duration: int | None
    format: str
    file_size: int
    mtime_ns: int
    scan_time: str
    id: int | None = None
    # First successful import, independent of edits and subsequent scans.
    added_at: str | None = None


@dataclass(frozen=True)
class DeletedSong:
    """A historical snapshot, not a live Song or a reference to audio bytes."""

    song_id: int
    path: Path
    title: str
    artist: str | None
    album: str | None
    genre: str | None
    year: int | None
    duration: int | None
    format: str
    file_size: int
    added_at: str
    deleted_at: str


@dataclass
class DuplicateRecord:
    duplicate_path: Path
    original_path: Path
    file_hash: str


@dataclass
class SyncReport:
    total_files_on_disk: int = 0
    added: int = 0
    updated: int = 0
    moved: int = 0
    unchanged: int = 0
    removed: int = 0
    failed: int = 0
    failed_paths: list[Path] = field(default_factory=list)
    duplicates: list[DuplicateRecord] = field(default_factory=list)
    elapsed_seconds: float = 0.0
