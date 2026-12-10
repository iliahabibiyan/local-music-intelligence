from dataclasses import dataclass, field
from pathlib import Path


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
    duplicates: list[DuplicateRecord] = field(default_factory=list)
    elapsed_seconds: float = 0.0
