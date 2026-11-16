"""Build the offline trail index for a region (footpaths, tracks, hiking routes).

    python scripts/build_trail_index.py                 # switzerland
    python scripts/build_trail_index.py austria
    python scripts/build_trail_index.py switzerland --pbf path/to/file.osm.pbf

Uses the same Geofabrik extract as build_nature_index.py (data/osm/<region>-latest.osm.pbf,
downloaded if missing) and writes data/trails/<region>.sqlite3 (gitignored). The planner
uses it to steer loops towards trails and to find out-and-back / lollipop routes.
Needs pyosmium (pip install -e ".[offline]").
"""

import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from build_nature_index import download  # noqa: E402

from trailplanner.config import get_settings  # noqa: E402
from trailplanner.nature_index import download_url, region_slug  # noqa: E402
from trailplanner.trail_index import build_index, index_dir  # noqa: E402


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
    t0 = time.time()
    result = build_index(pbf, out, region=slug, source_url=url)
    print(f"Done in {time.time() - t0:.0f} s: {result['ways']} ways, {result['points']} points, "
          f"size {out.stat().st_size >> 20} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
