# Changelog

All notable changes to Eagle Browse are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.45] — 2026-12-30

### Changed

- Pressing `e` (`reveal_selected_in_files`) now populates a clean reveal folder (`~/.cache/eagle-browse/reveal/`) containing only the selected or marked asset(s) with clean display filenames (hardlinked with zero copy overhead, falling back to symlink/copy) and opens the default file manager (`folio` on Eric/Jack, `nautilus --select` on Ginger) directly there instead of dumping you into the cluttered B2 media cache directory.
- Prefer `xdg-open` in `_open_folder` so folder opens honor the user's default file manager (`folio`) before falling back to `nautilus`.

## [0.1.44] — 2026-12-30

### Added

- Add `Ideogram 4.6` (`ideogram`) as an optional engine toggle in the `Enhance bust` dialog (`app.py`, `integrations_queue.py`).

## [0.1.43] — 2026-12-30

### Fixed

- Fix `AttributeError` in `refresh_items()` on Backblaze B2 (`_request_external_refresh(0)` instead of `_schedule_external_refresh(delay_ms=0)`).

## [0.1.42] — 2026-12-30

### Fixed

- Apply folder auto-tags (e.g. adding an asset to `Eunbi` → auto-tag `eunbi`) in Backblaze B2 mode on single updates, batch updates, and direct imports (`s3_library.py`), matching local library behavior across all peers.
- Make sidebar view switching (including clicking `All items`) instant in Backblaze B2 mode by querying the local in-memory replica immediately and running B2 delta sync asynchronously in the background instead of blocking the view switch on WAN network I/O.

## [0.1.41] — 2026-12-28

### Fixed

- Detect GTK4 ghost windows on Hyprland (where `GSK_RENDERER=gl` under NVIDIA VRAM exhaustion reports GTK `mapped=True` without committing a Wayland buffer) by querying `hyprctl -j clients` in both `_on_activate` and the 3-second startup watchdog, and automatically re-exec with `GSK_RENDERER=cairo` (zero GPU VRAM) so Eagle Browse always opens reliably even while ComfyUI saturates VRAM.

## [0.1.40] — 2026-12-28

### Changed

- Accelerate `S3EagleLibrary.refresh_changed_items()` catch-up: when a peer is behind by `>= 30` events and a newer compacted snapshot exists in `catalog/latest.json`, jump straight to the compacted snapshot (~1.5s) instead of replaying hundreds of individual event JSONs serially, and fetch remaining tail events concurrently.

## [0.1.39] — 2026-12-28

### Fixed

- Unwrap `(node, parent_list, idx)` from `_find_smart_in_tree` in `s3_library.py` so nested smart-folder creation, editing, moving, and deletion work cleanly in Backblaze B2 mode and sync across peers.

### Added

- Automatically stamp `remade`, `remade-eunbi` / `remade-sofie`, and `remade-by:<id>` on source `inspo` videos when a character remake video imports into their set (`sets.apply_remake_lineage`).

## [0.1.38] — 2026-12-27

### Fixed

- Fix `h`/`j`/`k`/`l` asset grid navigation stopping when GTK4 moves focus onto a `GtkGridView` child tile (`notify::has-focus` now checks descendant focus via `_focus_is_grid` instead of `grid.has_focus()`).
- Focus the asset grid on initial library load, allow plain `h`/`j`/`k`/`l` to focus and navigate the grid from non-text/non-sidebar chrome (while keeping arrow keys native to sidebar/dropdowns), and support `j`/`k` alongside `h`/`l` in the inline viewer.

## [0.1.37] — 2026-12-27

### Fixed

- Prevent windowless primary `eagle-browse` instances from blocking future launches: `_on_activate` now ignores and reaps unmapped/invisible windows instead of calling `present()` on them, a startup map watchdog exits cleanly if a window never maps within 8 seconds, and `destroy` triggers fallback shutdown/quit.
- Write GUI startup/lifecycle diagnostics and uncaught tracebacks (plus `stderr` when launched with `/dev/null` under `uwsm-app`) to `~/.local/state/eagle-browse/gui.log`.

## [0.1.36] — 2026-12-26

### Added

