"""Build the offline road index (fast roads and cycle lanes, for the road bike colours) for a region from a Geofabrik extract.

    python scripts/build_road_index.py                 # switzerland
    python scripts/build_road_index.py austria
    python scripts/build_road_index.py europe/italy/nord-ovest
    python scripts/build_road_index.py switzerland --pbf path/to/file.osm.pbf

Downloads <region>-latest.osm.pbf into data/osm/ (Switzerland is ~550 MB;
skipped if the file exists, use --refresh to re-download), then writes
data/roads/<region>.sqlite3. Both are gitignored. Needs pyosmium
(pip install -e ".[offline]"). Large countries need a lot of RAM; prefer
Geofabrik sub-regions for holidays (e.g. europe/france/provence-alpes-cote-d-azur).
"""

import argparse
import logging
import sys
import time
from pathlib import Path

import httpx

from trailplanner import __version__
from trailplanner.config import get_settings
from trailplanner.nature_index import download_url, region_slug
from trailplanner.road_index import build_index, index_dir


def download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    headers = {"User-Agent": f"trailplanner/{__version__} (open-source running route planner)"}
    with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=60) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        done, last = 0, 0.0
        with part.open("wb") as fh:
            for chunk in resp.iter_bytes(1 << 20):
                fh.write(chunk)
                done += len(chunk)
                if time.time() - last > 5:
                    last = time.time()
                    pct = f"{100 * done / total:.0f}%" if total else ""
                    print(f"  {done >> 20} MB {pct}", flush=True)
    part.replace(dest)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("region", nargs="?", default="switzerland")
    parser.add_argument("--pbf", type=Path, help="use this .osm.pbf instead of downloading")
    parser.add_argument("--refresh", action="store_true", help="re-download even if the extract exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    home = get_settings().home
    slug = region_slug(args.region)
    url = download_url(args.region)
    pbf = args.pbf or home / "data" / "osm" / f"{slug}-latest.osm.pbf"
    if args.pbf is None and (args.refresh or not pbf.is_file()):
        print(f"Downloading {url} -> {pbf}")
        download(url, pbf)
    if not pbf.is_file():
        print(f"Extract not found: {pbf}", file=sys.stderr)
        return 1
    out = index_dir(home) / f"{slug}.sqlite3"
    print(f"Building {out} from {pbf.name} ({pbf.stat().st_size >> 20} MB). This takes a few minutes.")
    # Big countries do not fit the node locations into memory: keep them in a temporary file.
    big = pbf.stat().st_size > 1_500_000_000
    store_file = pbf.with_suffix(".nodes.tmp")
    store_file.unlink(missing_ok=True)
    node_store = f"sparse_file_array,{store_file}" if big else "flex_mem"
    try:
        result = build_index(pbf, out, region=slug, source_url=url, node_store=node_store)
    finally:
        store_file.unlink(missing_ok=True)
    print(f"Done in {result['seconds']} s: {result['counts']}, size {out.stat().st_size >> 20} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
