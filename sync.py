"""Incremental library sync. Audio files are only ever opened for reading."""

import os
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from time import perf_counter

from database import MusicLibraryDB
from models import DuplicateRecord, Song, SyncReport, utc_now
from scanner import compute_file_hash, find_music_files, normalize_text, read_metadata


class SyncError(Exception):
    """A safe, actionable reason to cancel the entire sync."""


def _fingerprint(stat: os.stat_result) -> tuple[int, ...]:
    # A replacement can have the exact same length and modification time.
    return stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_size, stat.st_mtime_ns


@dataclass(frozen=True)
class DiskFile:
    path: Path
    file_hash: str
    snapshot: os.stat_result

    @property
    def size(self) -> int:
        return self.snapshot.st_size

    @property
    def mtime_ns(self) -> int:
        return self.snapshot.st_mtime_ns

    def check_stable(self) -> None:
        if _fingerprint(self.path.lstat()) != _fingerprint(self.snapshot):
            raise SyncError(f"File changed during scan; retry after download: {self.path}")


@dataclass
class Track:
    """One content group: a primary file, zero or more copies and a planned DB write."""

    primary: DiskFile
    copies: list[DiskFile]
    song_id: int | None
    write: Song | None  # None if already up to date
    moved: bool = False


def _identity(root: Path) -> tuple[str, str]:
    stat = root.stat()
    # Some Windows file IDs do not fit into a signed SQLite INTEGER.
    return str(stat.st_dev), str(stat.st_ino)


def _check_root(
    db: MusicLibraryDB, root: Path, identity: tuple[str, str], old_paths: dict, confirm: bool,
) -> bool:
    """Validate the root and return whether cached hashes can be trusted."""
    saved = db.get_root()
    if saved is None:
        # A v2 database has no saved root: never prune a different collection.
        if any(not Path(path).is_relative_to(root) for path in old_paths):
            raise SyncError("Existing songs are outside this folder. Select the original root or use another --db.")
        return False  # No saved identity, including the first sync after v2.
    if Path(saved["path"]) != root:
        raise SyncError(f"This database belongs to {saved['path']}. Use another --db for a different folder.")
    same_directory = identity == (saved["device"], saved["inode"])
    if not same_directory and not confirm:
        raise SyncError("Library directory identity changed. Check the drive and folder before using --confirm-removals.")
    return same_directory


def _arrival_ns(stat: os.stat_result) -> int:
    # Only a tie-breaker for files discovered together, never a claim of download time.
    if hasattr(stat, "st_birthtime_ns"):
        return stat.st_birthtime_ns
    if os.name == "nt":  # Older Python on Windows
        return stat.st_ctime_ns
    return stat.st_mtime_ns


def _inventory(paths: list[Path], cache: dict, verify: bool) -> dict[str, list[DiskFile]]:
    groups: dict[str, list[DiskFile]] = {}
    for path in paths:
        stat = path.lstat()
        if not S_ISREG(stat.st_mode):
            raise SyncError(f"File changed type during scan; retry: {path}")
        size, mtime = stat.st_size, stat.st_mtime_ns
        old = cache.get(str(path))
        cached = (
            not verify and old is not None
            and old["file_size"] == size and old["mtime_ns"] == mtime
        )
        digest = old["file_hash"] if cached else compute_file_hash(path)
        file = DiskFile(path, digest, stat)
        if not cached:
            file.check_stable()
        groups.setdefault(digest, []).append(file)
    return groups


def _known_track(db: MusicLibraryDB, old: dict, files: list[DiskFile], now: str, report: SyncReport) -> Track:
    # Prefer the current canonical path even if another copy sorts before it.
    primary = next((f for f in files if str(f.path) == old["path"]), files[0])
    moved = str(primary.path) != old["path"]
    copies = [f for f in files if f is not primary]
    song_id = old["id"]
    if not moved and (primary.size, primary.mtime_ns) == (old["file_size"], old["mtime_ns"]):
        report.unchanged += 1
        return Track(primary, copies, song_id, None)

    # Same bytes: keep metadata, identity and original added_at. Only refresh a
    # filename-derived title if the file was renamed and the title really was missing.
    song = db.get_song_by_id(song_id)
    if song is None:
        raise SyncError(f"Missing indexed song: {song_id}")
    if moved:
        report.moved += 1
        if song.path.stem != primary.path.stem and song.title == normalize_text(song.path.stem):
            parsed = read_metadata(primary.path, primary.file_hash, primary.size, primary.mtime_ns)
            if parsed is not None:
                song.title = parsed.title
    else:
        report.updated += 1
    song.path = primary.path
    song.format = primary.path.suffix.lower().lstrip(".")
    song.file_size, song.mtime_ns = primary.size, primary.mtime_ns
    song.scan_time = now
    return Track(primary, copies, song_id, song, moved)