- Add `eagle-cloud empty-trash [--older-than-days N] [--dry-run]` to permanently delete soft-deleted items and their B2/S3 media and thumbnail blobs (default: older than 30 days), propagate `item_purge` events to peers, and compact the catalog snapshot.
- Add `eagle-cloud gc [--keep-snapshots N] [--min-age-hours H] [--dry-run]` to reclaim superseded/orphaned B2/S3 blobs (e.g., after overwrite crops), older snapshots, and compacted event logs safely.

## [0.1.35] — 2026-12-26

### Fixed

- Hydrate Backblaze B2 videos into the bounded local LRU cache before opening `Gtk.Video` + `mpv`, eliminating choppy WAN GVFS HTTPS playback and double-streaming while keeping disk bounded.

## [0.1.34] — 2026-12-26

### Fixed

- Pass `on_ready=` as a keyword argument to `_with_local_media` in `open_crop_dialog` and `crop_selected_videos_916` so pressing `x` opens the crop dialog in B2 mode.

## [0.1.33] — 2026-12-26

### Added

- Enable image crop (overwrite and save-as-new), audio crop, 9:16 video crop, video in/out marks, video trim (`x`), and save video frame (`p`) directly in Backblaze B2 / S3 mode (GUI and `eagle-api`).

## [0.1.32] — 2026-12-26

### Added

- Serverless S3 / Backblaze B2 peer backend (`s3_client.py`, `s3_library.py`) with zero external Python dependencies, append-only event log, compacted gzipped snapshots, independent bounded LRU caches for originals (`s3_cache_mb`) and thumbnails (`s3_thumb_cache_mb`), and presigned `Range` video streaming.
- `eagle-cloud` CLI (`migrate`, `verify`, `compact`, `status`, `cache-prune`, `export`) with resumable parallel uploads and graceful `SIGTERM` pause/resume.
- Direct B2/S3 support in `eagle-inbox-watch` and manual GUI inbox import (`i`) so any peer host can import directly to B2.
- `eagle-api get` auto-hydration on B2/S3 (with `--no-ensure`), `eagle-api path <ID>`, and `eagle-api import <file>`.

## [0.1.31] — 2026-12-25

### Changed

- Default the `u → f` Flat-lay dialog and `post_flat_lay` integration to **Ideogram 4.6** (`1008×1792`, local Qwen3-VL auto-extraction with optional notes) on PromptForge, while keeping **Qwen 2.1** (`864×1536`) selectable as fallback.

### Fixed

- `eagle-server` no longer logs a traceback each time a client drops its connection.

## [0.1.30] — 2026-12-24

### Changed

- Enable the local SQLite catalog (v3, normalized typed columns, WAL mode) by default for `eagle-browse`, `eagle-api`, `eagle-server`, and `eagle-inbox-watch`. Set `EAGLE_BROWSE_SQLITE=0` to fall back to a plain disk scan.
- Start the GUI, `eagle-server`, and `eagle-inbox-watch` optimistically from SQLite v3 without synchronous per-item `stat()` calls or JSON parsing, overlap GUI catalog preload with GTK4/Libadwaita initialization, and reconcile against disk asynchronously in the background.
- Persist local metadata edits, imports, renames, duration backfills, and external refreshes incrementally into SQLite v3 so the catalog stays warm across restarts.
- Add lazy fast paths in `eagle-api` (`folders`, `smart-folder list`, `get`, single/multi-ID mutations, and `backfill-pf`) that avoid scanning the entire library, and use optimistic SQLite v3 + incremental new-import scan for `search`.

## [0.1.29] — 2026-12-15

### Added

- Opt-in local SQLite startup index and read-only comparison benchmark. See [SQLite catalog](docs/SQLITE_CATALOG.md).

### Fixed

- Validate cached IDs, record checksums and media paths before reusing SQLite rows.
- Keep preview-only items browsable, mark unavailable originals and prevent thumbnail substitution in local and remote libraries.

## [0.1.28] — 2026-12-14

### Changed

- Index smart-folder rules in memory, reuse normalized search text and update grid pages in batches. Import checks skip unchanged directory listings while retrying incomplete items and continuing to check external metadata edits.
- Remote browsing looks up cached thumbnails by filename and performs one delta request per folder change.

