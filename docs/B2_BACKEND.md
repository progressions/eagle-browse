# Serverless Backblaze B2 / S3 Backend

Eagle Browse can use any S3-compatible object store (Backblaze B2, Cloudflare R2,
AWS S3, or MinIO) as the canonical backend so **Ginger, Jack, and Eric act as
identical peer clients** with bounded local LRU disk caches and no central server.

## Bucket layout

```
s3://<bucket>/<prefix>/
├── media/<id>/<filename>                  # immutable original media (HTTP Range)
├── thumbs/<id>.<ext>                      # immutable thumbnails
├── catalog/latest.json                    # pointer to latest compacted snapshot
├── catalog/snapshot-<ts>-<rand>.json.gz   # gzipped full catalog snapshot
└── events/<ts_ms>-<rand>-<client>.json    # append-only immutable mutation events
```

## Per-machine configuration (`~/.config/eagle-browse/config.toml`)

Use the exact same bucket and credentials on Ginger, Jack, and Eric, tuning each
machine's local LRU disk cap independently:

```toml
library = "b2://your-bucket-name/eagle"
s3_endpoint = "https://s3.us-west-004.backblazeb2.com"
s3_region = "us-west-004"
s3_access_key = "004..."
s3_secret_key = "K004..."

# Per-machine local LRU caps (MiB)
s3_cache_mb = 10240        # originals cache (e.g. 10–25 GiB on Ginger, 4–10 GiB on Jack/Eric)
s3_thumb_cache_mb = 2048   # thumbnails cache (separate budget so videos never evict thumbs)
```

Credentials can also be supplied via environment variables (`EAGLE_S3_ACCESS_KEY`,
`EAGLE_S3_SECRET_KEY`, `EAGLE_S3_ENDPOINT`, `EAGLE_S3_REGION`, `EAGLE_LIBRARY`,
`EAGLE_S3_CACHE_MB`, `EAGLE_S3_THUMB_CACHE_MB`).

## Backblaze B2 setup

1. Create a **Private** bucket in Backblaze B2 (e.g. `isaac-eagle-library`).
   Note the **Endpoint** shown on the bucket page (e.g. `s3.us-west-004.backblazeb2.com`
   -> region `us-west-004`).
2. Create an **Application Key** scoped to that bucket with **Read and Write**
   access. Copy the `keyID` (`s3_access_key`) and `applicationKey` (`s3_secret_key`).

## Migration (read-only against existing Dropbox copy)

1. Dry-run first:

   ```bash
   eagle-cloud migrate ~/Dropbox/ISAAC/GENNIE/Eunbi.library --dry-run
   ```

2. Upload all originals, thumbnails (generating any missing thumbnails), and the
   initial compacted snapshot. Safe to interrupt and re-run (`--workers 8`):

   ```bash
   eagle-cloud migrate ~/Dropbox/ISAAC/GENNIE/Eunbi.library --workers 8
   ```

3. Verify 100% parity against the local library:

   ```bash
   eagle-cloud verify --local ~/Dropbox/ISAAC/GENNIE/Eunbi.library
   ```

4. Check local cache usage or prune at any time:

   ```bash
   eagle-cloud status
   eagle-cloud cache-prune
   ```

5. Escape hatch — reconstruct a standard Eagle `.library` directory anytime:

   ```bash
   eagle-cloud export /path/to/Restored.library
   ```

6. Trash purge and garbage collection (reclaim B2 storage):

   ```bash
   # Preview then purge soft-deleted items older than 30 days (use 0 for all trash)
   eagle-cloud empty-trash --older-than-days 30 --dry-run
   eagle-cloud empty-trash --older-than-days 30

   # Remove superseded blobs (e.g. after overwrite crops), older snapshots, and compacted events
   eagle-cloud gc --keep-snapshots 5 --min-age-hours 24 --dry-run
   eagle-cloud gc --keep-snapshots 5 --min-age-hours 24
   ```

## Direct intake from Eric (and Ginger)

Because every host is an equal peer, `eagle-inbox-watch` works directly against
`b2://...` on **any** machine:

- **Eric (direct ComfyUI → B2, skips Dropbox round trip):**
  Point `eagle-inbox-watch --inbox <comfy-output-dir>` at the B2 library (or run
  `eagle-api import <file> --move` from scripts). Renders upload directly to B2
  and appear on Ginger and Jack within seconds.
- **Ginger (optional Dropbox `intake/` bridge):**
  Keep `eagle-inbox-watch` watching `~/Dropbox/ISAAC/GENNIE/intake` into the same
  B2 library for ad-hoc drops from tools that still write into Dropbox `intake/`.
  Duplicate detection uses `sha256` from the local SQLite replica without
  re-downloading existing files.

## CLI helpers for scripts & PromptForge

- `eagle-api path <ID>` — downloads the original into the local LRU cache if
  evicted and prints its local filesystem path.
- `eagle-api get <ID> --ensure --json` — returns item JSON with a materialized
  local `path`.
- `eagle-api import <file> [--move] [--tag ...] [--folder ...]` — imports a file
  directly into B2 from any host.
