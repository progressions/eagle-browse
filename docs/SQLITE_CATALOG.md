# Local SQLite catalog

The first milestone accelerates reopening a local Eagle library. It is opt-in.
Dropbox remains the source of truth. Eagle Browse continues to read and write
the locally synchronized Eagle files. The SQLite database is disposable.

## Try it

From the feature worktree, run the local desktop app with a separate app ID.
The usual GUI can still edit metadata and run duration backfill.

```bash
EAGLE_BROWSE_SQLITE=1 EAGLE_BROWSE_APP_ID=cool.eagle.Browse.Catalog \
  ./eagle-browse --no-update /path/to/Eagle.library
```

For a read-only test that opens no window and leaves no index behind, run

```bash
PYTHONPATH=. python scripts/benchmark_catalog.py /path/to/Eagle.library
```

The benchmark reads a local library five times. It compares a full scan,
initial index creation and three warm loads. It hashes the item fields, media
availability and ordered smart folder results after each timed load. Changes to the library
during measurement can trigger a mismatch. Times exclude the window,
thumbnail decoding, and the comparison itself.

The environment switch affects local libraries opened through `open_library`
by the GUI and API. Remote clients keep using the server snapshot and delta
feed. Direct callers such as the inbox watcher and server still use the
ordinary scanner. Unset the variable to return to normal startup.

## Index lifecycle

1. A hash of the resolved library path selects a versioned database under
   `$XDG_CACHE_HOME/eagle-browse/catalog/` (default `~/.cache/eagle-browse/catalog/`).
   The directory is private and new database files use mode 0600. They contain
   names, annotations, tags and other metadata in plain text. Keep the cache
   on local disk. The loader rejects paths inside the library or `~/Dropbox`.
2. Each load reads the folder and smart-folder definitions and enumerates the
   current `images/*.info` directories. Directory names are primary keys.
   The table also indexes Eagle IDs and import timestamps. Each record holds
   normalized metadata and relative media and thumbnail filenames. The v2
   database adds a SHA-256 checksum over each row to detect accidental changes.
   Older indexes are ignored and can be removed when clients are closed.
3. A hit requires matching stamps for both the directory and its metadata
   file. Each stamp includes inode, mtime, ctime and size. The loader verifies
   the checksum, checks the item ID against the directory, and confirms the
   original and any recorded thumbnail still resolve to files. A miss triggers
   a fresh scan of that directory. An ID conflict in the sidecar itself leaves
   the directory pending until the conflict clears.
4. Successful scans reconcile changed and removed rows in one transaction.
   A competing commit causes the older scan to skip persistence. An unchanged
   load performs no row writes. A busy or broken database falls back to
   ordinary scanning. Close clients and remove the affected local database
   to force a rebuild if corruption persists.
5. Edits and external changes still update the live model through the existing
   write and refresh logic. SQLite catches up at the next load. Lookup order,
   rule matching and text search use the in-memory model.

## Missing originals

Both startup modes keep an item visible when its preview arrives first.
The inspector shows **Original unavailable**. The API reports `has_media`
as false and retains the expected original path in `path`. Remote clients
can fetch the preview. The media endpoint returns HTTP 404 while the
original is absent.

If the expected filename is absent, the scanner accepts one unambiguous
non-preview file with the same extension and matching size when recorded.
Directories with only previews or unresolved links are retried during
refresh and excluded from SQLite reuse. Directories missing both files
remain pending. These checks do not download, delete or move any media.

## Next milestones

- Keep the index current between launches with batched updates after successful
  sidecar writes, imports and external refreshes. Retain startup reconciliation
  for crashes, Dropbox changes and writers that bypass the app.
- Measure indexed queries against the current in-memory implementation. Require
  identical item order, Unicode substring search and smart-folder semantics.
- Separate catalog membership from local file availability. Add verified
  Dropbox file identities, revisions and hash checks before enabling downloads.
  Test missing previews, offline operation and concurrent writes on a disposable
  library. The proposed [14-day storage policy](STORAGE.md) remains disabled.