def _plan(db: MusicLibraryDB, groups: dict, by_path: dict, by_hash: dict, now: str, report: SyncReport) -> list[Track]:
    tracks: list[Track] = []
    for digest, files in groups.items():
        # Exact content always wins over path. This handles path swaps and a
        # renamed file whose previous path was immediately reused for new music.
        if digest in by_hash:
            tracks.append(_known_track(db, by_hash[digest], files, now, report))
            continue

        # Unknown bytes at a known path count as an edit only if the old bytes
        # have not survived anywhere else in this inventory.
        primary = files[0]
        song_id = None
        for file in files:
            old = by_path.get(str(file.path))
            if old is not None and old["file_hash"] not in groups:
                primary, song_id = file, old["id"]
                break
        song = read_metadata(primary.path, digest, primary.size, primary.mtime_ns)
        if song is None:
            # An unreadable tag or unfinished download is not a deletion.
            report.failed_paths.extend(f.path for f in files)
            report.failed += len(files)
            continue
        song.scan_time = now
        if song_id is None:
            song.added_at = now
            report.added += 1
        else:
            report.updated += 1
        tracks.append(Track(primary, [f for f in files if f is not primary], song_id, song))
    return tracks


def _removals(by_path: dict, paths: list[Path], tracks: list[Track], report: SyncReport, confirm: bool) -> list[int]:
    kept = {t.song_id for t in tracks if t.song_id is not None}
    failed = {str(p) for p in report.failed_paths}
    listed = {str(p) for p in paths}
    removed = []
    for path, old in by_path.items():
        if old["id"] in kept or path in failed:
            continue
        if path not in listed:
            # Guard against traversal omissions and files reappearing mid-sync.
            try:
                Path(path).lstat()
            except FileNotFoundError:
                pass
            else:
                raise SyncError(f"An unlisted file still exists. Check access and retry: {path}")
        removed.append(old["id"])

    count = len(removed)
    if not confirm and (count >= 100 or (count >= 10 and count * 4 >= len(by_path))):
        raise SyncError(
            f"{count} of {len(by_path)} songs would disappear. No changes saved. "
            "Check storage and permissions, then use sync --confirm-removals if intentional."
        )
    return sorted(removed)


def _apply(db: MusicLibraryDB, tracks: list[Track], removed: list[int], now: str, report: SyncReport) -> None:
    db.archive_removed(removed, now)
    report.removed = len(removed)
    db.stage_moves([t.song_id for t in tracks if t.moved and t.song_id is not None])
    duplicates = []
    # In a single batch all additions share a timestamp. Insert oldest first
    # so id DESC also gives a useful order on the first import.
    for track in sorted(tracks, key=lambda t: (_arrival_ns(t.primary.snapshot), str(t.primary.path))):
        song_id = track.song_id
        if track.write is not None:
            if song_id is None:
                song_id = db.insert_song(track.write, commit=False)
            else:
                db.update_song(song_id, track.write, commit=False)
        if song_id is None:
            raise SyncError("Cannot assign a canonical song ID.")
        for copy in track.copies:
            report.duplicates.append(DuplicateRecord(copy.path, track.primary.path, copy.file_hash))
            duplicates.append((str(copy.path), song_id, copy.file_hash, now, copy.size, copy.mtime_ns))
    db.replace_duplicates(duplicates, commit=False)


def sync_library(
    folder: Path,
    db: MusicLibraryDB,
    *,
    verify: bool = False,
    confirm_removals: bool = False,
) -> SyncReport:
    """Reconcile one folder atomically. I/O errors cancel sync, not library entries."""
    start = perf_counter()
    root = folder.expanduser().resolve(strict=True)
    report = SyncReport()
    with db.transaction():
        identity = _identity(root)
        by_path, by_hash = db.get_sync_index()
        cache = db.get_duplicate_cache() | by_path
        trusted = _check_root(db, root, identity, cache, confirm_removals)
        paths = find_music_files(root)
        report.total_files_on_disk = len(paths)
        groups = _inventory(paths, cache, verify or not trusted)
        now = utc_now()
        tracks = _plan(db, groups, by_path, by_hash, now, report)
        removed = _removals(by_path, paths, tracks, report, confirm_removals)
        if removed:
            # A rename into an already visited directory could look like a deletion.
            if find_music_files(root) != paths:
                raise SyncError("Library contents changed during scan. Retry sync.")
            removed_ids = set(removed)
            for path in report.failed_paths:
                old = cache.get(str(path))
                if old is not None and by_hash[old["file_hash"]]["id"] in removed_ids:
                    raise SyncError(f"A possible last copy is unreadable. Check and retry: {path}")
        # Recheck cached files, duplicates and failed parses too, not only new songs.
        for files in groups.values():
            for file in files:
                file.check_stable()
        _apply(db, tracks, removed, now, report)
        if _identity(root) != identity:
            raise SyncError("Library changed during sync. Check the drive and retry.")
        db.remember_root(root, *identity)
    report.elapsed_seconds = perf_counter() - start
    return report
