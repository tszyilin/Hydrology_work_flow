"""Build ``pmp_toolbox/data/gsdm_zones.json`` for the "GSDM zone map" tab.

The duration-limit zones of GSDM Figure 2, as polygons in GDA94 lon/lat:

* the 3 h and 6 h limit lines come from the Bureau's own digitisation,
  ``GSAM_CD_Oct_06/pmp_zones/gsdm_limits.shp``;
* the land outline is the union of the PMP method zones already shipped in
  ``pmp_toolbox/data/zones_all.json``.

The outline is split along both lines (each extended 1 degree past its ends so
it crosses the coast), and every piece is classified as 6-hour, intermediate or
3-hour by the same local test ``core/duration.py`` uses: if the nearest points
on the two lines lie in opposite directions the piece is in the band, otherwise
it belongs to the nearer line's side.

Needs pyshp and shapely, at build time only; the plugin reads plain JSON.

    python tools/build_gsdm_zones.py SHP_BASE ZONES_ALL_JSON OUT_JSON
"""

import json
import math
import sys

import shapefile
from shapely.geometry import LineString, Polygon, shape
from shapely.ops import nearest_points, split, unary_union

LINE_KEYS = {"6 hour Limit Line": "6", "3 hour Limit Line": "3"}


def _extend(line, d=1.0):
    c = list(line.coords)

    def ext(a, b):
        dx, dy = a[0] - b[0], a[1] - b[1]
        n = math.hypot(dx, dy)
        return (a[0] + dx / n * d, a[1] + dy / n * d)

    return LineString([ext(c[0], c[1])] + c + [ext(c[-1], c[-2])])


def main(shp, zones_json, out_path):
    lines = {}
    for sr in shapefile.Reader(shp, encoding="latin1").iterShapeRecords():
        key = LINE_KEYS.get(sr.record[0])
        if key:
            g = shape(sr.shape.__geo_interface__)
            lines[key] = list(getattr(g, "geoms", [g]))

    zones = json.load(open(zones_json, encoding="utf-8"))["zones"]
    land = unary_union(
        [Polygon(r).buffer(0) for z in zones for r in z["rings"]]
    )
    # Close the hairline seams left between neighbouring zone polygons.
    land = land.buffer(0.02, join_style=2).buffer(-0.02, join_style=2)

    cutter = unary_union([_extend(l) for ls in lines.values() for l in ls])
    six, three = unary_union(lines["6"]), unary_union(lines["3"])

    def classify(p):
        a = nearest_points(p, six)[1]
        b = nearest_points(p, three)[1]
        if (a.x - p.x) * (b.x - p.x) + (a.y - p.y) * (b.y - p.y) < 0:
            return "intermediate"
        return "6" if p.distance(six) < p.distance(three) else "3"

    groups = {"6": [], "intermediate": [], "3": []}
    for piece in split(land, cutter).geoms:
        groups[classify(piece.representative_point())].append(piece)

    def rnd(coords):
        return [[round(x, 4), round(y, 4)] for x, y in coords]

    out = {
        "source": "BoM GSAM CD (Oct 2006) pmp_zones/gsdm_limits.shp; "
        "land outline = union of zones_all.json",
        "zones": {},
        "lines": {k: [rnd(l.coords) for l in ls] for k, ls in lines.items()},
    }
    for key, pieces in groups.items():
        merged = unary_union(pieces).simplify(0.01)
        polys = getattr(merged, "geoms", [merged])
        out["zones"][key] = [
            rnd(p.exterior.coords) for p in polys if p.area > 0.002
        ]
        print(f"{key:>12}: {len(pieces)} pieces, {merged.area:.1f} deg2")

    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, separators=(",", ":"))


if __name__ == "__main__":
    main(*sys.argv[1:4])