### Added

- Read-only browse benchmarks and an import-age storage report under `scripts/`. See [Local storage on Linux](docs/STORAGE.md).

## [0.1.27] — 2026-12-09

### Added

- Edit (`u` then `e`) can queue an Ideogram 4.6 edit of the focused still, alone or alongside other engines.

## [0.1.26] — 2026-12-06

### Added

- Remote library mode over Tailscale HTTP (Phase 1, #712):
  - New `eagle-server` headless HTTP library daemon (`--bind-tailscale`, optional Bearer token auth, cached gzipped `/v1/snapshot`, incremental `/v1/changes` delta feed, ETag/304 thumbnails, HTTP byte-range `206` video streaming, and `LibraryLock`-protected mutations) plus `eagle-server.service` systemd user unit.
  - `eagle-browse` and `eagle-api` accept `http(s)://` URLs via `EAGLE_LIBRARY`, CLI argument, or `library = "http://ginger:41596"` in `~/.config/eagle-browse/config.toml`.
  - Bounded local LRU disk cache (`~/.cache/eagle-browse/remote/`, configurable via `remote_cache_mb`) for remote thumbnails and on-demand media; Copy Path caches locally with the real filename so browser uploads and local editors work seamlessly.
  - Remote triage writes (ratings, tags, folders/auto-tags, delete/restore, rename, notes, sets, smart-folder CRUD) and PromptForge queue integrations run safely through the host library.

### Fixed

- `eagle-api --library <path-or-url> <subcommand>` no longer lets the subcommand's shared `--library` default overwrite a `--library` flag passed before the subcommand.

## [0.1.25] — 2026-11-28

### Fixed

- Inline image viewer zoom now anchors to the mouse cursor, keeps axes centered while narrower than the pane, and preserves drag-pan offsets across zoom steps instead of snapping back to the image center.
- Removed the 120 ms viewer scroll cooldown, duplicate scroll controller, and `ScrolledWindow` widget relayout on zoom; still images and A|B comparisons now render as viewport-sized GPU `Gsk` scaled textures.

## [0.1.24] — 2026-11-09

### Fixed

- Inline video preview disables GDK OpenGL interop alongside the default Vulkan renderer. Switching GSK alone still allowed video texture cleanup to abort in libepoxy with no current EGL/GLX context on GTK 4.24. Existing `GDK_DISABLE` flags are preserved; an explicit GL renderer opts out for troubleshooting.

### Changed

- Arch package now depends on `gst-plugin-gtk4` (`gtk4paintablesink`) for Gtk.Video playback.

## [0.1.23] — 2026-10-13

### Added

- Smart folder editor: tag and category rules can use "none are present", saved as Eagle's `identity` method; existing `identity` rules now load as editable rules instead of read-only (Fizzy #569).

## [0.1.22] — 2026-10-12

### Added

- Create folders (categories) from the sidebar, with name validation and immediate availability in filing controls (Fizzy #583).

## [0.1.21] — 2026-10-05

### Added

- Shift+E opens selected images in local PhotoSuite while retaining the Clip Editor handoff for video/audio.

## [0.1.20] — 2026-10-03

### Fixed

- Keep Intake assets selected after assigning a category removes them from the view, allowing follow-up metadata edits on the same assets. This includes single selections, multiple selections, collapsed groups, and an empty Intake view.

## [0.1.19] — 2026-10-02

### Fixed

- Restore GTK grid keyboard focus after rating/tag refreshes, preventing a delayed jump to the first image even when logical selection and scroll were initially restored correctly.

## [0.1.18] — 2026-10-02

### Changed

- Reuse library query caches across ordinary grid refreshes. Metadata edits, imports, folder-rule reloads, and external changes invalidate cached results; relative-date views expire on the next query after the local calendar day changes. Folder auto-tag changes also invalidate tag choices.

## [0.1.17] — 2026-10-01

### Fixed

- Rating or tagging an image that leaves the current smart folder selects the next image at the same position (or the previous image at the end), retaining scroll position. Images that still match remain selected, and background refreshes preserve navigation performed while the query runs.

## [0.1.16] — 2026-10-01

### Fixed

- The running window picks up metadata changes written outside it (`eagle-api` tag/rating/folder edits, Dropbox sync, Eagle or other tools) without a manual reload. Opening a folder or smart folder, returning focus to the window, or an `mtime.json` update re-checks item `metadata.json` files (read-only stat pass, about 130 ms for 37k items, plus a 30-second safety net), re-reads only changed items, and re-evaluates smart folders and counts. Grid/sidebar updates wait while a picker, dialog, smart-folder editor, or metadata batch is open, and an in-window edit is never overwritten by an older disk read.

- External-change notifications survive canceled navigation queries, and changes to hidden set members refresh visible set counts and the inspector.

## [0.1.15] — 2026-10-01

### Fixed

- Group combines all non-deleted members represented by selected collapsed group thumbnails, including members outside current filters, instead of moving only the representatives and splitting their groups. Individual views retain their existing behavior (PR #47).

## [0.1.14] — 2026-10-01

### Changed

- Batch metadata edits update the shared modification index once per batch and skip unchanged assets while preserving backups and atomic saves. In a disk-backed synthetic benchmark, assigning a category to 100 assets improved from a median of 4.77 seconds to 1.71 seconds (PR #45).
- Category, tag, rating, note, and group membership edits run in the background with progress. Accepted writes finish safely if the picker or window closes.

### Fixed

- Category and tag pickers report batch errors and reconcile mixed membership after partial failures instead of indicating full success.

## [0.1.13] — 2026-10-01

### Fixed

- Remember the Collapse groups toggle across restarts, saving both On and Off immediately. Existing installations default to Off until enabled (PR #43).

## [0.1.12] — 2026-10-01

### Changed

- Tag and folder edits on collapsed group thumbnails apply to every non-deleted member. Mixed selections deduplicate assets; inspector and editor values reflect shared and mixed metadata across all targets.

### Fixed

- Esc closes asset and group layers in order: video → group → originating folder or library view. The group parent is independent of Back history, preventing Esc from reopening a video.

## [0.1.11] — 2026-10-01

### Fixed

- Esc in a group grid now returns to the previous view using the same action as the Back button, before clearing selection or search. Open dialogs and individual asset viewers still close first.

## [0.1.10] — 2026-10-01

### Added

- Collapse groups toggle beside Sort displays one thumbnail per set after filtering and sorting. Opening the representative thumbnail shows all set members; turning the toggle off restores individual assets.

## [0.1.9] — 2026-09-25

### Changed

- Enhance bust opens with Qwen checked. Flux Klein and Krea 2 remain available.

## [0.1.8] — 2026-09-25

### Changed

- Edit dialog no longer shows the paragraph about other selected stills and engine behavior. The prompt box and engine checkboxes are unchanged.

## [0.1.7] — 2026-09-25

### Changed

- Edit (`u` then `e`) keeps posting `engine=qwen` (PromptForge maps that to Qwen Image 2.1). Other selected stills are sent as `ref_image_eagle_ids` for Qwen only, becoming `<image2>`…. Flux and Krea remain single-image edits. One focused still with no extras keeps the previous payload. Flat-lay now names the Qwen 2.1 workflow that PromptForge runs; bust, wardrobe, spicy, and flat-lay do not send extra refs ([#577](https://app.fizzy.do/6109848/cards/577)).

## [0.1.6] — 2026-09-07

### Added

- Opt-in `inbox_subfolders_as_categories` configuration (default false): recursively import intake media into the category named by its first subfolder. Category matching is case-insensitive, and new names are lowercase ([#551](https://app.fizzy.do/6109848/cards/551) / PR #31).

### Fixed

- Track intake readiness and duplicate-review signals by relative path so identical filenames in different subfolders remain independent.
- Refresh newly created categories in the browser sidebar and reload reused items so category membership, filtered views, and counts update immediately.

## [0.1.5] — 2026-09-04

### Added

- Shift+E sends every selected video/audio to the current Clip Editor project; Ctrl+Shift+E starts a new project with the whole selection ([#539](https://app.fizzy.do/6109848/cards/539) / PR #29). Requires Clip Editor with repeated `--video`/`--audio` (#540).

## [0.1.4] — 2026-09-02

### Added

- Multi-engine toggles on Edit, Add wardrobe, and Enhance bust: select Qwen / Flux / Krea independently and queue one PromptForge job per engine ([#512](https://app.fizzy.do/6109848/cards/512) / PR #26).
- Coordinated window shutdown: background workers check a shutdown signal and skip UI callbacks after close ([#525](https://app.fizzy.do/6109848/cards/525) / PR #25). See `docs/SHUTDOWN.md`.
- Lifecycle / concurrency / performance regression tests, plus a synthetic catalog fixture (`synth_catalog.py`) and README Testing section ([#526](https://app.fizzy.do/6109848/cards/526) / PR #24).
- Async inspector previews that reuse grid thumbnails when resolution is sufficient ([#523](https://app.fizzy.do/6109848/cards/523) / PR #23).
- Byte-bounded LRU thumbnail cache with zoom-size reclaim and debug metrics ([#522](https://app.fizzy.do/6109848/cards/522) / PR #21).
- Ctrl+Enter submits Edit / Flat-lay dialogs (plain Enter still inserts a newline) ([#505](https://app.fizzy.do/6109848/cards/505) / PR #22).

### Changed

- Flat-lay remains Qwen + QIE-2511 only (recipe lock); other edit surfaces support multi-engine submit.

### Fixed

- Package `py-modules` now includes `thumb_cache` and `shutdown_gate` so installed builds match source imports.

### Notes

- Spicy variations are not a Browse surface yet; multi-engine toggles cover Edit / wardrobe / bust only (#512).

## [0.1.3] — 2026-09-02

### Removed

- LAN phone-browse stack (`phone_server`, `phone-browse`, phone web UI, systemd unit) ([#519](https://app.fizzy.do/6109848/cards/519) / PR #19). Use the dedicated phone/LTE viewer instead.

### Fixed

- Duration backfill probes media outside the library write lock; short locked write batches with revalidation, backoff, and durable skip ([#518](https://app.fizzy.do/6109848/cards/518) / PR #18).

## [0.1.2] — 2026-09-02

### Fixed

- Query-cache invalidation is race-safe: synchronized clears plus a generation guard so stale in-flight queries cannot republish ([#517](https://app.fizzy.do/6109848/cards/517) / PR #16).

### Added

- U-menu Flat-lay: worn still → wardrobe sheet via PromptForge QIE recipe ([#510](https://app.fizzy.do/6109848/cards/510) / PR #15).
- Serialized, cancellable library queries (PR #13).

## [0.1.1] — 2026-08 / 2026-09

### Added

- Integrations menu (upscale / bust / wardrobe) and keyboard flow (`u` then letter) ([#477](https://app.fizzy.do/6109848/cards/477), [#478](https://app.fizzy.do/6109848/cards/478)).
- U-menu Edit → PromptForge ([#503](https://app.fizzy.do/6109848/cards/503)).
- Make more in PromptForge ([#483](https://app.fizzy.do/6109848/cards/483)).
- Stamp `pf:<id>` from `image-<id>-` filenames on import + backfill ([#482](https://app.fizzy.do/6109848/cards/482)).

## [0.1.0] — 2026-08

- Initial packaged release of the keyboard-first GTK Eagle.cool browser and inbox watcher.

[Unreleased]: https://github.com/progressions/eagle-browse/compare/v0.1.29...HEAD
[0.1.29]: https://github.com/progressions/eagle-browse/compare/v0.1.28...v0.1.29
[0.1.28]: https://github.com/progressions/eagle-browse/compare/v0.1.27...v0.1.28
[0.1.27]: https://github.com/progressions/eagle-browse/compare/v0.1.26...v0.1.27
[0.1.15]: https://github.com/progressions/eagle-browse/compare/v0.1.14...v0.1.15
[0.1.14]: https://github.com/progressions/eagle-browse/compare/v0.1.13...v0.1.14
[0.1.13]: https://github.com/progressions/eagle-browse/compare/v0.1.12...v0.1.13
[0.1.5]: https://github.com/progressions/eagle-browse/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/progressions/eagle-browse/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/progressions/eagle-browse/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/progressions/eagle-browse/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/progressions/eagle-browse/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/progressions/eagle-browse/releases/tag/v0.1.0
