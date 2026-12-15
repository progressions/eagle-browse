"""Estimate local original-media space by import age. Never modifies the library."""

import argparse
import time
from collections import Counter
from pathlib import Path

from library import EagleLibrary


def inventory(items, *, now_ms, days):
    cutoff = now_ms - days * 86_400_000
    counts = Counter()
    sizes = Counter()
    for item in items:
        if not (item.is_image or item.is_video):
            continue
        if item.path == item.thumb or "_thumbnail." in item.path.name.lower():
            counts["ambiguous"] += 1
            continue
        try:
            stat = item.path.stat()
        except OSError:
            counts["unavailable"] += 1
            continue
        if item.btime <= 0 or item.btime > now_ms:
            bucket = "unknown age"
        elif item.btime >= cutoff:
            bucket = "recent"
        else:
            bucket = "older video" if item.is_video else "older image"
            if item.thumb is None or not item.thumb.is_file():
                counts["older without thumbnail"] += 1
        counts[bucket] += 1
        sizes[bucket] += stat.st_blocks * 512
    return counts, sizes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    parser.add_argument("--days", type=int, default=14)
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be positive")
    lib = EagleLibrary(args.library)
    lib.load()
    counts, sizes = inventory(lib.items, now_ms=int(time.time() * 1000), days=args.days)
    print(f"{len(lib.items)} local catalog entries, including trash. Cutoff {args.days} days by btime.")
    for key in ("recent", "older image", "older video", "unknown age"):
        print(f"{key:25} {counts[key]:6} files {sizes[key]/2**30:9.2f} GiB")
    old = sizes["older video"] + sizes["older image"]
    print(f"Older originals occupy an estimated {old/2**30:.2f} GiB in allocated blocks.")
    print(f"Older items without a separate thumbnail: {counts['older without thumbnail']}")
    print(f"Skipped ambiguous or unavailable paths: {counts['ambiguous'] + counts['unavailable']}")
    print("Local estimate only. Excludes sidecars, backups and missing items. Shared blocks may count twice.")
    print("No cloud verification or changes made.")


if __name__ == "__main__":
    main()
