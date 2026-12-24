"""Compare disk, build, validated and optimistic warm loads with SQLite v3."""

import argparse
import gc
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from eagle_catalog import catalog_path
from library import EagleLibrary


def run(root, label, use_catalog, *, optimistic=False):
    library = EagleLibrary(root, use_catalog=use_catalog)
    start = time.perf_counter()
    library.load(optimistic=optimistic)
    elapsed = time.perf_counter() - start
    print(
        f"{label:10} {elapsed:.3f} s   {len(library.items)} items   "
        f"{library.catalog_hits} reused   "
        f"opt={library.loaded_optimistically}",
        flush=True,
    )
    digest = hashlib.sha256()
    for item in library.items:
        fields = (
            item.id, item.name, item.ext, item.tags, item.folders, item.path,
            item.thumb, item.is_deleted, item.size, item.width, item.height,
            item.annotation, item.modification_time, item.btime, item.created_time,
            item.star, item.duration, item.meta_stamp, item.preview_only,
            item.dangling_media_link, item.has_media,
        )
        digest.update(repr(fields).encode())
    for sid in library.smart_folders_by_id:
        digest.update(repr((sid, [i.id for i in library.query(smart_folder_id=sid)])).encode())
    return digest.digest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    args = parser.parse_args()
    root = args.library.expanduser().resolve()
    cache_home = Path.home() / ".cache"
    cache_home.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=cache_home) as cache:
        os.environ["XDG_CACHE_HOME"] = cache
        original = run(root, "disk", False)
        for label, optimistic in (
            ("build", False),
            ("val 1", False),
            ("val 2", False),
            ("opt 1", True),
            ("opt 2", True),
            ("opt 3", True),
        ):
            gc.collect()
            digest = run(root, label, True, optimistic=optimistic)
            if not optimistic and digest != original:
                raise SystemExit("Validated results changed. Recheck on a stable library.")
        print(f"Matching records and folder order. Catalog {catalog_path(root).stat().st_size / 2**20:.1f} MiB")


if __name__ == "__main__":
    main()
