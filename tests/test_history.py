import os
from dataclasses import asdict
from datetime import datetime, timedelta

import pytest

from database import MusicLibraryDB
from scanner import normalize_genre, normalize_text
from sync import SyncError, sync_library


def test_empty_library(root, db):
    assert sync_library(root, db).total_files_on_disk == 0
    assert db.get_last_added() == db.get_last_deleted() == []
    assert db.get_library_stats()["total_songs"] == 0


def test_metadata_snapshot_survives_reopen_without_audio(root, db, track):
    path = track("موسیقی/باران.WAV", title="  شب   بارانی  ")
    data = path.read_bytes()
    assert sync_library(root, db).added == 1
    assert path.read_bytes() == data
    song, = db.get_last_added()
    assert song.title == "شب بارانی"
    assert song.artist == "خواننده من"
    assert (song.year, song.album, song.genre, song.duration) == (2022, "Album", "Rock", 1)
    assert song.format == "wav"
    assert datetime.fromisoformat(song.added_at).utcoffset() == timedelta(0)
    path.unlink()
    assert sync_library(root, db).removed == 1
    assert sync_library(root, db).removed == 0
    assert not path.exists()
    with MusicLibraryDB(db.db_path) as reopened:
        assert reopened.get_last_added() == []
        event, = reopened.get_last_deleted()
        assert event.song_id == song.id
        assert datetime.fromisoformat(event.deleted_at).utcoffset() == timedelta(0)
        metadata = asdict(event)
        del metadata["song_id"], metadata["deleted_at"]
        assert metadata == {
            k: v for k, v in asdict(song).items()
            if k not in {"id", "file_hash", "scan_time", "mtime_ns"}
        }
        row = reopened.conn.execute("SELECT * FROM deleted_songs").fetchone()
        assert not any(isinstance(value, bytes) for value in row)
    assert not any(p.is_file() for p in root.rglob("*"))


def test_returning_song_is_new_but_does_not_erase_history(root, db, track):
    path = track()
    sync_library(root, db)
    path.unlink()
    sync_library(root, db)
    first, = db.get_last_deleted()
    track()
    assert sync_library(root, db).added == 1
    second, = db.get_last_added()
    assert first.song_id != second.id
    assert db.get_last_deleted() == [first]
    path.unlink()
    sync_library(root, db)
    assert [e.song_id for e in db.get_last_deleted()] == [second.id, first.song_id]


def test_last_added_uses_import_not_modified_time(root, db, track, monkeypatch):
    times = iter(f"2024-01-0{i}T00:00:00.000000+00:00" for i in range(1, 4))
    monkeypatch.setattr("sync.utc_now", lambda: next(times))
    first = track("first.wav")
    sync_library(root, db)
    old = db.get_last_added()[0]
    later = track("second.wav", 2)
    os.utime(later, (1_000_000_000, 1_000_000_000))
    sync_library(root, db)
    track(first.name, title="Edited")
    assert sync_library(root, db).updated == 1
    newest, edited = db.get_last_added()
    assert newest.path == later
    assert (edited.id, edited.added_at) == (old.id, old.added_at)
    assert edited.title == "Edited" and edited.scan_time != edited.added_at
    assert db.get_last_deleted() == []


def test_both_caps_are_100_and_mass_deletion_is_atomic(root, db, track):
    for i in range(105):
        track(f"{i}.wav", i)
    assert sync_library(root, db).added == 105
    songs = sorted(db.get_all_songs(), key=lambda song: song.id, reverse=True)
    assert len(songs) == 105
    assert db.get_last_added() == songs[:100]
    assert db.get_last_added(4) == songs[:4]
    for song in songs:
        song.path.unlink()
    with pytest.raises(SyncError, match="confirm-removals"):
        sync_library(root, db)
    assert db.get_library_stats()["total_songs"] == 105
    assert db.get_last_deleted() == []
    assert sync_library(root, db, confirm_removals=True).removed == 105
    events = db.get_last_deleted()
    assert [e.song_id for e in events] == [s.id for s in songs[:100]]
    extra = track("later.wav", 150)
    sync_library(root, db)
    extra.unlink()
    sync_library(root, db)
    assert db.get_last_deleted(1)[0].path == extra
    assert db.get_last_deleted()[1:] == events[:-1]
    assert db.conn.execute("SELECT COUNT(*) FROM deleted_songs").fetchone()[0] == 100


@pytest.mark.parametrize("bad_limit", [0, -1, 101, 1.5, True])
def test_limits_rejected_by_database(db, bad_limit):
    for history in (db.get_last_added, db.get_last_deleted):
        with pytest.raises(ValueError, match="limit"):
            history(bad_limit)


def test_text_and_genre_normalization():
    assert normalize_text("  Cafe\u0301  \t z  ") == "Café z"
    assert normalize_text(" \t ") is None
    assert normalize_genre(" (17) Rock  ") == "Rock"
    assert normalize_genre("(17)") is None
