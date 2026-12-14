# Local Music Intelligence

A local music library for people who want to know what changed in their collection. Scan a folder, search its metadata offline and see which songs went missing since the last successful sync. Nothing is uploaded, and the scanner never modifies or archives your audio.

**Phase 2.5 · Python CLI · SQLite schema 3**. Audio analysis and the Android app are future work. See [release notes](CHANGELOG.md).

## Quick start

Use Python 3.10+ in the project directory. If you already have a database, read [Upgrading](#upgrading) **before opening it**.

```sh
python -m venv .venv
# Activate on Windows (PowerShell): .\.venv\Scripts\Activate.ps1
# Activate on macOS/Linux: source .venv/bin/activate
python -m pip install -r requirements.txt
python main.py sync --folder "PATH_TO_MUSIC"
python main.py last-added --limit 10
python main.py last-deleted
```

Replace `PATH_TO_MUSIC` with the directory containing your music. The first successful sync saves that directory in `music_library.db` in the working directory. Run `python main.py sync` again after adding, moving or removing files. Running `python main.py` without a command also syncs and prints stats.

The scanner looks for MP3, FLAC, WAV, M4A and AAC files recursively. Metadata support depends on the container and tags. If a readable song has no title, the scanner uses its filename stem.

## What the history means

- **Last Added** shows up to 100 distinct songs still in the library, ordered by first successful import. This isn't necessarily download time. A rename or tag edit at the same path doesn't reset it.
- **Last Deleted** retains the latest 100 detected removals. Each entry is a metadata snapshot, including the previous path and detection time, not a recoverable audio file. It doesn't say who deleted a song or exactly when. Files never seen by a successful sync cannot appear here.
- Exact copies share one library entry. Removing a copy while another remains doesn't create a deletion event. Re-importing a song after a recorded removal creates a new entry without erasing the old event.
- Both history commands accept `--limit 1` through `--limit 100` and default to 100. These limits don't restrict the size of the music library.

## Commands

The following commands read the stored index without scanning the music directory:

```sh
python main.py stats
python main.py search -q "باران"
python main.py search --artist "Example" --format flac --year-from 2000
python main.py duplicates
python main.py last-added
python main.py last-deleted --limit 10
```

Use `python main.py search --help` for all filters. `--db` is a global option and goes **before** the command. To try another library without touching the default database:

```sh
python main.py --db demo.db sync --folder "PATH_TO_SAMPLE_MUSIC"
python main.py --db demo.db last-added
```

## Sync safety

- One database belongs to one library root. Use a different `--db` for a different folder. Keep your database and backups private: they contain song metadata and local paths.
- Regular sync reuses SHA-256 hashes for known paths with unchanged size and modification time. Run `python main.py sync --verify` to recompute hashes if content might have changed without changing those values. The hash compares file bytes, not musical similarity.
- Replacing a song at the same path with entirely new content may count as an edit if the old bytes are gone. Sync compares snapshots; it cannot reconstruct events between scans.
- Check the sync report for unparseable files. An incomplete download can be retried on the next sync. Access failures or detected in-scan changes abort the transaction rather than committing a partial removal history.
- A changed root identity or a large removal (100+ songs, or at least 10 songs and at least a quarter of the library) requires confirmation. Check the drive, path and permissions first. **Only if the change is intended**, run `python main.py sync --confirm-removals`. This updates the database; it does not delete audio.

## Upgrading

Opening a supported Phase 2 database with **any** database command, including `stats`, automatically migrates it to schema 3. Back it up first using a SQLite backup tool, keep the original safe and try the upgrade on a copy. The previous `scan_time` is the best available estimate of `added_at` for old rows. Earlier deletions can't be reconstructed.

For the first sync after upgrading, specify the original music folder explicitly, for example `python main.py --db upgraded-copy.db sync --folder "ORIGINAL_MUSIC_FOLDER"`, where `upgraded-copy.db` is your working copy. The first scan rebuilds hash trust for that folder.

## Development

```sh
python -m pip install -r requirements-dev.txt
python -m ruff check .
python -m pytest -q
```

The tests use temporary SQLite databases and generated audio. Installing FFmpeg on `PATH` enables five additional format cases; these are skipped if FFmpeg is missing. GitHub Actions installs FFmpeg, runs Ruff and executes the tests for pull requests into `main` and pushes to `main`.

`main.py` handles the CLI, `scanner.py` reads files and tags, `sync.py` reconciles snapshots, `database.py` owns SQLite operations and migrations, and `models.py` defines the records they exchange.
