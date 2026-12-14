# Changelog

## 0.2.5 — Library history and reliable sync

- Show the 100 newest songs still in the library with `last-added`.
- Retain the last 100 detected removals with `last-deleted`, including previous paths and metadata but **no audio**.
- Preserve song identity across renames and exact-copy promotion. Cache duplicate hashes and support a full hash check with `sync --verify`.
- Protect against incomplete scans, inaccessible storage and unexpected mass removals. Commit library and history updates in one transaction.
- Add regression tests, Ruff configuration and automated checks on GitHub.

**Upgrade note:** Back up the database before opening it. Schema 2 upgrades to 3 automatically, using `scan_time` to estimate the original import time. For the first sync after upgrading, pass `--folder` with the original library path. See [the upgrade guide](README.md#upgrading).
