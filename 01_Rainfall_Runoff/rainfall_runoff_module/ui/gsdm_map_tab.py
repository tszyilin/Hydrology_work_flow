"""GSDM Figure 2 (duration-limit zones) map.

Draws the 6-hour, intermediate and 3-hour zones as vector polygons from
``pmp_toolbox/data/gsdm_zones.json`` and drops the catchment centroid on top.
The limit lines are the Bureau's own digitisation (GSAM CD, Oct 2006,
``pmp_zones/gsdm_limits.shp``), in GDA94 lon/lat, so the marker sits in true
coordinates.  Rebuild the JSON with
``01_Rainfall_Estimation/02_PMP_QGIS/tools/build_gsdm_zones.py``.

matplotlib-only, no QGIS canvas.
"""
from __future__ import annotations

import json

from ....qt_compat import QLabel, QVBoxLayout, QWidget


# key in gsdm_zones.json -> (fill colour, legend label)
_ZONES = {
    "6": ("#bcd9ef", "6 hours (1000 km²)"),
    "intermediate": ("#f6e3a1", "Intermediate zone"),
    "3": ("#f2b8a0", "3 hours (1000 km²)"),
}


class GsdmMapTab(QWidget):
    """Map of GSDM Figure 2 duration-limit regions + catchment centroid marker."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._built = False
        self._lat = None
        self._lon = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        self._layout = layout
        self._info = QLabel("Loading GSDM duration-limit zones…")
        self._info.setWordWrap(True)
        layout.addWidget(self._info)

    def showEvent(self, e):
        super().showEvent(e)
        if not self._built:
            self._build()

    def _build(self):
        try:
            from matplotlib.backends.backend_qt5agg import (
                FigureCanvasQTAgg as FigureCanvas,
            )
            from matplotlib.figure import Figure
        except ImportError:
            self._info.setText(
                "GSDM map needs matplotlib, which is not available in this QGIS."
            )
            return

        try:
            path = self._data_dir() / "gsdm_zones.json"
            with open(path, "r", encoding="utf-8") as fh:
                self._data = json.load(fh)
        except Exception as exc:  # noqa: BLE001
            self._info.setText(
                f"Could not load GSDM zones: {type(exc).__name__}: {exc}"
            )
            return

        self._info.deleteLater()

        self._figure = Figure(figsize=(6.5, 6.5), tight_layout=True)
        self._canvas = FigureCanvas(self._figure)
        self._layout.addWidget(self._canvas, 1)

        self._ax = self._figure.add_subplot(111)
        self._draw_base_map()
        self._marker = None
        self._built = True
        self._redraw_marker()

    @staticmethod
    def _data_dir():
        from pathlib import Path
        return Path(__file__).resolve().parent.parent / "pmp_toolbox" / "data"

    def _draw_base_map(self):
        from matplotlib.patches import Patch

        ax = self._ax
        ax.clear()
        ax.set_facecolor("#ffffff")
        # Equal ground distance at ~25°S.
        ax.set_aspect(1 / 0.9, adjustable="datalim")
        ax.grid(True, linestyle=":", linewidth=0.5, color="#d6dbe0")

        for key, (colour, _label) in _ZONES.items():
            for ring in self._data["zones"].get(key, []):
                ax.fill(
                    [p[0] for p in ring], [p[1] for p in ring],
                    facecolor=colour, edgecolor="#3f4a52", linewidth=0.5,
                    zorder=1,
                )
        for lines in self._data.get("lines", {}).values():
            for line in lines:
                ax.plot(
                    [p[0] for p in line], [p[1] for p in line],
                    color="#1b1b1b", linestyle=(0, (1.5, 1.5)), linewidth=1.4,
                    zorder=2,
                )

        ax.legend(
            handles=[
                Patch(facecolor=c, edgecolor="#3f4a52", label=lbl)
                for c, lbl in _ZONES.values()
            ],
            loc="lower left", fontsize=8, framealpha=0.9,
        )
        ax.set_xlabel("Longitude (°E)")
        ax.set_ylabel("Latitude (°S)")
        ax.set_title(
            "GSDM Figure 2 — duration-limit zones (Bureau of Meteorology)"
        )
        ax.set_xlim(110, 156)
        ax.set_ylim(-45, -9)

    # ------------------------------------------------------------- public
    def set_location(self, lat, lon, layer_name: str = ""):
        self._lat = lat
        self._lon = lon
        if self._built:
            self._redraw_marker()

    def clear_location(self):
        self.set_location(None, None, "")

    def _redraw_marker(self):
        if self._marker is not None:
            for artist in self._marker:
                try:
                    artist.remove()
                except Exception:
                    pass
            self._marker = None

        if self._lat is None or self._lon is None:
            self._canvas.draw_idle()
            return

        ax = self._ax
        dot = ax.plot(
            self._lon, self._lat,
            marker="o", markersize=8,
            markerfacecolor="#d43a3a",
            markeredgecolor="#5a1010",
            linestyle="None", zorder=5,
        )
        text = ax.annotate(
            f"{self._lat:.4f}°S, {self._lon:.4f}°E",
            xy=(self._lon, self._lat),
            xytext=(6, 6),
            textcoords="offset points",
            fontsize=8,
            color="#5a1010",
            zorder=5,
        )
        self._marker = dot + [text]
        self._canvas.draw_idle()
