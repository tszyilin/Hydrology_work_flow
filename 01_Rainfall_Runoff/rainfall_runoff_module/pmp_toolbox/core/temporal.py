"""Design temporal patterns of PMP: GSDM, GTSMR and GSAM.

Data in ``data/temporal_patterns.json``, built by
``01_Rainfall_Estimation/02_PMP_QGIS/tools/build_temporal_patterns.py``:

GSDM
    Guidebook Table 1 (June 2003) -- one mass curve, % of PMP against % of
    duration in 5 % steps, used for every duration and area.
GTSMR
    Bureau CD (2005): per standard area and duration, one average-variability
    (AVM) pattern and an ensemble of design storms, for the coastal and inland
    zones; SW WA has storms only.  3-hour increments.
GSAM
    Bureau CD (Oct 2006): one pattern per standard area and duration, coastal
    and inland.  3-hour increments.

The standard area follows GTSMR guidebook Table 4.1 (catchment-area bands).
A few CD files are blank -- GTSMR inland 100 km2 for one, although the
guidebook's Appendix B lists them -- and those fall through to the nearest
standard area that has data.

Standard library only.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass

_DATA = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "data", "temporal_patterns.json"
)

with open(_DATA, "r", encoding="utf-8") as fh:
    DATA = json.load(fh)

#: Pattern-set keys and how they read on screen.
KIND_LABELS = {"avm": "AVM (average variability)", "storms": "Design storm"}

#: Zone code (as the depth tables spell it) -> pattern region.
_ZONE_REGION = {
    "COAST_S": "coastal",
    "COAST_W": "coastal",
    "INLAND_S": "inland",
    "SWWA_W": "swwa",
    "GSAM_CS": "coastal",
    "GSAM_CA": "coastal",
    "GSAM_IS": "inland",
    "GSAM_IA": "inland",
}

REGION_LABELS = {"coastal": "Coastal", "inland": "Inland", "swwa": "SW WA"}

#: The standard areas each CD is laid out in, whether or not every file has data.
STANDARD_AREAS = {
    "GTSMR": [100, 500, 1000, 2500, 5000, 10000, 20000, 40000, 60000, 100000, 150000],
    "GSAM": [100, 500, 1000, 2500, 5000, 10000, 20000, 40000],
}


def region_for_zone(zone: str | None) -> str | None:
    if not zone:
        return None
    return _ZONE_REGION.get(zone.strip().upper())


def kinds(method: str, region: str) -> list[str]:
    """Pattern sets available for a method/region, AVM first."""
    have = DATA.get(method, {}).get(region, {})
    return [k for k in ("avm", "storms") if have.get(k)]


def standard_areas(method: str, region: str, kind: str) -> list[int]:
    return sorted(int(a) for a in DATA[method][region][kind])


#: GTSMR guidebook (2005) Table 4.1: catchment area upper bound -> standard area.
TABLE_4_1 = [
    (300, 100), (750, 500), (1750, 1000), (3750, 2500), (7500, 5000),
    (15000, 10000), (30000, 20000), (50000, 40000), (80000, 60000),
    (125000, 100000), (float("inf"), 150000),
]


def table_area(method: str, area_km2: float) -> int:
    """Standard area for a catchment per GTSMR guidebook Table 4.1.

    GSAM uses the same bands, capped at its largest standard area (40,000 km2).
    """
    for upper, std in TABLE_4_1:
        if area_km2 < upper:
            break
    return min(std, max(STANDARD_AREAS[method]))


def nearest_area(area_km2: float, areas: list[int]) -> int:
    """The standard area nearest ``area_km2`` on a log scale."""
    a = max(area_km2, 1e-6)
    return min(areas, key=lambda s: abs(math.log(s) - math.log(a)))


def durations(method: str, region: str, kind: str, area: int) -> list[float]:
    return sorted(float(d) for d in DATA[method][region][kind][str(area)])


def pattern_names(
    method: str, region: str, kind: str, area: int, duration_hr: float
) -> list[str]:
    block = DATA[method][region][kind][str(area)].get(f"{duration_hr:g}")
    return list(block["patterns"]) if block else []


@dataclass
class Step:
    t_start_hr: float
    t_end_hr: float
    incr_pct: float
    cum_pct: float
    incr_mm: float
    cum_mm: float


def _steps(times_hr: list[float], incr_pct: list[float], depth_mm: float) -> list[Step]:
    """Build steps; percentages are rescaled to total exactly 100 %."""
    total = sum(incr_pct) or 1.0
    out, cum, t0 = [], 0.0, 0.0
    for t1, p in zip(times_hr, incr_pct):
        p = p * 100.0 / total
        cum += p
        out.append(Step(t0, t1, p, cum, depth_mm * p / 100.0, depth_mm * cum / 100.0))
        t0 = t1
    return out


def gsdm_steps(depth_mm: float, duration_hr: float) -> list[Step]:
    """GSDM Table 1 applied to a depth, in 5 %-of-duration steps."""
    tp = DATA["GSDM"]["time_pct"]
    cp = DATA["GSDM"]["cum_pct"]
    times = [duration_hr * t / 100.0 for t in tp[1:]]
    incr = [b - a for a, b in zip(cp, cp[1:])]
    return _steps(times, incr, depth_mm)


def long_steps(
    method: str,
    region: str,
    kind: str,
    area: int,
    duration_hr: float,
    name: str,
    depth_mm: float,
) -> list[Step]:
    """A GTSMR/GSAM pattern applied to a depth, in its 3-hour increments."""
    block = DATA[method][region][kind][str(area)][f"{duration_hr:g}"]
    incr = block["patterns"][name]
    step = block["step_hr"]
    times = [step * (i + 1) for i in range(len(incr))]
    return _steps(times, incr, depth_mm)
