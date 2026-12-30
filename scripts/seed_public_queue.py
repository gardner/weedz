"""CLI wrapper to seed an open-licensed public labelling queue for weedz.llm.nz."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from weedz.discovery.public_queue_seed import (
    build_public_queue,
    collect_inat_items,
    collect_lila_items,
    collect_roadside_items,
)


def _require_path(parser: argparse.ArgumentParser, path: Path, *, want_dir: bool) -> None:
    ok = path.is_dir() if want_dir else path.is_file()
    if not ok:
        kind = "directory" if want_dir else "file"
        parser.error(f"Missing required source {kind}: {path}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Site data directory")
    parser.add_argument("--inat-manifest", type=Path, default=None)
    parser.add_argument("--lila-manifest", type=Path, default=None)
    parser.add_argument("--roadside-dir", type=Path, default=None)
    parser.add_argument("--inat-limit", type=int, default=80)
    parser.add_argument("--lila-limit", type=int, default=40)
    parser.add_argument("--roadside-limit", type=int, default=30)
    args = parser.parse_args(argv)

    buckets: list[list[dict[str, Any]]] = []
    if args.inat_manifest is not None:
        _require_path(parser, args.inat_manifest, want_dir=False)
        buckets.append(collect_inat_items(args.inat_manifest, limit=args.inat_limit))
    if args.lila_manifest is not None:
        _require_path(parser, args.lila_manifest, want_dir=False)
        buckets.append(collect_lila_items(args.lila_manifest, limit=args.lila_limit))
    if args.roadside_dir is not None:
        _require_path(parser, args.roadside_dir, want_dir=True)
        buckets.append(collect_roadside_items(args.roadside_dir, limit=args.roadside_limit))

    interleaved: list[dict[str, Any]] = []
    idx = 0
    while any(idx < len(bucket) for bucket in buckets):
        for bucket in buckets:
            if idx < len(bucket):
                interleaved.append(bucket[idx])
        idx += 1

    if not interleaved:
        parser.error("No admissible open-licensed photos found; refusing to overwrite queue")

    written = build_public_queue(interleaved, args.output)
    print(f"Seeded {len(written)} open-licensed public photos into {args.output / 'public-queue'}")


if __name__ == "__main__":
    main()
