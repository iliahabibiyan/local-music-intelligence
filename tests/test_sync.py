import os
import shutil

import pytest

import sync
from scanner import compute_file_hash
from sync import sync_library


def test_nested_uppercase_extension_and_ignored_files(root, db, track):
    path = track("nested/ایشان.WaV")
    (root / "playlist.m3u").write_text("playlist")
    (root / "hidden.mp3").mkdir()
    assert sync_library(root, db).total_files_on_disk == 1
    song, = db.get_last_added()
    assert (song.title, song.path, song.format) == ("ایشان", path, "wav")


def test_duplicate_promotion_rename_then_last_copy_removed(root, db, track):
    path = track("Z.wav")
    sync_library(root, db)
    original, = db.get_last_added()
    duplicate = root / "A.wav"
    shutil.copy2(path, duplicate)
    report = sync_library(root, db)
    assert (report.added, report.moved, len(report.duplicates)) == (0, 0, 1)
    assert db.get_last_added() == [original]
    assert db.get_duplicates()[0]["original_path"] == str(path)
    path.unlink()
    assert sync_library(root, db).moved == 1
    promoted, = db.get_last_added()
    assert (promoted.id, promoted.added_at) == (original.id, original.added_at)
    assert (promoted.path, promoted.title) == (duplicate, "A")
    assert db.get_last_deleted() == db.get_duplicates() == []
    duplicate.unlink()
    assert sync_library(root, db).removed == 1
    assert db.get_last_deleted()[0].path == duplicate


def test_drop_only_duplicate_is_not_a_deletion(root, db, track):
    track("A.wav")
    copy = track("B.wav")
    sync_library(root, db)
    copy.unlink()
    report = sync_library(root, db)
    assert (report.removed, report.unchanged) == (0, 1)
    assert db.get_last_deleted() == db.get_duplicates() == []


def test_rename_with_title_tag_equal_to_old_stem(root, db, track):
    path = track("Old.wav", title="Old")
    sync_library(root, db)
    old, = db.get_last_added()
    new = path.rename(root / "New.wav")
    assert sync_library(root, db).moved == 1
    song, = db.get_last_added()
    assert (song.path, song.title, song.id, song.added_at) == (new, "Old", old.id, old.added_at)


def test_swap_two_paths_without_false_deletion(root, db, track):
    a, b = track("a.wav", 1), track("b.wav", 2)
    sync_library(root, db)
    before = {s.path: s for s in db.get_all_songs()}
    temp = a.rename(root / "temp")
    b.rename(a)
    temp.rename(b)
    report = sync_library(root, db, verify=True)
    assert (report.moved, report.added, report.removed) == (2, 0, 0)
    for old, new in ((a, b), (b, a)):
        song = db.get_song_by_id(before[old].id)
        assert song.path == new and song.added_at == before[old].added_at
        assert song.file_hash == compute_file_hash(new)
    assert db.get_last_deleted() == []


def test_rename_and_reuse_old_path(root, db, track):
    path = track()
    sync_library(root, db)
    old, = db.get_last_added()
    moved = path.rename(root / "z.wav")
    track(sample=2, title="Replacement")
    report = sync_library(root, db)
    assert (report.added, report.moved, report.removed) == (1, 1, 0)
    assert db.get_song_by_id(old.id).path == moved
    assert db.get_last_added(1)[0].title == "Replacement"


def test_overwritten_by_existing_track_archives_only_displaced_song(root, db, track):
    a, b = track("a.wav", 1), track("b.wav", 2)
    sync_library(root, db)
    shutil.copyfile(a, b)
    report = sync_library(root, db, verify=True)
    assert (report.removed, len(report.duplicates)) == (1, 1)
    assert db.get_last_added()[0].path == a
    assert db.get_last_deleted()[0].path == b


def test_cache_skips_hashes_and_metadata_for_copies_too(root, db, track, monkeypatch):
    track("a.wav")
    track("b.wav")
    sync_library(root, db)
    hashes = []

    def spy(path):
        hashes.append(path)
        return compute_file_hash(path)

    monkeypatch.setattr(sync, "compute_file_hash", spy)
    monkeypatch.setattr(sync, "read_metadata", lambda *_: pytest.fail("Unexpected parse"))
    report = sync_library(root, db)
    assert (report.unchanged, len(report.duplicates)) == (1, 1)
    assert hashes == []
    sync_library(root, db, verify=True)
    assert len(hashes) == 2


def test_verify_finds_a_change_hidden_by_same_size_and_mtime(root, db, track):
    path = track()
    sync_library(root, db)
    old, = db.get_last_added()
    track(sample=2)
    os.utime(path, ns=(old.mtime_ns, old.mtime_ns))
    assert sync_library(root, db).unchanged == 1
    assert sync_library(root, db, verify=True).updated == 1
    current, = db.get_last_added()
    assert current.file_hash == compute_file_hash(path) != old.file_hash
    assert (current.id, current.added_at) == (old.id, old.added_at)


def test_touch_same_bytes_preserves_import(root, db, track):
    path = track()
    sync_library(root, db)
    old, = db.get_last_added()
    os.utime(path, (1_000_000_000, 1_000_000_000))
    assert sync_library(root, db).updated == 1
    refreshed, = db.get_last_added()
    assert refreshed.mtime_ns != old.mtime_ns
    assert (refreshed.id, refreshed.added_at) == (old.id, old.added_at)


def test_invalid_download_is_retried_without_archiving_old_tags(root, db, track):
    path = track(title="Original")
    sync_library(root, db)
    old, = db.get_last_added()
    bad = root / "unfinished.mp3"
    bad.write_bytes(b"")
    path.write_bytes(b"incomplete")
    report = sync_library(root, db)
    assert report.failed == 2 and set(report.failed_paths) == {bad, path}
    assert db.get_last_added() == [old]
    assert db.get_last_deleted() == []
    track(title="Restored")
    assert sync_library(root, db).updated == 1
    assert db.get_song_by_id(old.id).title == "Restored"
