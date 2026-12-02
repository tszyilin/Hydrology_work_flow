"""Temporal-pattern tab: the design hyetograph of PMP for the current case.

Follows the session case selected in the PMP tab. Takes the depths that the
GSDM and GTSMR / GSAM sub-tabs already calculated for that case and spreads a
chosen duration's depth over time with the Bureau's design pattern:

* GSDM  -- guidebook Table 1 mass curve, 5 %-of-duration steps;
* GTSMR -- AVM pattern or one of the design storms, for the zone the season's
  depth came from (coastal / inland / SW WA), at the nearest standard area;
* GSAM  -- the coastal or inland pattern, at the nearest standard area.

Each case keeps its own choices (method, season, duration, pattern set,
standard area, pattern) in the session-case dict the PMP tab passes in, so
switching cases and back restores them, and Save writes the same block.

The selection logic is :func:`resolve`, which has no Qt in it, so the tab and
the workbook export cannot disagree.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field

from ....qt_compat import (
    QComboBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    Qt,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

METHODS = ("GSDM", "GTSMR", "GSAM")
HEADERS = [
    "Start (hr)", "End (hr)", "Increment (%)", "Cumulative (%)",
    "Rainfall (mm)", "Cumulative (mm)",
]


# ------------------------------------------------------------------ logic
@dataclass
class Resolved:
    methods: list = field(default_factory=list)
    method: str | None = None
    seasons: list = field(default_factory=list)     # [(label, zone)]
    season: str | None = None
    zone: str | None = None
    regions: list = field(default_factory=list)
    region: str | None = None
    kinds: list = field(default_factory=list)
    kind: str | None = None
    areas: list = field(default_factory=list)
    area: int | None = None
    area_km2: float | None = None
    durations: list = field(default_factory=list)
    duration: float | None = None
    names: list = field(default_factory=list)
    name: str | None = None
    depth_mm: float | None = None
    steps: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    title: str = ""


def _gsdm_result(gsdm_case):
    res = getattr(gsdm_case, "result", None)
    if not res:
        return None
    return res[0] if isinstance(res, (tuple, list)) else res


def _long_results(gtsmr_case):
    return {r.method: r for r in (getattr(gtsmr_case, "result", None) or [])}


def resolve(state: dict, gsdm_case, gtsmr_case) -> Resolved:
    """Work out every choice for a case, honouring ``state`` where it is valid.

    Writes the effective choices back into ``state``.
    """
    from ..pmp_toolbox.core import temporal as tp

    r = Resolved()
    gsdm = _gsdm_result(gsdm_case)
    longs = _long_results(gtsmr_case)
    results = {"GSDM": gsdm, **longs}
    r.methods = [m for m in METHODS if results.get(m) is not None]
    if not r.methods:
        r.notes.append(
            "No PMP depths for this case yet — press Calculate on the GSDM "
            "and/or GTSMR / GSAM tab first."
        )
        return r

    r.method = state.get("method") if state.get("method") in r.methods else r.methods[0]
    result = results[r.method]
    r.area_km2 = result.area_km2

    # Season: only seasons with a depth series.
    seasons = [s for s in result.seasons if s.by_duration]
    r.seasons = [(s.label, s.zone) for s in seasons]
    labels = [s.label for s in seasons]
    r.season = (
        state.get("season") if state.get("season") in labels
        else result.governing_season if result.governing_season in labels
        else labels[0]
    )
    season = seasons[labels.index(r.season)]
    r.zone = season.zone
    override_region = None

    if r.method == "GSDM":
        r.durations = [d.duration_hr for d in season.by_duration]
    else:
        # The season's zone picks the region, but the user may borrow another
        # region's patterns (e.g. coastal 100 km² where inland 100 km² is blank).
        natural = tp.region_for_zone(season.zone)
        r.regions = [g for g in tp.REGION_LABELS if tp.kinds(r.method, g)]
        r.region = (
            state.get("region") if state.get("region") in r.regions else natural
        )
        if r.region is None:
            r.notes.append(
                f"No temporal pattern set for zone {season.zone!r} — pick a "
                "pattern region."
            )
            return r
        if r.region != natural:
            override_region = r.region
            r.notes.append(
                f"Using {tp.REGION_LABELS[r.region].lower()} patterns for the "
                f"{season.zone} depth (chosen by user; the zone's own region is "
                f"{tp.REGION_LABELS.get(natural, 'none').lower()})."
            )
        r.kinds = tp.kinds(r.method, r.region)
        r.kind = state.get("kind") if state.get("kind") in r.kinds else r.kinds[0]
        r.areas = tp.standard_areas(r.method, r.region, r.kind)
        # Guidebook Table 4.1; if that file is blank on the CD, the nearest
        # standard area that has data.
        ideal = tp.table_area(r.method, r.area_km2)
        default = ideal if ideal in r.areas else tp.nearest_area(ideal, r.areas)
        r.area = state.get("area") if state.get("area") in r.areas else default
        if r.area == default and ideal not in r.areas:
            r.notes.append(
                f"Table 4.1 gives {ideal:,} km², but the "
                f"{tp.REGION_LABELS[r.region].lower()} pattern files for that "
                f"area are blank on the Bureau's CD; using {r.area:,} km², the "
                "nearest standard area with data. To use another region's "
                f"{ideal:,} km² patterns instead, change Pattern region."
            )
        have = set(tp.durations(r.method, r.region, r.kind, r.area))
        r.durations = [d.duration_hr for d in season.by_duration if d.duration_hr in have]
        if not r.durations:
            r.notes.append("No pattern durations match this method's depths.")
            return r

    ctrl = season.controlling_duration_hr
    sd = state.get("duration")
    r.duration = (
        sd if sd in r.durations
        else ctrl if ctrl in r.durations
        # Controlling duration has no pattern: take the biggest depth that does.
        else max(r.durations, key=lambda d: season.depth_at(d) or 0.0)
    )
    r.depth_mm = season.depth_at(r.duration)

    if r.method == "GSDM":
        r.steps = tp.gsdm_steps(r.depth_mm, r.duration)
        r.title = (
            f"GSDM, {r.duration:g} h, {r.depth_mm:,.0f} mm — guidebook Table 1"
        )
    else:
        r.names = tp.pattern_names(r.method, r.region, r.kind, r.area, r.duration)
        if not r.names:
            r.notes.append(
                f"No {tp.KIND_LABELS[r.kind].lower()} at {r.duration:g} h for "
                f"{r.area:,} km²."
            )
            return r
        r.name = state.get("name") if state.get("name") in r.names else r.names[0]
        r.steps = tp.long_steps(
            r.method, r.region, r.kind, r.area, r.duration, r.name, r.depth_mm
        )
        pat = "AVM" if r.kind == "avm" else f"storm {r.name}"
        r.title = (
            f"{r.method} {r.season} ({r.zone}), {r.duration:g} h, "
            f"{r.depth_mm:,.0f} mm — {tp.REGION_LABELS[r.region]} {pat}, "
            f"standard area {r.area:,} km²"
        )

    state.update(
        method=r.method, season=r.season, duration=r.duration,
        # Remember the region only as an override, so a later season with a
        # different zone still defaults to its own region.
        region=override_region, kind=r.kind, area=r.area, name=r.name,
    )
    return r


def workbook_block(state: dict, gsdm_case, gtsmr_case) -> list[list]:
    """Rows for the case sheet: a title, a header, then one row per step."""
    try:
        r = resolve(dict(state or {}), gsdm_case, gtsmr_case)
    except Exception:  # noqa: BLE001 - never block a save over this
        return []
    if not r.steps:
        return []
    rows = [[f"Temporal pattern — {r.title}"], list(HEADERS)]
    for s in r.steps:
        rows.append([
            round(s.t_start_hr, 4), round(s.t_end_hr, 4),
            round(s.incr_pct, 2), round(s.cum_pct, 2),
            round(s.incr_mm, 1), round(s.cum_mm, 1),
        ])
    return rows


# --------------------------------------------------------------------- UI
class TemporalPatternTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._state: dict = {}
        self._gsdm_case = None
        self._gtsmr_case = None
        self._case_name = ""
        self._resolved: Resolved | None = None
        self._updating = False
        self._ax = None
        self._canvas = None
        self._build()

    # ------------------------------------------------------------- build
    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)

        grid = QGridLayout()
        self.method = QComboBox()
        self.season = QComboBox()
        self.region = QComboBox()
        self.region.setToolTip(
            "Which region's Bureau patterns to use. Defaults to the zone the "
            "season's depth came from; pick another to borrow its patterns "
            "(e.g. coastal 100 km² where the inland 100 km² files are blank)."
        )
        self.duration = QComboBox()
        self.kind = QComboBox()
        self.area = QComboBox()
        self.name = QComboBox()
        self.name.setMinimumContentsLength(14)
        cells = [
            ("Method", self.method), ("Season", self.season),
            ("Pattern region", self.region), ("Duration", self.duration),
            ("Pattern set", self.kind), ("Standard area", self.area),
            ("Pattern", self.name),
        ]
        for i, (label, combo) in enumerate(cells):
            row, col = divmod(i, 4)
            grid.addWidget(QLabel(label), row, col * 2)
            grid.addWidget(combo, row, col * 2 + 1)
            combo.currentIndexChanged.connect(self._on_combo)
        for c in (1, 3, 5, 7):
            grid.setColumnStretch(c, 1)
        layout.addLayout(grid)

        self.info = QLabel("")
        self.info.setWordWrap(True)
        self.info.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(self.info)

        split = QSplitter(Qt.Orientation.Horizontal)
        self.table = QTableWidget(0, len(HEADERS))
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        split.addWidget(self.table)
        self._plot_host = QWidget()
        self._plot_layout = QVBoxLayout(self._plot_host)
        self._plot_layout.setContentsMargins(0, 0, 0, 0)
        split.addWidget(self._plot_host)
        split.setSizes([420, 600])
        layout.addWidget(split, 1)

        row = QHBoxLayout()
        row.addStretch(1)
        self.export_btn = QPushButton("Export CSV…")
        self.export_btn.clicked.connect(self._export_csv)
        row.addWidget(self.export_btn)
        layout.addLayout(row)

        try:
            from matplotlib.backends.backend_qt5agg import (
                FigureCanvasQTAgg as FigureCanvas,
            )
            from matplotlib.figure import Figure

            self._figure = Figure(figsize=(6, 4), tight_layout=True)
            self._canvas = FigureCanvas(self._figure)
            self._plot_layout.addWidget(self._canvas)
            self._ax = self._figure.add_subplot(111)
        except ImportError:
            self._plot_layout.addWidget(
                QLabel("The hyetograph needs matplotlib, which is not available.")
            )

    # ------------------------------------------------------------- public
    def set_case(self, state: dict, gsdm_case, gtsmr_case, name: str = ""):
        """Show ``state``'s pattern; ``state`` is the session-case dict slot."""
        self._state = state
        self._gsdm_case = gsdm_case
        self._gtsmr_case = gtsmr_case
        self._case_name = name
        if self.isVisible():
            self.refresh()

    def showEvent(self, e):
        super().showEvent(e)
        # Depths may have been (re)calculated since the case was selected.
        self.refresh()

    def refresh(self):
        try:
            r = resolve(self._state, self._gsdm_case, self._gtsmr_case)
        except Exception as exc:  # noqa: BLE001 - shown to the user
            r = Resolved(notes=[f"{type(exc).__name__}: {exc}"])
        self._resolved = r
        self._fill_combos(r)
        self._fill_info(r)
        self._fill_table(r)
        self._fill_plot(r)
        self.export_btn.setEnabled(bool(r.steps))

    # ------------------------------------------------------------ helpers
    def _fill_combos(self, r: Resolved):
        from ..pmp_toolbox.core import temporal as tp

        def fill(combo, items, current, enabled=True):
            combo.blockSignals(True)
            combo.clear()
            for text, data in items:
                combo.addItem(text, data)
            idx = combo.findData(current)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.setEnabled(enabled and combo.count() > 1)
            combo.blockSignals(False)

        long = r.method in ("GTSMR", "GSAM")
        fill(self.method, [(m, m) for m in r.methods], r.method)
        fill(
            self.season,
            [(f"{lbl} ({z})" if z else lbl, lbl) for lbl, z in r.seasons],
            r.season,
        )
        fill(
            self.region,
            [(tp.REGION_LABELS[g], g) for g in r.regions], r.region, long,
        )
        fill(self.duration, [(f"{d:g} h", d) for d in r.durations], r.duration)
        fill(self.kind, [(tp.KIND_LABELS[k], k) for k in r.kinds], r.kind, long)
        fill(self.area, [(f"{a:,} km²", a) for a in r.areas], r.area, long)
        fill(self.name, [(n, n) for n in r.names], r.name, long)

    def _fill_info(self, r: Resolved):
        parts = []
        if self._case_name:
            parts.append(f"<b>{self._case_name}</b>")
        if r.title:
            parts.append(r.title)
        if r.area_km2 is not None and r.method != "GSDM":
            parts.append(f"catchment {r.area_km2:,.1f} km²")
        text = " — ".join(parts)
        for note in r.notes:
            text += f"<br><span style='color:#a15c00'>{note}</span>"
        self.info.setText(text)

    def _fill_table(self, r: Resolved):
        self.table.setRowCount(len(r.steps))
        for i, s in enumerate(r.steps):
            vals = [
                f"{s.t_start_hr:g}", f"{s.t_end_hr:g}",
                f"{s.incr_pct:.2f}", f"{s.cum_pct:.2f}",
                f"{s.incr_mm:,.1f}", f"{s.cum_mm:,.1f}",
            ]
            for j, v in enumerate(vals):
                item = QTableWidgetItem(v)
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
                self.table.setItem(i, j, item)

    def _fill_plot(self, r: Resolved):
        if self._ax is None:
            return
        fig = self._figure
        fig.clear()
        ax = fig.add_subplot(111)
        self._ax = ax
        if not r.steps:
            ax.text(0.5, 0.5, "No pattern to show", ha="center", va="center",
                    transform=ax.transAxes, color="#5f6b75")
            ax.set_axis_off()
            self._canvas.draw_idle()
            return
        lefts = [s.t_start_hr for s in r.steps]
        widths = [s.t_end_hr - s.t_start_hr for s in r.steps]
        ax.bar(lefts, [s.incr_mm for s in r.steps], width=widths, align="edge",
               color="#4f7fb0", edgecolor="#2c4c6e", linewidth=0.5)
        ax.set_xlabel("Time (hours)")
        ax.set_ylabel("Rainfall per step (mm)")
        ax.set_xlim(0, r.steps[-1].t_end_hr)
        ax.grid(True, axis="y", linestyle=":", linewidth=0.5, color="#c9ced3")
        ax2 = ax.twinx()
        ax2.plot([0] + [s.t_end_hr for s in r.steps],
                 [0] + [s.cum_mm for s in r.steps],
                 color="#d43a3a", linewidth=1.5)
        ax2.set_ylabel("Cumulative (mm)", color="#a12a2a")
        ax2.set_ylim(0, r.depth_mm * 1.05)
        step = widths[0]
        unit = f"{step * 60:g} min" if step < 1 else f"{step:g} h"
        ax.set_title(f"{r.method} {r.duration:g} h PMP hyetograph ({unit} steps)",
                     fontsize=10)
        self._canvas.draw_idle()

    def _on_combo(self, *_args):
        if self._updating:
            return
        self._updating = True
        try:
            changed = self.sender()
            key = {
                self.method: "method", self.season: "season",
                self.region: "region",
                self.duration: "duration", self.kind: "kind",
                self.area: "area", self.name: "name",
            }.get(changed)
            if key is not None:
                self._state[key] = changed.currentData()
                # A new method / season / region / set invalidates what
                # hangs off it.
                if key in ("method", "season", "region", "kind"):
                    for k in ("name",) + (("area",) if key != "kind" else ()):
                        self._state.pop(k, None)
                if key == "area":
                    self._state.pop("name", None)
            self.refresh()
        finally:
            self._updating = False

    def _export_csv(self):
        r = self._resolved
        if r is None or not r.steps:
            return
        base = (self._case_name or "case").replace(" ", "_")
        suggested = f"{base}_{r.method}_{r.duration:g}h_temporal.csv"
        path, _ = QFileDialog.getSaveFileName(
            self, "Export temporal pattern", suggested, "CSV (*.csv)"
        )
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow([f"# {self._case_name}: {r.title}"])
                w.writerow(HEADERS)
                for s in r.steps:
                    w.writerow([
                        f"{s.t_start_hr:g}", f"{s.t_end_hr:g}",
                        f"{s.incr_pct:.4f}", f"{s.cum_pct:.4f}",
                        f"{s.incr_mm:.2f}", f"{s.cum_mm:.2f}",
                    ])
        except OSError as exc:
            QMessageBox.warning(self, "Could not export", str(exc))
