"""DuckDB Spatial layer: read Overture Buildings GeoParquet from S3.

We pre-build a STAC-driven spatial index of all Overture building Parquet
files at startup (`STACSpatialIndex.build()`). At request time we look up
the small set of files whose file-level bbox intersects the tile bbox and
hand that explicit list to `read_parquet`, bypassing DuckDB's wildcard
expansion + per-file metadata fetch (the source of the ~1-2 minute cold
start on the 512-file `*` query).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import urllib.request
from urllib.parse import urlparse

import duckdb

from buildings_cng.stac_index import STACSpatialIndex

logger = logging.getLogger("buildings-cng")

STAC_ROOT = "https://stac.overturemaps.org"
OVERTURE_THEME = "buildings"
OVERTURE_TYPE = "building"

_RELEASE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.\d+$")

_release: str | None = None
_release_lock = threading.Lock()


def _release_from_href(href: str) -> str | None:
    """Pull the release id out of a STAC root catalog child href.

    The catalog publishes absolute hrefs
    (`https://stac.overturemaps.org/2026-08-19.0/catalog.json`), and used to
    publish relative ones (`./2026-08-19.0/catalog.json`). Take the last path
    segment that looks like a release id so either form works -- the previous
    `href.strip("./").split("/")[0]` returned `https:` once Overture switched
    to absolute hrefs, which then 404'd every collection fetch.
    """
    for part in reversed([p for p in urlparse(href).path.split("/") if p and p != "."]):
        if _RELEASE_RE.match(part):
            return part
    return None


def _resolve_latest_release() -> str:
    """Fetch the STAC root catalog and return the latest release tag."""
    with urllib.request.urlopen(f"{STAC_ROOT}/", timeout=15) as resp:
        catalog = json.loads(resp.read())
    children = [
        lnk for lnk in catalog.get("links", []) if lnk.get("rel") == "child"
    ]
    # Overture flags one child as the latest release; trust that before
    # falling back to sorting the ids (they are zero-padded dates, so a
    # lexicographic sort is chronological).
    for link in children:
        if link.get("latest"):
            release = _release_from_href(link.get("href", ""))
            if release:
                logger.info("Overture release resolved: %s (flagged latest)", release)
                return release
    releases = sorted(
        r for r in (_release_from_href(l.get("href", "")) for l in children) if r
    )
    if not releases:
        raise RuntimeError("No child releases found in STAC root catalog")
    logger.info(
        "Overture release resolved: %s (newest of %d, no latest flag)",
        releases[-1], len(releases),
    )
    return releases[-1]


def get_overture_release() -> str:
    """Release id for every STAC/S3 path, resolved once per process.

    Deliberately lazy with no hardcoded fallback: Overture deletes old
    releases from the catalog after a few months, so a baked-in default is
    guaranteed to rot into 404s (the previous fallback 2026-06-17.0 is
    already gone). Failing loudly here beats serving 404s from a dead
    release. Set OVERTURE_RELEASE to pin one explicitly.
    """
    global _release
    if _release is not None:
        return _release
    with _release_lock:
        if _release is None:
            pinned = os.environ.get("OVERTURE_RELEASE")
            _release = pinned if pinned else _resolve_latest_release()
        return _release

_conn: duckdb.DuckDBPyConnection | None = None
_conn_lock = threading.Lock()

# DuckDB + spatial extension is not safe under concurrent queries from
# uvicorn's thread pool (we hit SIGSEGV inside _duckdb.cpython-*.so when
# the browser fires several tile requests in parallel). Serialise all
# query() calls with this lock until we move to per-request cursors or
# replace the spatial extension.
_query_lock = threading.Lock()

_stac_index: STACSpatialIndex | None = None
_stac_lock = threading.Lock()


def get_connection() -> duckdb.DuckDBPyConnection:
    """Lazy-init a process-wide DuckDB connection with spatial + httpfs loaded."""
    global _conn
    if _conn is not None:
        return _conn
    with _conn_lock:
        if _conn is None:
            con = duckdb.connect()
            con.execute("INSTALL spatial; LOAD spatial;")
            con.execute("INSTALL httpfs; LOAD httpfs;")
            con.execute("SET s3_region='us-west-2';")
            _conn = con
    return _conn


def get_stac_index() -> STACSpatialIndex:
    """Return the singleton STAC index (caller is responsible for `build()`)."""
    global _stac_index
    if _stac_index is not None:
        return _stac_index
    with _stac_lock:
        if _stac_index is None:
            _stac_index = STACSpatialIndex(
                release=get_overture_release(),
                theme=OVERTURE_THEME,
                type_=OVERTURE_TYPE,
            )
    return _stac_index


def query_buildings_in_bbox(
    bbox: tuple[float, float, float, float],
    min_height: float = 0.0,
    limit: int = 5000,
) -> list[dict]:
    """Return building rows whose bbox intersects `bbox`.

    `bbox` is `(west, south, east, north)` in EPSG:4326.

    Performance:
    - The STAC index pre-resolves the small set of Parquet files whose
      file-level bbox intersects the tile (typically 1-3 of the 512 total).
    - DuckDB then does row-group pruning inside those files using Overture's
      `bbox` column statistics, so the actual bytes pulled from S3 are
      proportional to the buildings in the tile, not to file size.
    """
    files = get_stac_index().files_intersecting(bbox)
    if not files:
        return []
    west, south, east, north = bbox
    con = get_connection()
    file_list_sql = "[" + ", ".join(f"'{f}'" for f in files) + "]"
    sql = f"""
      SELECT
        id,
        ST_AsWKB(geometry)        AS geom_wkb,
        height,
        num_floors,
        class
      FROM read_parquet({file_list_sql})
      WHERE bbox.xmin <= ?
        AND bbox.xmax >= ?
        AND bbox.ymin <= ?
        AND bbox.ymax >= ?
        AND (? <= 0 OR (height IS NOT NULL AND height >= ?))
      LIMIT ?
    """
    with _query_lock:
        rows = con.execute(
            sql,
            [east, west, north, south, min_height, min_height, limit],
        ).fetchall()
    cols = ("id", "geom_wkb", "height", "num_floors", "class")
    logger.info(
        "duckdb query: files=%d rows=%d bbox=%s min_height=%.1f",
        len(files), len(rows), bbox, min_height,
    )
    return [dict(zip(cols, r, strict=True)) for r in rows]
