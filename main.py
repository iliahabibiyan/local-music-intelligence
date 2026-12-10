import argparse
from datetime import datetime, timezone
from pathlib import Path
import time

from database import MusicLibraryDB
from models import DuplicateRecord, Song, SyncReport
from scanner import compute_file_hash, find_music_files, read_metadata

# --- Default Configuration ---
DEFAULT_MUSIC_FOLDER = Path(r"D:\aut\project roadmap\songs")
DEFAULT_DB_PATH = Path("music_library.db")


def sync_library(folder: Path, db: MusicLibraryDB) -> SyncReport:
    """
    Synchronize local audio files with SQLite incrementally:
      1. Skip unchanged files in O(1) using (file_size, mtime_ns).
      2. Detect moved/renamed files via SHA-256 and preserve song.id.
      3. Detect exact binary duplicates without polluting the songs table.
      4. Update modified files in place.
      5. Prune records whose files were deleted from disk.
    """
    start_time = time.perf_counter()
    report = SyncReport()

    disk_files = find_music_files(folder)
    report.total_files_on_disk = len(disk_files)
    disk_path_set = {str(p) for p in disk_files}

    db_by_path, db_by_hash = db.get_sync_index()
    seen_song_ids: set[int] = set()
    duplicate_db_rows: list[tuple[str, int, str, str]] = []
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    with db.conn:
        for file_path in disk_files:
            path_str = str(file_path)
            try:
                stat = file_path.stat()
                file_size = stat.st_size
                mtime_ns = stat.st_mtime_ns
            except OSError:
                report.failed += 1
                continue

            # Case 1: Path exists in DB -> check fast stat fingerprint first
            if path_str in db_by_path:
                existing = db_by_path[path_str]
                if (
                    existing["file_size"] == file_size
                    and existing["mtime_ns"] == mtime_ns
                ):
                    seen_song_ids.add(existing["id"])
                    report.unchanged += 1
                    continue

                # Case 2: Existing path was modified (tags edited or file replaced)
                try:
                    new_hash = compute_file_hash(file_path)
                except OSError:
                    report.failed += 1
                    continue

                song = read_metadata(file_path, new_hash, file_size, mtime_ns)
                if song is None:
                    report.failed += 1
                    continue

                # Handle rare case where file was overwritten with an existing song's bytes
                if new_hash in db_by_hash and db_by_hash[new_hash]["id"] != existing["id"]:
                    other = db_by_hash[new_hash]
                    if other["path"] in disk_path_set:
                        db_by_path.pop(path_str, None)
                        db_by_hash.pop(existing["file_hash"], None)
                        db.delete_song(existing["id"], commit=False)
                        report.removed += 1
                        report.duplicates.append(
                            DuplicateRecord(
                                duplicate_path=file_path,
                                original_path=Path(other["path"]),
                                file_hash=new_hash,
                            )
                        )
                        duplicate_db_rows.append(
                            (path_str, other["id"], new_hash, now_iso)
                        )
                        continue
                    else:
                        # The other record's path is gone -> drop stale record before updating
                        db_by_path.pop(other["path"], None)
                        db_by_hash.pop(other["file_hash"], None)
                        db.delete_song(other["id"], commit=False)
                        report.removed += 1

                old_hash = existing["file_hash"]
                db.update_song(existing["id"], song, commit=False)
                if old_hash != new_hash:
                    db_by_hash.pop(old_hash, None)
                    existing["file_hash"] = new_hash
                    db_by_hash[new_hash] = existing
                existing["file_size"] = file_size
                existing["mtime_ns"] = mtime_ns
                seen_song_ids.add(existing["id"])
                report.updated += 1
                continue

            # Case 3: New path on disk -> hash to distinguish New vs Moved vs Duplicate
            try:
                file_hash = compute_file_hash(file_path)
            except OSError:
                report.failed += 1
                continue

            if file_hash in db_by_hash:
                existing = db_by_hash[file_hash]
                # Subcase 3a: Moved or renamed (old path disappeared, ID preserved)
                if (
                    existing["path"] not in disk_path_set
                    and existing["id"] not in seen_song_ids
                ):
                    old_path = existing["path"]
                    db.update_song_path(
                        song_id=existing["id"],
                        new_path=file_path,
                        file_size=file_size,
                        mtime_ns=mtime_ns,
                        scan_time=now_iso,
                        commit=False,
                    )
                    db_by_path.pop(old_path, None)
                    existing["path"] = path_str
                    existing["file_size"] = file_size
                    existing["mtime_ns"] = mtime_ns
                    db_by_path[path_str] = existing
                    seen_song_ids.add(existing["id"])
                    report.moved += 1
                else:
                    # Subcase 3b: Exact binary duplicate
                    report.duplicates.append(
                        DuplicateRecord(
                            duplicate_path=file_path,
                            original_path=Path(existing["path"]),
                            file_hash=file_hash,
                        )
                    )
                    duplicate_db_rows.append(
                        (path_str, existing["id"], file_hash, now_iso)
                    )
                continue

            # Subcase 3c: Brand-new song
            song = read_metadata(file_path, file_hash, file_size, mtime_ns)
            if song is None:
                report.failed += 1
                continue

            new_id = db.insert_song(song, commit=False)
            new_entry = {
                "id": new_id,
                "path": path_str,
                "file_hash": file_hash,
                "file_size": file_size,
                "mtime_ns": mtime_ns,
            }
            db_by_path[path_str] = new_entry
            db_by_hash[file_hash] = new_entry
            seen_song_ids.add(new_id)
            report.added += 1

        # Case 4: Prune songs whose files were deleted from disk
        for entry in list(db_by_hash.values()):
            if entry["id"] not in seen_song_ids and entry["path"] not in disk_path_set:
                db.delete_song(entry["id"], commit=False)
                report.removed += 1

        # Persist current duplicate snapshot for offline queries
        db.replace_duplicates(duplicate_db_rows, commit=False)

    report.elapsed_seconds = time.perf_counter() - start_time
    return report


