import hashlib
import os
import re
import unicodedata
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen import MutagenError

from models import Song, utc_now

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset({
    ".mp3",
    ".flac",
    ".wav",
    ".m4a",
    ".aac",
})

YEAR_PATTERN = re.compile(r"\b(19\d{2}|20\d{2})\b")
ID3V1_GENRE_PREFIX = re.compile(r"^\(\d+\)\s*")


def find_music_files(folder: Path) -> list[Path]:
    """Don't silently treat an inaccessible subtree as a set of deleted files."""
    root = folder.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(f"Path is not a directory: {root}")

    files: list[Path] = []
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                # Keep one real path per file; do not follow links outside the library.
                if entry.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif path.suffix.lower() in SUPPORTED_EXTENSIONS and entry.is_file(follow_symlinks=False):
                    files.append(path)
    return sorted(files)


def compute_file_hash(file_path: Path, chunk_size: int = 65536) -> str:
    """Compute SHA-256 content hash in fixed-size chunks (O(1) RAM)."""
    hasher = hashlib.sha256()
    with file_path.open("rb") as f:
        while chunk := f.read(chunk_size):
            hasher.update(chunk)
    return hasher.hexdigest()


def normalize_text(value: str | None) -> str | None:
    """Apply Unicode NFC normalization, trim edges, and collapse internal whitespace."""
    if not value:
        return None
    normalized = unicodedata.normalize("NFC", value)
    cleaned = " ".join(normalized.split())
    return cleaned if cleaned else None


def normalize_genre(value: str | None) -> str | None:
    """Normalize genre string and strip legacy ID3v1 numeric prefixes like '(17)Rock'."""
    cleaned = normalize_text(value)
    if not cleaned:
        return None
    cleaned = ID3V1_GENRE_PREFIX.sub("", cleaned).strip()
    return cleaned if cleaned else None


# WAV and some other readers expose ID3 frames even with easy=True.
ID3_KEYS = {
    "title": "TIT2", "artist": "TPE1", "album": "TALB", "genre": "TCON",
    "date": "TDRC", "originaldate": "TDOR", "year": "TYER",
}


def _extract_raw_tag(audio, key: str) -> str | None:
    """Extract the first non-empty tag across EasyID3/FLAC/MP4/WAV."""
    tags = getattr(audio, "tags", None)
    if not tags:
        return None
    raw = tags.get(key)
    if raw is None and key in ID3_KEYS:
        raw = tags.get(ID3_KEYS[key])
    raw = getattr(raw, "text", raw)
    values = raw if isinstance(raw, (list, tuple)) else [raw]
    for value in values:
        if value is not None and str(value).strip():
            return str(value)
    return None


def extract_year(audio) -> int | None:
    """Extract a 4-digit release year from common date/year metadata tags."""
    for key in ("date", "originaldate", "year"):
        raw = _extract_raw_tag(audio, key)
        if raw:
            match = YEAR_PATTERN.search(raw)
            if match:
                return int(match.group(1))
    return None


def read_metadata(
    file_path: Path,
    file_hash: str,
    file_size: int,
    mtime_ns: int,
) -> Song | None:
    """Read and normalize metadata tags into a canonical Song record."""
    try:
        audio = MutagenFile(file_path, easy=True)
        if audio is None:
            return None

        title = (
            normalize_text(_extract_raw_tag(audio, "title"))
            or normalize_text(file_path.stem)
            or file_path.stem
        )
        artist = normalize_text(_extract_raw_tag(audio, "artist"))
        album = normalize_text(_extract_raw_tag(audio, "album"))
        genre = normalize_genre(_extract_raw_tag(audio, "genre"))
        year = extract_year(audio)

        length = getattr(getattr(audio, "info", None), "length", None)
        duration = round(length) if length is not None else None

        audio_format = file_path.suffix.lower().lstrip(".")
        scan_time = utc_now()

        return Song(
            path=file_path,
            file_hash=file_hash,
            title=title,
            artist=artist,
            album=album,
            genre=genre,
            year=year,
            duration=duration,
            format=audio_format,
            file_size=file_size,
            mtime_ns=mtime_ns,
            scan_time=scan_time,
        )
    except MutagenError as exc:
        # Mutagen wraps I/O failures (sometimes more than once). They must
        # cancel sync, unlike malformed tags that can be retried next time.
        error = exc
        while isinstance(error, MutagenError):
            inner = error.args[0] if error.args else None
            error = inner if isinstance(inner, BaseException) else error.__cause__ or error.__context__
        if isinstance(error, OSError):
            raise error from exc
        return None
    except (ValueError, OverflowError):
        return None
