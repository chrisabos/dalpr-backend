"""Server-side jurisdiction lookup from GPS.

The state a device reports is never trusted: the server works it out from the
coordinates using US Census cartographic boundaries (cb_2018_us_state_500k,
public domain; ~1:500,000 scale, so borders are accurate to roughly 100 m).

Because borders in the file are approximate, collection is also refused within
`settings.blocked_border_buffer_km` of any state whose rules forbid collection.
"""
from __future__ import annotations

import gzip
import json
import math
import os
from functools import lru_cache

from shapely import STRtree
from shapely.geometry import Point, shape
from shapely.ops import nearest_points
from shapely.prepared import prep

DATA_FILE = os.path.join(os.path.dirname(__file__), "data", "us_states_500k.geojson.gz")


@lru_cache(maxsize=1)
def _index():
    with gzip.open(DATA_FILE, "rt") as f:
        fc = json.load(f)
    codes, geoms = [], []
    for feat in fc["features"]:
        codes.append(feat["properties"]["code"])
        geoms.append(shape(feat["geometry"]))
    return codes, geoms, STRtree(geoms), [prep(g) for g in geoms]


def _km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def state_for(lat: float, lon: float) -> str | None:
    """Two-letter state/territory code containing the point, or None (ocean, Canada, Mexico...)."""
    codes, geoms, tree, prepared = _index()
    pt = Point(lon, lat)
    for i in tree.query(pt):
        if prepared[i].covers(pt):
            return codes[i]
    return None


def distance_km_to_state(code: str, lat: float, lon: float) -> float:
    """Great-circle distance from the point to the nearest edge of `code` (0 if inside)."""
    codes, geoms, _, prepared = _index()
    i = codes.index(code)
    pt = Point(lon, lat)
    if prepared[i].covers(pt):
        return 0.0
    near, _ = nearest_points(geoms[i], pt)
    return _km(lat, lon, near.y, near.x)


def near_any(codes_to_check, lat: float, lon: float, within_km: float) -> str | None:
    """First state in `codes_to_check` within `within_km` of the point, else None."""
    codes, geoms, _, _ = _index()
    pt = Point(lon, lat)
    # Cheap degree-space prefilter: 1 degree >= ~19 km of longitude even at 80° latitude.
    deg = within_km / 19.0 + 0.01
    for code in codes_to_check:
        if code not in codes:
            continue
        if geoms[codes.index(code)].distance(pt) > deg:
            continue
        if distance_km_to_state(code, lat, lon) <= within_km:
            return code
    return None


@lru_cache(maxsize=1)
def outlines_json() -> bytes:
    """State outlines for the operator console's scan map, simplified (~2 km) and rounded to keep it small.
    Served from our own server so the console loads no third-party map tiles."""
    from shapely.geometry import mapping
    with gzip.open(DATA_FILE, "rt") as f:
        fc = json.load(f)

    def rnd(c):
        return [rnd(x) for x in c] if isinstance(c[0], (list, tuple)) else [round(c[0], 2), round(c[1], 2)]

    feats = []
    for feat in fc["features"]:
        g = shape(feat["geometry"]).simplify(0.02, preserve_topology=True)
        if g.is_empty:
            continue
        m = mapping(g)
        feats.append({"type": "Feature", "properties": {"code": feat["properties"]["code"]},
                      "geometry": {"type": m["type"], "coordinates": rnd(m["coordinates"])}})
    return json.dumps({"type": "FeatureCollection", "features": feats}, separators=(",", ":")).encode()
