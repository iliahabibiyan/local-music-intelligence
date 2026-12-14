"""LocalMusicAI CLI. Only sync (or the IDE shortcut) touches the music folder."""

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from database import MusicLibraryDB
from models import HISTORY_LIMIT, DeletedSong, Song, SyncReport
from sync import SyncError, sync_library

DEFAULT_DB_PATH = Path("music_library.db")
# Optional first-run shortcut for IDE users. Once synced, the DB remembers the folder.
DEFAULT_MUSIC_FOLDER: Path | None = None


def format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "--:--"
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins:02d}m {secs:02d}s"
    return f"{mins:02d}:{secs:02d}"


def local_time(iso: str | None) -> str:
    if not iso:
        return "unknown"
    return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def print_sync_report(report: SyncReport) -> None:
    print("\n=== Sync Report ===")
    print(f"Files scanned on disk : {report.total_files_on_disk}")
    print(f"Added                 : {report.added}")
    print(f"Updated               : {report.updated}")
    print(f"Moved / Renamed       : {report.moved}")
    print(f"Unchanged             : {report.unchanged}")
    print(f"Removed from library  : {report.removed}")
    print(f"Duplicates skipped    : {len(report.duplicates)}")
    print(f"Failed / unreadable   : {report.failed}")
    print(f"Elapsed time          : {report.elapsed_seconds:.3f}s")
    for path in report.failed_paths:
        print(f"  - Unreadable: {path}")
    for dup in report.duplicates:
        print(f"  - DUP : {dup.duplicate_path}\n    ORIG: {dup.original_path}")


def print_stats(stats: dict) -> None:
    print("\n=== Library Stats (from SQLite) ===")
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


def describe(song: Song | DeletedSong) -> str:
    return (
        f"{song.artist or 'Unknown Artist'} - {song.title} "
        f"({song.album or 'Unknown Album'} | {song.year or '----'} | "
        f"{song.genre or 'Unknown Genre'} | {song.format.upper()} | "
        f"{format_duration(song.duration)})"
    )


def print_songs(songs: list[Song]) -> None:
    print(f"Found {len(songs)} song(s):")
    for song in songs:
        print(f"  [#{song.id}] {describe(song)}")


def print_recent(songs: list[Song] | list[DeletedSong], heading: str) -> None:
    print(f"=== {heading} ({len(songs)}) ===")
    if not songs:
        print("No entries recorded yet.")
    for index, song in enumerate(songs, 1):
        print(f"{index:3}. {describe(song)}")
        if isinstance(song, DeletedSong):
            print(f"     Detected missing: {local_time(song.deleted_at)}")
            print(f"     Previous path: {song.path}")
        else:
            print(f"     Added: {local_time(song.added_at)}")
            print(f"     Path: {song.path}")


def recent_limit(text: str) -> int:
    value = int(text)
    if not 1 <= value <= HISTORY_LIMIT:
        raise argparse.ArgumentTypeError(f"limit must be between 1 and {HISTORY_LIMIT}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LocalMusicAI — Metadata Library & History")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="Path to SQLite database file")
    commands = parser.add_subparsers(dest="command")
    sync = commands.add_parser("sync", help="Synchronize the local music folder")
    sync.add_argument("--folder", type=Path, help="Library folder (remembered after first successful sync)")
    sync.add_argument("--verify", action="store_true", help="Recompute hashes even if size and mtime match")
    sync.add_argument("--confirm-removals", action="store_true", help="Approve a verified directory replacement or mass removal")
    commands.add_parser("stats", help="Show library statistics from SQLite")
    commands.add_parser("duplicates", help="List detected exact copies from SQLite")
    for name, description in (
        ("last-added", "Newest songs still in the library"),
        ("last-deleted", "Metadata of songs detected missing during sync"),
    ):
        recent = commands.add_parser(name, help=description)
        recent.add_argument("--limit", type=recent_limit, default=HISTORY_LIMIT, help=f"Show 1–{HISTORY_LIMIT} entries")

    search = commands.add_parser("search", help="Query SQLite without a disk scan")
    search.add_argument("--query", "-q", help="Search title, artist or album")
    search.add_argument("--artist")
    search.add_argument("--album")
    search.add_argument("--genre")
    search.add_argument("--year-from", type=int)
    search.add_argument("--year-to", type=int)
    search.add_argument("--format", dest="audio_format")
    search.add_argument("--limit", type=int, default=50)
    return parser


def run(args: argparse.Namespace, db: MusicLibraryDB) -> None:
    if args.command in (None, "sync"):
        saved = db.get_root()
        folder = getattr(args, "folder", None) or (Path(saved["path"]) if saved else DEFAULT_MUSIC_FOLDER)
        if folder is None:
            raise SyncError('First sync: python main.py sync --folder "PATH_TO_MUSIC"')
        report = sync_library(
            folder, db,
            verify=getattr(args, "verify", False),
            confirm_removals=getattr(args, "confirm_removals", False),
        )
        print_sync_report(report)
        if args.command is None:
            print_stats(db.get_library_stats())
    elif args.command == "stats":
        print_stats(db.get_library_stats())
    elif args.command == "last-added":
        print_recent(db.get_last_added(args.limit), "Last Added")
    elif args.command == "last-deleted":
        print_recent(db.get_last_deleted(args.limit), "Last Deleted")
    elif args.command == "duplicates":
        duplicates = db.get_duplicates()
        print(f"Recorded duplicates: {len(duplicates)}")
        for d in duplicates:
            print(f"  - DUP : {d['duplicate_path']}")
            print(f"    ORIG: [#{d['original_song_id']}] {d['original_path']}")
    elif args.command == "search":
        print_songs(db.search_songs(
            query=args.query, artist=args.artist, album=args.album, genre=args.genre,
            year_from=args.year_from, year_to=args.year_to,
            audio_format=args.audio_format, limit=args.limit,
        ))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        with MusicLibraryDB(args.db) as db:
            run(args, db)
    except (SyncError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
