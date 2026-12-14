import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TypeVar

from models import HISTORY_LIMIT, DeletedSong, Song, utc_now

SCHEMA_VERSION = 3
_DB = TypeVar("_DB", bound="MusicLibraryDB")


def _history_limit(limit: int) -> int:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= HISTORY_LIMIT:
        raise ValueError(f"limit must be between 1 and {HISTORY_LIMIT}")
    return limit


class MusicLibraryDB:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA foreign_keys = ON")
            self._init_schema()
            self.conn.execute("PRAGMA journal_mode = WAL")
        except Exception:
            self.conn.close()
            raise

    def __enter__(self: _DB) -> _DB:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        # Begin *before* reading the index, so two syncs cannot race each other.
        # The SQLite context manager rolls back both DDL and data on failure.
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            yield

    def _init_schema(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError(f"Database version {version} is newer than this app.")
        if version == SCHEMA_VERSION:
            return

        with self.transaction():
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(songs)")}
            required = {
                "id", "path", "file_hash", "title", "artist", "album", "genre",
                "year", "duration", "format", "file_size", "mtime_ns", "scan_time",
            }
            if not cols and self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone():
                raise ValueError("Unsupported database: no songs table. Use another --db.")
            if cols and not required.issubset(cols):
                raise ValueError(
                    "Unsupported pre-Phase-2 schema. Data preserved; use --db with a new file."
                )
            if cols and "added_at" not in cols:
                # v2 never recorded the first import. Preserve its best available estimate.
                self.conn.execute("ALTER TABLE songs ADD COLUMN added_at TEXT NOT NULL DEFAULT ''")
                self.conn.execute("UPDATE songs SET added_at = scan_time")

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS songs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    file_hash TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    artist TEXT,
                    album TEXT,
                    genre TEXT,
                    year INTEGER,
                    duration INTEGER,
                    format TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    scan_time TEXT NOT NULL,
                    added_at TEXT NOT NULL
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS duplicate_files (
                    duplicate_path TEXT PRIMARY KEY,
                    original_song_id INTEGER NOT NULL,
                    file_hash TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    file_size INTEGER,
                    mtime_ns INTEGER,
                    FOREIGN KEY (original_song_id) REFERENCES songs(id) ON DELETE CASCADE
                )
            """)
            dup_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(duplicate_files)")}
            if not {"duplicate_path", "original_song_id", "file_hash", "detected_at"} <= dup_cols:
                raise ValueError("Unsupported duplicate_files schema. Migration cancelled.")
            for column in ("file_size", "mtime_ns"):
                if column not in dup_cols:
                    self.conn.execute(f"ALTER TABLE duplicate_files ADD COLUMN {column} INTEGER")

            # No FK to songs: snapshots must survive deletion of the original row.
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS deleted_songs (
                    event_id INTEGER PRIMARY KEY,
                    song_id INTEGER NOT NULL,
                    path TEXT NOT NULL,
                    title TEXT NOT NULL,
                    artist TEXT,
                    album TEXT,
                    genre TEXT,
                    year INTEGER,
                    duration INTEGER,
                    format TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    added_at TEXT NOT NULL,
                    deleted_at TEXT NOT NULL
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS library_root (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    path TEXT NOT NULL,
                    device TEXT NOT NULL,
                    inode TEXT NOT NULL
                )
            """)
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_added ON songs(added_at DESC, id DESC)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_songs_title ON songs(title)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_songs_artist ON songs(artist)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_songs_genre ON songs(genre)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_songs_year ON songs(year)"
            )
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _row_to_song(row: sqlite3.Row) -> Song:
        return Song(
            id=row["id"],
            path=Path(row["path"]),
            file_hash=row["file_hash"],
            title=row["title"],
            artist=row["artist"],
            album=row["album"],
            genre=row["genre"],
            year=row["year"],
            duration=row["duration"],
            format=row["format"],
            file_size=row["file_size"],
            mtime_ns=row["mtime_ns"],
            scan_time=row["scan_time"],
            added_at=row["added_at"],
        )

    # --- Sync Operations ---

    def get_root(self) -> sqlite3.Row | None:
        return self.conn.execute("SELECT path, device, inode FROM library_root").fetchone()

    def remember_root(self, folder: Path, device: str, inode: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO library_root VALUES (1, ?, ?, ?)",
            (str(folder), device, inode),
        )

    def get_duplicate_cache(self) -> dict[str, sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT duplicate_path, file_hash, file_size, mtime_ns FROM duplicate_files"
        )
        return {row["duplicate_path"]: row for row in rows}

    def get_sync_index(self) -> tuple[dict[str, dict], dict[str, dict]]:
        """Load lightweight index (by path and by hash) for fast incremental sync."""
        cursor = self.conn.execute(
            "SELECT id, path, file_hash, file_size, mtime_ns FROM songs"
        )
        by_path: dict[str, dict] = {}
        by_hash: dict[str, dict] = {}
        for row in cursor.fetchall():
            entry = {
                "id": row["id"],
                "path": row["path"],
                "file_hash": row["file_hash"],
                "file_size": row["file_size"],
                "mtime_ns": row["mtime_ns"],
            }
            by_path[entry["path"]] = entry
            by_hash[entry["file_hash"]] = entry
        return by_path, by_hash

    def insert_song(self, song: Song, commit: bool = True) -> int:
        sql = """
            INSERT INTO songs (
                path, file_hash, title, artist, album, genre,
                year, duration, format, file_size, mtime_ns, scan_time, added_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        cursor = self.conn.execute(
            sql,
            (
                str(song.path),
                song.file_hash,
                song.title,
                song.artist,
                song.album,
                song.genre,
                song.year,
                song.duration,
                song.format,
                song.file_size,
                song.mtime_ns,
                song.scan_time,
                song.added_at or utc_now(),
            ),
        )
        if commit:
            self.conn.commit()
        row_id = cursor.lastrowid
        return int(row_id) if row_id is not None else 0

    def update_song(self, song_id: int, song: Song, commit: bool = True) -> None:
        sql = """
            UPDATE songs
            SET path = ?, file_hash = ?, title = ?, artist = ?, album = ?,
                genre = ?, year = ?, duration = ?, format = ?,
                file_size = ?, mtime_ns = ?, scan_time = ?
            WHERE id = ?
        """
        self.conn.execute(
            sql,
            (
                str(song.path),
                song.file_hash,
                song.title,
                song.artist,
                song.album,
                song.genre,
                song.year,
                song.duration,
                song.format,
                song.file_size,
                song.mtime_ns,
                song.scan_time,
                song_id,
            ),
        )
        if commit:
            self.conn.commit()

    def stage_moves(self, ids: list[int]) -> None:
        """Temporarily free paths for cycles like A → B → A inside the transaction."""
        self.conn.executemany(
            "UPDATE songs SET path = 'moving:' || id WHERE id = ?",
            [(song_id,) for song_id in ids],
        )

    def archive_removed(self, ids: list[int], deleted_at: str) -> None:
        """Copy metadata only, prune old events and remove songs atomically."""
        if not ids:
            return
        if not self.conn.in_transaction:
            raise RuntimeError("archive_removed needs a transaction")
        self.conn.executemany("""
            INSERT INTO deleted_songs (
                song_id, path, title, artist, album, genre, year,
                duration, format, file_size, added_at, deleted_at
            )
            SELECT id, path, title, artist, album, genre, year,
                   duration, format, file_size, added_at, ?
            FROM songs WHERE id = ?
        """, [(deleted_at, song_id) for song_id in ids])
        self.conn.executemany("DELETE FROM songs WHERE id = ?", [(i,) for i in ids])
        self.conn.execute("""
            DELETE FROM deleted_songs WHERE event_id NOT IN (
                SELECT event_id FROM deleted_songs ORDER BY event_id DESC LIMIT ?
            )
        """, (HISTORY_LIMIT,))

    def replace_duplicates(
        self,
        records: list[tuple[str, int, str, str, int, int]],
        commit: bool = True,
    ) -> None:
        self.conn.execute("DELETE FROM duplicate_files")
        if records:
            self.conn.executemany(
                """
                INSERT INTO duplicate_files (
                    duplicate_path, original_song_id, file_hash, detected_at, file_size, mtime_ns
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                records,
            )
        if commit:
            self.conn.commit()

    # --- Query Operations (No Disk Rescan Needed) ---

    def get_last_added(self, limit: int = HISTORY_LIMIT) -> list[Song]:
        rows = self.conn.execute(
            "SELECT * FROM songs ORDER BY added_at DESC, id DESC LIMIT ?",
            (_history_limit(limit),),
        )
        return [self._row_to_song(row) for row in rows]

    def get_last_deleted(self, limit: int = HISTORY_LIMIT) -> list[DeletedSong]:
        rows = self.conn.execute("""
            SELECT song_id, path, title, artist, album, genre, year, duration,
                   format, file_size, added_at, deleted_at
            FROM deleted_songs ORDER BY event_id DESC LIMIT ?
        """, (_history_limit(limit),))
        results = []
        for row in rows:
            snapshot = dict(row)
            snapshot["path"] = Path(row["path"])
            results.append(DeletedSong(**snapshot))
        return results

    def get_all_songs(self) -> Iterator[Song]:
        cursor = self.conn.execute("SELECT * FROM songs ORDER BY artist, album, title")
        for row in cursor:
            yield self._row_to_song(row)

    def get_song_by_id(self, song_id: int) -> Song | None:
        row = self.conn.execute(
            "SELECT * FROM songs WHERE id = ?", (song_id,)
        ).fetchone()
        return self._row_to_song(row) if row else None

    def search_songs(
        self,
        query: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        genre: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        audio_format: str | None = None,
        limit: int = 50,
    ) -> list[Song]:
        conditions: list[str] = []
        params: list[object] = []

        if query:
            like = f"%{query}%"
            conditions.append("(title LIKE ? OR artist LIKE ? OR album LIKE ?)")
            params.extend([like, like, like])
        if artist:
            conditions.append("artist LIKE ?")
            params.append(f"%{artist}%")
        if album:
            conditions.append("album LIKE ?")
            params.append(f"%{album}%")
        if genre:
            conditions.append("genre LIKE ?")
            params.append(f"%{genre}%")
        if year_from is not None:
            conditions.append("year >= ?")
            params.append(year_from)
        if year_to is not None:
            conditions.append("year <= ?")
            params.append(year_to)
        if audio_format:
            conditions.append("format = ?")
            params.append(audio_format.lower().lstrip("."))

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"""
            SELECT * FROM songs
            {where_clause}
            ORDER BY artist IS NULL, artist, year, title
            LIMIT ?
        """
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_song(row) for row in rows]

    def get_duplicates(self) -> list[dict]:
        sql = """
            SELECT
                d.duplicate_path,
                s.path AS original_path,
                s.id AS original_song_id,
                s.title,
                s.artist,
                d.file_hash,
                d.detected_at
            FROM duplicate_files d
            JOIN songs s ON s.id = d.original_song_id
            ORDER BY s.title, d.duplicate_path
        """
        return [dict(row) for row in self.conn.execute(sql).fetchall()]

    def get_library_stats(self) -> dict:
        summary = self.conn.execute("""
            SELECT
                COUNT(*) AS total_songs,
                COALESCE(SUM(duration), 0) AS total_duration_sec,
                COALESCE(SUM(file_size), 0) AS total_size_bytes,
                SUM(CASE WHEN artist IS NULL THEN 1 ELSE 0 END) AS missing_artist,
                SUM(CASE WHEN genre IS NULL THEN 1 ELSE 0 END) AS missing_genre,
                SUM(CASE WHEN year IS NULL THEN 1 ELSE 0 END) AS missing_year
            FROM songs
        """).fetchone()

        formats = {
            row["format"]: row["cnt"]
            for row in self.conn.execute(
                "SELECT format, COUNT(*) AS cnt FROM songs GROUP BY format ORDER BY cnt DESC"
            ).fetchall()
        }

        top_artists = [
            (row["artist"], row["cnt"])
            for row in self.conn.execute("""
                SELECT artist, COUNT(*) AS cnt
                FROM songs
                WHERE artist IS NOT NULL
                GROUP BY artist
                ORDER BY cnt DESC
                LIMIT 5
            """).fetchall()
        ]

        duplicate_count = self.conn.execute(
            "SELECT COUNT(*) FROM duplicate_files"
        ).fetchone()[0]

        return {
            "total_songs": summary["total_songs"],
            "total_duration_sec": summary["total_duration_sec"],
            "total_size_mb": round(summary["total_size_bytes"] / (1024 * 1024), 2),
            "missing_artist": summary["missing_artist"] or 0,
            "missing_genre": summary["missing_genre"] or 0,
            "missing_year": summary["missing_year"] or 0,
            "formats": formats,
            "top_artists": top_artists,
            "duplicate_count": duplicate_count,
        }

    def close(self) -> None:
        self.conn.close()
