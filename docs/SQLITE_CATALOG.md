# Local SQLite catalog

Eagle Browse uses a disposable local SQLite v3 index by default to accelerate
reopening a local Eagle library across `eagle-browse`, `eagle-api`,
`eagle-server`, and `eagle-inbox-watch`. Dropbox and the local Eagle sidecars
remain the source of truth. Set `EAGLE_BROWSE_SQLITE=0` to disable the index
and return to plain disk scanning.

## Benchmark

For a read-only comparison that opens no window and leaves no index behind, run:

```bash
PYTHONPATH=. python scripts/benchmark_catalog.py /path/to/Eagle.library
```

The benchmark compares a full disk scan, initial v3 catalog creation, validated
warm loads, and optimistic warm loads, verifying record and smart-folder parity.

## Index lifecycle

1. A hash of the resolved library path selects a versioned database under
   `$XDG_CACHE_HOME/eagle-browse/catalog/` (default `~/.cache/eagle-browse/catalog/`),
   named `<sha256>-v3.sqlite3`. The directory uses mode `0700` and new database
   files use mode `0600`. The loader rejects paths inside the library or
   `~/Dropbox`. Databases use WAL mode (`PRAGMA journal_mode=WAL`) so concurrent
   readers (`eagle-browse`, `eagle-api`, `eagle-server`) do not block each other.
2. Each row stores normalized typed columns (`name`, `ext`, `tags`, `folders`,
   `is_deleted`, `size`, `width`, `height`, `annotation`, `modification_time`,
   `btime`, `created_time`, `star`, `duration`, `original`, `thumbnail`,
   `sort_ms`) plus integer directory/metadata stamps and a CRC-32 row checksum.
3. **Optimistic startup + background reconciliation**: On warm launch, the GUI,
   `eagle-server`, and `eagle-inbox-watch` load the cached catalog directly
   without synchronous per-item `stat()` calls or JSON parsing (overlapping the
   GUI load with GTK4/Libadwaita initialization). After the UI is active, a
   background worker runs `reconcile_catalog()` to verify directory/metadata
   stamps, checksums, and media paths against disk, updating live in-memory
   items in place and committing any diffs to SQLite v3. Pressing `r` in the GUI
   performs a full validated reload on demand.
4. **Incremental updates**: Local metadata writes, batch edits, soft deletes,
   renames, imports, duration backfills, and live external refreshes upsert
   affected rows into SQLite v3 so the index stays warm between launches.
5. **CLI fast paths (`eagle-api`)**: `folders` and `smart-folder list` read only
   `metadata.json`; `get` and single/multi-ID mutations load only the target
   `images/<id>.info` folders directly from disk and update SQLite v3; `search`
   and `tags` load optimistically from SQLite v3 plus an O(1) `images/` mtime
   check for brand-new imports.
6. **Fallback safety**: A missing, empty, locked, or damaged database falls back
   cleanly to ordinary disk scanning without preventing launch.

## Missing originals

Both startup modes keep an item visible when its preview arrives first.
The inspector shows **Original unavailable**. The API reports `has_media`
as false and retains the expected original path in `path`. Directories with
only previews or unresolved links are retried during refresh and excluded from
SQLite reuse.
