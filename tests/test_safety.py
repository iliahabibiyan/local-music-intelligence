import os
import sqlite3

import pytest
from mutagen import MutagenError

import scanner
import sync
from database import MusicLibraryDB
from sync import SyncError, sync_library


def test_missing_or_unrelated_root_never_prunes(root, db, track, tmp_path):
    track()
    sync_library(root, db)
    before = db.get_last_added()
    wrong = tmp_path / "Other"
    wrong.mkdir()
    with pytest.raises(SyncError, match="another --db"):
        sync_library(wrong, db, confirm_removals=True)
    root.rename(tmp_path / "disconnected")
    with pytest.raises(FileNotFoundError):
        sync_library(root, db, confirm_removals=True)
    assert db.get_last_added() == before
    assert db.get_last_deleted() == []


def test_confirmed_new_drive_does_not_reuse_old_hashes(root, db, track, tmp_path):
    track()
    sync_library(root, db)
    old, = db.get_last_added()
    root.rename(tmp_path / "previous")
    root.mkdir()
    new = track(sample=2)
    os.utime(new, ns=(old.mtime_ns, old.mtime_ns))
    with pytest.raises(SyncError, match="identity"):
        sync_library(root, db)
    assert db.get_last_added() == [old]
    sync_library(root, db, confirm_removals=True)
    assert db.get_last_added()[0].file_hash == scanner.compute_file_hash(new)


def test_partial_scan_cannot_remove_known_track(root, db, track, monkeypatch):
    track()
    sync_library(root, db)
    monkeypatch.setattr(sync, "find_music_files", lambda _: [])
    with pytest.raises(SyncError, match="unlisted"):
        sync_library(root, db, confirm_removals=True)
    assert len(db.get_last_added()) == 1 and not db.get_last_deleted()


def test_access_error_in_subdirectory_aborts_even_with_confirmation(root, db, track, monkeypatch):
    track("nested/one.wav")
    two = track("two.wav", 2)
    sync_library(root, db)
    two.unlink()
    real_scan = os.scandir

    def restricted(path):
        if path == root / "nested":
            raise PermissionError("Storage unavailable")
        return real_scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", restricted)
        with pytest.raises(PermissionError):
            sync_library(root, db, confirm_removals=True)
    assert len(db.get_last_added()) == 2 and not db.get_last_deleted()


def test_metadata_access_failure_is_not_a_bad_tag(root, db, track, monkeypatch):
    old = track()
    sync_library(root, db)
    old.unlink()
    track("different.wav", 2)

    def denied(*args, **kwargs):
        # Mutagen may wrap a filesystem error in its own exception.
        raise MutagenError(PermissionError("permission lost after hashing"))

    monkeypatch.setattr(scanner, "MutagenFile", denied)
    with pytest.raises(PermissionError):
        sync_library(root, db)
    assert db.get_last_added()[0].path == old and not db.get_last_deleted()


def test_changed_during_hash_is_not_committed(root, db, track, monkeypatch):
    track()

    def unstable(path):
        digest = scanner.compute_file_hash(path)
        path.write_bytes(b"not the hashed data")
        return digest

    monkeypatch.setattr(sync, "compute_file_hash", unstable)
    with pytest.raises(SyncError, match="changed"):
        sync_library(root, db)
    assert not db.get_last_added() and db.get_root() is None


def test_duplicate_disappears_during_metadata_read(root, db, track, monkeypatch):
    doomed = track("old.wav")
    sync_library(root, db)
    doomed.unlink()
    track("a.wav", 2)
    copy = track("b.wav", 2)

    def remove_copy(*args):
        copy.unlink()
        return scanner.read_metadata(*args)

    monkeypatch.setattr(sync, "read_metadata", remove_copy)
    with pytest.raises((FileNotFoundError, SyncError)):
        sync_library(root, db)
    assert not db.get_duplicates() and not db.get_last_deleted()
    assert db.get_last_added()[0].path == doomed


def test_rename_missed_by_first_walk_is_not_a_deletion(root, db, track, monkeypatch):
    song = track("z.wav")
    sync_library(root, db)
    moved = song.rename(root / "a.wav")
    # Simulate a file moving to a directory that the scanner has already visited.
    walks = iter([[], [moved]])
    monkeypatch.setattr(sync, "find_music_files", lambda _: next(walks))
    with pytest.raises(SyncError, match="changed"):
        sync_library(root, db)
    assert len(db.get_last_added()) == 1 and not db.get_last_deleted()


def test_write_failure_rolls_back_history_songs_and_duplicates(root, db, track, monkeypatch):
    path = track("a.wav")
    copy = track("b.wav")
    another = track("c.wav", 2)
    sync_library(root, db)
    before = db.get_last_added(), db.get_duplicates()
    path.unlink()
    copy.unlink()
    another.rename(root / "renamed.wav")
    track("new.wav", 3)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(db, "replace_duplicates", broken)
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        sync_library(root, db)
    assert (db.get_last_added(), db.get_duplicates()) == before
    assert not db.get_last_deleted() and not db.conn.in_transaction


def test_second_writer_cannot_run_concurrent_sync(root, db, track):
    track()
    sync_library(root, db)
    with MusicLibraryDB(db.db_path) as other:
        other.conn.execute("PRAGMA busy_timeout = 1")
        with db.transaction():
            assert other.get_last_added() == db.get_last_added()
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                sync_library(root, other)
        assert sync_library(root, other).unchanged == 1


def test_links_do_not_escape_root_or_recurse(root, db, track, tmp_path):
    track()
    external = tmp_path / "external.wav"
    external.write_bytes(b"outside")
    try:
        (root / "loop").symlink_to(root, target_is_directory=True)
        (root / "link.wav").symlink_to(external)
    except OSError:
        pytest.skip("Symlinks not available to this user")
    assert sync_library(root, db).total_files_on_disk == 1