# --- Display Helpers ---

def format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "--:--"
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins:02d}m {secs:02d}s"
    return f"{mins:02d}:{secs:02d}"


def print_sync_report(report: SyncReport) -> None:
    print("\n=== Sync Report ===")
    print(f"Files scanned on disk : {report.total_files_on_disk}")
    print(f"Added                 : {report.added}")
    print(f"Updated               : {report.updated}")
    print(f"Moved / Renamed       : {report.moved}")
    print(f"Unchanged (cached)    : {report.unchanged}")
    print(f"Removed (deleted)     : {report.removed}")
    print(f"Duplicates skipped    : {len(report.duplicates)}")
    print(f"Failed / unreadable   : {report.failed}")
    print(f"Elapsed time          : {report.elapsed_seconds:.3f}s")

    if report.duplicates:
        print("\nDetected duplicates:")
        for dup in report.duplicates:
            print(f"  - DUP : {dup.duplicate_path}")
            print(f"    ORIG: {dup.original_path} (hash: {dup.file_hash[:12]}...)")


def print_stats(stats: dict) -> None:
    print("\n=== Library Stats (from SQLite — No Rescan) ===")
    print(f"Total canonical songs : {stats['total_songs']}")
    print(f"Total duration        : {format_duration(stats['total_duration_sec'])}")
    print(f"Total size            : {stats['total_size_mb']} MB")
    print(f"Formats               : {stats['formats']}")
    print(f"Detected duplicates   : {stats['duplicate_count']}")
    print(
        f"Missing tags          : artist={stats['missing_artist']}, "
        f"genre={stats['missing_genre']}, year={stats['missing_year']}"
    )
    if stats["top_artists"]:
        print("Top artists:")
        for artist, count in stats["top_artists"]:
            print(f"  - {artist}: {count}")


def print_songs(songs: list[Song]) -> None:
    if not songs:
        print("No matching songs found.")
        return
    print(f"\nFound {len(songs)} song(s):")
    for s in songs:
        artist = s.artist or "Unknown Artist"
        year = s.year or "----"
        genre = s.genre or "Unknown Genre"
        print(
            f"  [#{s.id}] {artist} - {s.title} "
            f"({year} | {genre} | {s.format.upper()} | {format_duration(s.duration)})"
        )


# --- CLI Entrypoint ---

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="LocalMusicAI — Phase 2 Metadata Library CLI"
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Path to SQLite database file",
    )

    subparsers = parser.add_subparsers(dest="command")

    sync_cmd = subparsers.add_parser("sync", help="Scan folder and sync SQLite incrementally")
    sync_cmd.add_argument(
        "--folder",
        type=Path,
        default=DEFAULT_MUSIC_FOLDER,
        help="Root music folder to scan",
    )

    subparsers.add_parser("stats", help="Show library statistics without rescanning")
    subparsers.add_parser("duplicates", help="List detected duplicate files from DB")

    search_cmd = subparsers.add_parser(
        "search", help="Query the SQLite library without rescanning disk"
    )
    search_cmd.add_argument("--query", "-q", type=str, help="Search title/artist/album")
    search_cmd.add_argument("--artist", type=str, help="Filter by artist")
    search_cmd.add_argument("--album", type=str, help="Filter by album")
    search_cmd.add_argument("--genre", type=str, help="Filter by genre")
    search_cmd.add_argument("--year-from", type=int, help="Minimum release year")
    search_cmd.add_argument("--year-to", type=int, help="Maximum release year")
    search_cmd.add_argument("--format", dest="audio_format", type=str, help="Audio format (mp3, flac, ...)")
    search_cmd.add_argument("--limit", type=int, default=50, help="Max rows to display")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    with MusicLibraryDB(args.db) as db:
        # Default behavior when running `python main.py` directly from IDE
        if args.command is None:
            report = sync_library(DEFAULT_MUSIC_FOLDER, db)
            print_sync_report(report)
            print_stats(db.get_library_stats())
            return

        if args.command == "sync":
            report = sync_library(args.folder, db)
            print_sync_report(report)
            return

        if args.command == "stats":
            print_stats(db.get_library_stats())
            return

        if args.command == "duplicates":
            dups = db.get_duplicates()
            if not dups:
                print("No duplicates recorded in database.")
                return
            print(f"\nRecorded duplicates ({len(dups)}):")
            for d in dups:
                print(f"  - DUP : {d['duplicate_path']}")
                print(
                    f"    ORIG: [#{d['original_song_id']}] {d['original_path']} "
                    f"(hash: {d['file_hash'][:12]}...)"
                )
            return

        if args.command == "search":
            results = db.search_songs(
                query=args.query,
                artist=args.artist,
                album=args.album,
                genre=args.genre,
                year_from=args.year_from,
                year_to=args.year_to,
                audio_format=args.audio_format,
                limit=args.limit,
            )
            print_songs(results)


if __name__ == "__main__":
    main()
