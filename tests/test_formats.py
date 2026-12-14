"""Optional end-to-end codec tests using locally generated tones, never user files."""

import shutil
import subprocess

import pytest

from sync import sync_library


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg not installed")
@pytest.mark.parametrize("extension", ["mp3", "flac", "m4a", "aac", "wav"])
def test_audio_format(extension, db, root):
    path = root / f"tone.{extension}"
    subprocess.run([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=1", "-metadata", "title=  آواز   من  ",
        "-metadata", "artist=Example", "-metadata", "date=2022-05-01", str(path),
    ], check=True, timeout=20)
    assert sync_library(root, db).added == 1
    song, = db.get_last_added()
    assert song.format == extension and song.duration == 1
    # Raw ADTS and WAV INFO may not expose these tags through Mutagen.
    if extension in {"mp3", "m4a", "flac"}:
        assert (song.title, song.artist, song.year) == ("آواز من", "Example", 2022)
    assert sync_library(root, db, verify=True).unchanged == 1
    path.unlink()
    assert sync_library(root, db).removed == 1
    assert db.get_last_deleted()[0].title == song.title
