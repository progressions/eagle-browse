# Keeping older media available on Linux

## Measure local storage

Run this read-only report from the source checkout. Use a local library path.

```bash
PYTHONPATH=. python scripts/storage_report.py /path/to/Eagle.library --days 14
```

The report uses the import timestamp (`btime`). A recent rating or tag edit leaves
the age unchanged. Recent files, unknown or future dates, and ambiguous paths
are separate from the estimate for older originals. The estimate counts local
filesystem blocks for images and videos, including items in Trash. Shared blocks,
compression, ongoing sync and missing items can affect the result. The report
does not verify cloud copies or authorize removal.

## Available today

Keep one complete, synced copy on the host running the inbox watcher and
`eagle-server`. On secondary computers use the
[remote library](../README.md#remote-library-over-tailscale) with the default
2 GiB cache, or change `remote_cache_mb`. Test browsing, opening an old file,
Copy Path and any workflows that require a local path on each computer.
Remote browsing requires the host to be reachable. Some editing tools still
require a local library.

After verifying cloud sync and the remote workflow, Dropbox
[selective sync](https://help.dropbox.com/sync/selective-sync-overview)
can exclude the whole library on a secondary computer. This setting is per
computer. Check dependent services and scripts first. Keep any needed intake
folder synced separately. Never delete synced originals to free local space.

## A 14-day cache on the host requires additional work

Dropbox [does not provide online-only files on Linux](https://help.dropbox.com/sync/sync-icons-linux).
Selective sync acts on folders. Each Eagle `images/<id>.info` folder contains
the original, preview and metadata together. Excluding an individual folder
also hides that item's record from the local scanner. An item with metadata
and a preview can still appear in the browser while its original is missing.
The browser cannot retrieve the original from Dropbox automatically.

A future Dropbox-backed library could keep the current Dropbox paths and
use a separate working directory outside the sync tree.

1. Build a local catalog from Dropbox metadata, retain all previews and
   generate missing previews before testing retrieval. Track each original's
   file ID, revision, size and content hash.
2. Keep the last 14 days of imports, pinned files and pending writes locally.
   Keep unknown ages until verified. Fetch older originals into a bounded cache
   on open, export, Copy Path or edit. Verify the expected revision and content
   before exposing the file. Keep active files pinned while tools use them.
3. Exercise offline browsing, interrupted downloads, remote renames, deletion,
   concurrent edits and recovery with a disposable library first. Test the
   watcher, backups, external tools and server against that catalog. Require
   confirmed Dropbox writes and conflict handling before changing the host.
4. Only evict verified cache copies outside Dropbox. Keep the full synchronized
   copy until cloud parity and restores have been tested. Excluding the host
   library today would disrupt imports and remote clients.
