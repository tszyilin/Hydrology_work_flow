"""Build ``pmp_toolbox/data/temporal_patterns.json`` for the "Temporal pattern" tab.

Sources (all Bureau of Meteorology):

GSDM
    Table 1 of the GSDM guidebook (June 2003): one mass curve, % of PMP
    against % of duration in 5 % steps.  Typed in here; it is 21 numbers.
GTSMR
    GTSMR CD (2005) ``temporal_patterns/standard_area_<A>/``:
    ``{coastal,inland}_avm_<A>.xls`` (one average-variability pattern) and
    ``{coastal,inland,swwa}_storms_<A>.xls`` (one column per design storm).
GSAM
    GSAM CD (Oct 2006) ``temporal_distributions/standard_area_<A>/``:
    ``{coastal|coast,inland}_<A>.xls`` (one pattern).

Every spreadsheet holds blocks headed ``<N>HOURS``, then a ``Time_hrs`` header
row, then one row per time step with the *incremental* % of the PMP depth.
Only incremental values are kept; cumulative ones are rebuilt from them.

Needs xlrd at build time only; the plugin reads plain JSON.

    python tools/build_temporal_patterns.py GTSMR_PATTERNS_DIR GSAM_PATTERNS_DIR OUT_JSON
"""

import json
import os
import re
import sys

import xlrd

GSDM_TIME_PCT = list(range(0, 101, 5))
GSDM_CUM_PCT = [0, 4, 10, 18, 25, 32, 39, 46, 52, 59, 64,
                70, 75, 80, 85, 89, 92, 95, 97, 99, 100]

_HOURS = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*HOURS\s*$", re.I)


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def parse_blocks(path):
    """{duration_hr: {"time_hr": [...], "columns": {name: [incr %]}}}."""
    sheet = xlrd.open_workbook(path).sheet_by_index(0)
    rows = [[sheet.cell_value(r, c) for c in range(sheet.ncols)]
            for r in range(sheet.nrows)]
    out, i = {}, 0
    while i < len(rows):
        m = _HOURS.match(str(rows[i][0]))
        if not m:
            i += 1
            continue
        duration = float(m.group(1))
        header = [str(h).strip() for h in rows[i + 1]]
        # Spelt "Time_hrs" or "Time_(hrs)" depending on the file.
        norm = [re.sub(r"[^a-z%]", "", h.lower()) for h in header]
        if norm[0] == "nostorms":
            # The Bureau has no storm for this duration at this area.
            i += 2
            continue
        if norm[0] != "timehrs":
            raise ValueError(f"{path}: no Time_hrs header under {rows[i][0]!r}")
        if "incremental%" in norm:
            cols = {"pattern": norm.index("incremental%")}
        else:
            cols = {h: j for j, h in enumerate(header) if j >= 2 and h}
        times, series = [], {k: [] for k in cols}
        i += 2
        while i < len(rows) and _num(rows[i][0]):
            times.append(float(rows[i][0]))
            for k, j in cols.items():
                v = rows[i][j]
                series[k].append(round(float(v), 4) if _num(v) else 0.0)
            i += 1
        if abs(times[-1] - duration) > 1e-6:
            raise ValueError(f"{path}: {duration} h block ends at {times[-1]} h")
        out[duration] = {"time_hr": times, "columns": series}
    return out


def _area_dirs(root):
    for name in sorted(os.listdir(root)):
        m = re.match(r"standard_area_(\d+)$", name)
        if m:
            yield int(m.group(1)), os.path.join(root, name)


def _find(folder, *stems):
    for f in os.listdir(folder):
        low = f.lower()
        if low.endswith(".xls") and any(low.startswith(s) for s in stems):
            return os.path.join(folder, f)
    return None


def _pack(blocks, single):
    """Blocks -> {duration: {"step_hr", "patterns": {name: [incr %]}}}."""
    res = {}
    for d, b in sorted(blocks.items()):
        steps = {round(b2 - b1, 6) for b1, b2 in zip([0.0] + b["time_hr"], b["time_hr"])}
        if len(steps) != 1:
            raise ValueError(f"uneven time steps {steps} at {d} h")
        cols = b["columns"]
        res[f"{d:g}"] = {
            "step_hr": steps.pop(),
            "patterns": ({"Pattern": cols["pattern"]} if single else cols),
        }
    return res


def main(gtsmr_dir, gsam_dir, out_path):
    data = {
        "source": {
            "GSDM": "GSDM guidebook (BoM, June 2003) Table 1",
            "GTSMR": "BoM GTSMR CD (2005) temporal_patterns",
            "GSAM": "BoM GSAM CD (Oct 2006) temporal_distributions",
        },
        "GSDM": {"time_pct": GSDM_TIME_PCT, "cum_pct": GSDM_CUM_PCT},
        "GTSMR": {},
        "GSAM": {},
    }
    for area, folder in _area_dirs(gtsmr_dir):
        for region in ("coastal", "inland", "swwa"):
            avm = _find(folder, f"{region}_avm_")
            storms = _find(folder, f"{region}_storms_")
            reg = data["GTSMR"].setdefault(region, {})
            if avm:
                reg.setdefault("avm", {})[str(area)] = _pack(parse_blocks(avm), True)
            if storms:
                reg.setdefault("storms", {})[str(area)] = _pack(parse_blocks(storms), False)
    for area, folder in _area_dirs(gsam_dir):
        for region, stems in (("coastal", ("coastal_", "coast_")), ("inland", ("inland_",))):
            f = _find(folder, *stems)
            if f:
                data["GSAM"].setdefault(region, {}).setdefault("avm", {})[str(area)] = (
                    _pack(parse_blocks(f), True)
                )

    for method in ("GTSMR", "GSAM"):
        for region, kinds in data[method].items():
            for kind, by_area in kinds.items():
                # Some CD files are blank (e.g. GTSMR inland 100 km2); drop
                # them so the plugin falls back to the nearest area with data.
                for area in [a for a, durs in by_area.items() if not durs]:
                    print(f"{method:5} {region:7} {kind:6} {area:>6} km2: EMPTY on CD, skipped")
                    del by_area[area]
                for area in sorted(by_area, key=int):
                    durs = by_area[area]
                    counts = {d: len(b["patterns"]) for d, b in durs.items()}
                    print(f"{method:5} {region:7} {kind:6} {area:>6} km2: {counts}")

    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"))


if __name__ == "__main__":
    main(*sys.argv[1:4])
