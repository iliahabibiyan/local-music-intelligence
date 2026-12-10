from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import unicodedata

from mutagen import File as MutagenFile, MutagenError

from models import Song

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
    """Single-pass recursive scan returning deterministic, resolved audio paths."""
    if not folder.exists():
        raise FileNotFoundError(f"Music folder not found: {folder}")
    if not folder.is_dir():
        raise NotADirectoryError(f"Path is not a directory: {folder}")

    files = [
        p.resolve()
        for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS
    ]
    files.sort()
    return files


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


def _extract_raw_tag(audio, key: str) -> str | None:
    """Safely extract the first non-empty tag value across EasyID3/FLAC/MP4/WAV."""
    tags = getattr(audio, "tags", None)
    if not tags or key not in tags:
        return None
    raw = tags[key]
    if isinstance(raw, list):
        return str(raw[0]) if raw else None
    return str(raw) if raw is not None else None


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
        scan_time = datetime.now(timezone.utc).isoformat(timespec="seconds")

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
    except (MutagenError, OSError, ValueError):
        return None
