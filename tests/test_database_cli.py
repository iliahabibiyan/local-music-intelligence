import sqlite3

import pytest

from database import SCHEMA_VERSION, MusicLibraryDB
from main import main
from scanner import compute_file_hash
from sync import SyncError, sync_library


def test_migrate_phase_2_with_duplicate_and_no_saved_root(tmp_path, track, root):
    target = tmp_path / "original.db"
    path = track("a.wav")
    duplicate = track("b.wav")
    digest = compute_file_hash(path)
    old_time = "2024-02-10T11:12:13+00:00"
    conn = sqlite3.connect(target)
    with conn:
        conn.executescript("""
            PRAGMA user_version = 2;
            CREATE TABLE songs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL UNIQUE,
                file_hash TEXT NOT NULL UNIQUE, title TEXT NOT NULL, artist TEXT,
                album TEXT, genre TEXT, year INTEGER, duration INTEGER,
                format TEXT NOT NULL, file_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL, scan_time TEXT NOT NULL
            );
            CREATE TABLE duplicate_files (
                duplicate_path TEXT PRIMARY KEY, original_song_id INTEGER NOT NULL,
                file_hash TEXT NOT NULL, detected_at TEXT NOT NULL,
                FOREIGN KEY (original_song_id) REFERENCES songs(id) ON DELETE CASCADE
            );
        """)
        conn.execute("""
            INSERT INTO songs VALUES (42, ?, ?, 'a', NULL, NULL, NULL, NULL, 1, 'wav', ?, ?, ?)
        """, (str(path), digest, path.stat().st_size, path.stat().st_mtime_ns, old_time))
        conn.execute("INSERT INTO duplicate_files VALUES (?, 42, ?, ?)",
                     (str(duplicate), digest, old_time))
    conn.close()
    with MusicLibraryDB(target) as db:
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.get_last_added()[0].added_at == old_time
        assert db.get_duplicates()[0]["original_song_id"] == 42
        other = tmp_path / "Other"
        other.mkdir()
        with pytest.raises(SyncError, match="outside"):
            sync_library(other, db)
        assert db.get_root() is None
        assert sync_library(root, db).unchanged == 1
        assert db.get_duplicate_cache()[str(duplicate)]["file_size"] == duplicate.stat().st_size
        path.unlink()
        assert sync_library(root, db).moved == 1
        assert db.get_song_by_id(42).added_at == old_time
    with MusicLibraryDB(target) as db:
        duplicate.unlink()
        assert sync_library(root, db).removed == 1
        event, = db.get_last_deleted()
        assert (event.song_id, event.added_at, event.path) == (42, old_time, duplicate)


@pytest.mark.parametrize("version", [1, SCHEMA_VERSION + 1])
def test_unsupported_db_keeps_its_data(tmp_path, version):
    target = tmp_path / "incompatible.db"
    conn = sqlite3.connect(target)
    with conn:
        conn.executescript(f"""
            PRAGMA user_version = {version};
            CREATE TABLE songs (title TEXT);
            INSERT INTO songs VALUES ('Keep me');
        """)
    conn.close()
    with pytest.raises(ValueError, match="Unsupported|newer"):
        MusicLibraryDB(target)
    conn = sqlite3.connect(target)
    assert conn.execute("SELECT * FROM songs").fetchone() == ("Keep me",)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == version
    conn.close()


def test_cli_queries_work_while_music_drive_is_offline(root, track, tmp_path, capsys):
    args = ["--db", str(tmp_path / "cli.db")]
    track("one.wav", title="آهنگ اول")
    track("copy.wav", title="آهنگ اول")
    removed = track("two.wav", 2, title="آهنگ دوم")
    assert main([*args, "sync", "--folder", str(root)]) == 0
    removed.unlink()
    assert main([*args, "sync"]) == 0
    assert main(args) == 0  # IDE shortcut
    capsys.readouterr()
    root.rename(tmp_path / "offline")
    for command, expected in (
        (["stats"], "Total canonical songs : 1"),
        (["duplicates"], "Recorded duplicates: 1"),
        (["last-added", "--limit", "1"], "آهنگ اول"),
        (["last-deleted"], "آهنگ دوم"),
        (["search", "-q", "آهنگ", "--artist", "من", "--album", "Album", "--genre", "Rock",
          "--format", ".WAV", "--year-from", "2022", "--year-to", "2022"], "آهنگ اول"),
    ):
        assert main([*args, *command]) == 0
        assert expected in capsys.readouterr().out
    assert main([*args, "sync"]) == 1
    assert "Error:" in capsys.readouterr().err


def test_cli_first_sync_requires_folder(tmp_path, capsys):
    args = ["--db", str(tmp_path / "fresh.db")]
    assert main([*args, "sync"]) == 1
    assert "--folder" in capsys.readouterr().err
    assert main([*args, "last-deleted"]) == 0
    assert "No entries" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["last-added", "last-deleted"])
@pytest.mark.parametrize("limit", ["0", "101", "nope"])
def test_bad_limits_are_cli_usage_errors(command, limit, tmp_path):
    with pytest.raises(SystemExit) as info:
        main(["--db", str(tmp_path / "unused.db"), command, "--limit", limit])
    assert info.value.code == 2
    assert not (tmp_path / "unused.db").exists()
