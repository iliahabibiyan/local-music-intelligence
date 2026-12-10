from collections.abc import Iterator
from pathlib import Path
import sqlite3

from models import Song

SCHEMA_VERSION = 2


class MusicLibraryDB:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self._init_schema()

    def __enter__(self) -> "MusicLibraryDB":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _init_schema(self) -> None:
        current_version = self.conn.execute("PRAGMA user_version").fetchone()[0]

        # Auto-migrate legacy draft schema (missing file_hash/format/scan_time)
        existing_tables = {
            row["name"]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "songs" in existing_tables and current_version < SCHEMA_VERSION:
            cols = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(songs)").fetchall()
            }
            if "file_hash" not in cols or "mtime_ns" not in cols:
                print(
                    "[DB] Legacy schema detected. Rebuilding songs table for Phase 2..."
                )
                with self.conn:
                    self.conn.execute("DROP TABLE IF EXISTS duplicate_files")
                    self.conn.execute("DROP TABLE IF EXISTS songs")

        with self.conn:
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
                    scan_time TEXT NOT NULL
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS duplicate_files (
                    duplicate_path TEXT PRIMARY KEY,
                    original_song_id INTEGER NOT NULL,
                    file_hash TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    FOREIGN KEY (original_song_id) REFERENCES songs(id) ON DELETE CASCADE
                )
            """)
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
        )

    # --- Sync Operations ---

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
                year, duration, format, file_size, mtime_ns, scan_time
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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

    def update_song_path(
        self,
        song_id: int,
        new_path: Path,
        file_size: int,
        mtime_ns: int,
        scan_time: str,
        commit: bool = True,
    ) -> None:
        sql = """
            UPDATE songs
            SET path = ?, file_size = ?, mtime_ns = ?, scan_time = ?
            WHERE id = ?
        """
        self.conn.execute(
            sql,
            (str(new_path), file_size, mtime_ns, scan_time, song_id),
        )
        if commit:
            self.conn.commit()

    def delete_song(self, song_id: int, commit: bool = True) -> None:
        self.conn.execute("DELETE FROM songs WHERE id = ?", (song_id,))
        if commit:
            self.conn.commit()

    def replace_duplicates(
        self,
        records: list[tuple[str, int, str, str]],
        commit: bool = True,
    ) -> None:
        self.conn.execute("DELETE FROM duplicate_files")
        if records:
            self.conn.executemany(
                """
                INSERT INTO duplicate_files (
                    duplicate_path, original_song_id, file_hash, detected_at
                )
                VALUES (?, ?, ?, ?)
                """,
                records,
            )
        if commit:
            self.conn.commit()

    # --- Query Operations (No Disk Rescan Needed) ---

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
