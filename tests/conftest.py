"""Real, short PCM files. No personal library, network, or test DB is required."""

import struct
import wave
from pathlib import Path

import pytest
from mutagen.id3 import TALB, TCON, TDRC, TIT2, TPE1
from mutagen.wave import WAVE

from database import MusicLibraryDB


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "Music آزمایشی"
    folder.mkdir()
    return folder.resolve()


@pytest.fixture
def db(tmp_path):
    with MusicLibraryDB(tmp_path / "test.db") as library:
        yield library
        assert library.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert library.conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.fixture
def track(root):
    def create(name="song.wav", sample=1, *, title=None) -> Path:
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            stream.writeframes(struct.pack("<h", sample) * 8000)
        if title is not None:
            audio = WAVE(path)
            audio.add_tags()
            for frame, text in (
                (TIT2, title), (TPE1, "  خواننده  من  "), (TALB, "Album"),
                (TCON, "(17)Rock"), (TDRC, "2022-05-01"),
            ):
                audio.tags.add(frame(encoding=3, text=text))
            audio.save()
        return path

    return create
