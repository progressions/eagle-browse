"""Read-only browse benchmark. Run with PYTHONPATH pointing at the checkout to test."""

import argparse
import hashlib
import statistics
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from library import EagleLibrary
from remote_library import RemoteMediaCache


def measure(label, operation, repeats, prepare=lambda: None):
    times = []
    for _ in range(repeats):
        prepare()
        start = time.perf_counter()
        result = operation()
        times.append((time.perf_counter() - start) * 1000)
    print(f"{label:42} {statistics.median(times):10.3f} ms", flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--thumbs", type=int, default=10000)
    args = parser.parse_args()
    if args.repeats < 1 or args.thumbs < 100:
        parser.error("use at least one repeat and 100 thumbnails")
    n = args.repeats
    lib = EagleLibrary(args.library)
    measure("Load (one run)", lib.load, 1)
    roots = [sf.id for sf in lib.smart_folders]
    folders = list(lib.smart_folders_by_id)
    print(f"{len(lib.items)} items, {len(roots)} roots, {len(folders)} smart folders")
    measure("Scan for imports", lib.scan_new_items, n)
    measure("Check for external edits", lib.refresh_changed_items, n)
    measure("Root badges (cold)", lambda: [lib.count_smart_folder(s) for s in roots],
            n, lib._invalidate_caches)
    counts = measure("All badges (cold)", lambda: [lib.count_smart_folder(s) for s in folders],
                     n, lib._invalidate_caches)
    measure("Recount roots (fresh=True)", lambda: [lib.count_smart_folder(s, fresh=True)
                                                    for s in roots], n)
    digest = hashlib.sha256()
    for sid, count in zip(folders, counts):
        rows = lib.query(smart_folder_id=sid)
        assert len(rows) == count
        digest.update(repr((sid, [item.id for item in rows])).encode())
    print("Ordered smart folder results SHA256", digest.hexdigest(), flush=True)
    measure("First search", lambda: lib.query(search="pn"), 1)
    measure("Follow-up search", lambda: lib.query(search="png"), n)
    if roots:
        def navigate():
            lib.scan_new_items()
            lib.refresh_changed_items()
            lib.count_smart_folder(roots[0], fresh=True)
            return lib.query(smart_folder_id=roots[0])

        measure("First root with disk checks and recount", navigate, n)
    with tempfile.TemporaryDirectory() as temp:
        cache = RemoteMediaCache(Path(temp))
        cache.thumbs_dir.mkdir()
        for i in range(args.thumbs):
            (cache.thumbs_dir / f"test{i}_1.png").touch()
        for label, start in (("hits", 0), ("misses", args.thumbs)):
            items = [SimpleNamespace(id=f"test{i}", modification_time=1)
                     for i in range(start, start + 100)]
            hits = measure(f"100 thumb {label} ({args.thumbs} cached)",
                           lambda: [cache.find_cached_thumb(it) for it in items], n)
            assert all(bool(hit) == (start == 0) for hit in hits)


if __name__ == "__main__":
    main()
