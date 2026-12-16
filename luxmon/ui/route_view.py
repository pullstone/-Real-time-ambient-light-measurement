"""경로 보기: 위치가 붙은 조도값을 좌표 평면에 점으로 찍고, 조도에 따라 색을 달리한다.

인터넷 지도를 쓰지 않는다. 첫 점을 원점으로 한 동서·남북 거리(m)로 그린다.
"""

from __future__ import annotations

import time
from datetime import datetime

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ..gps import quality_name
from ..track import LuxTrack, to_local_xy

LIVE, LOADED, SD = "live", "loaded", "sd"

# 한 가지 색의 밝기 단계: 옅을수록 어둡고 짙을수록 밝은 조도. 흰 바탕에서 가장 옅은 점도 보이게 고른 범위다.
RAMP = ["#84b9f3", "#6aabf1", "#519ced", "#338ced", "#257de0", "#2370cd", "#1b64be", "#1757ac",
        "#0f4a96", "#0e3d7e"]
LEVELS = 64
C_SURFACE, C_INK, C_INK2, C_AXIS = "#ffffff", "#191919", "#666666", "#c2c2c2"
C_NOW = "#f47230"
HINT = "점에 마우스를 올리면 그 값과 위치를 표시합니다. 드래그로 옮기고 휠로 확대합니다."


class RouteView(QWidget):
    open_requested = Signal()
    source_changed = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._tracks: dict[str, LuxTrack] = {LIVE: LuxTrack(), LOADED: LuxTrack(), SD: LuxTrack()}
        self._dirty = True
        self._next_draw = 0.0
        self._x = self._y = np.empty(0)
        self._decimals = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(4)
        header = QHBoxLayout()
        header.addWidget(QLabel("자료"))
        self.source_combo = QComboBox()
        self.source_combo.addItem("실시간", LIVE)
        self.source_combo.addItem("불러온 기록 파일", LOADED)
        self.source_combo.addItem("SD 카드 (위치 결합)", SD)
        self.source_combo.currentIndexChanged.connect(self._on_source_changed)
        header.addWidget(self.source_combo)
        self.btn_open = QPushButton("기록 파일 열기…")
        self.btn_open.setToolTip("GPS를 켜고 기록한 연속 CSV(lux_날짜_시각.csv)를 불러옵니다.\n"
                                 "불러온 위치는 SD 카드 기록에 위치를 붙일 때도 씁니다.")
        self.btn_open.clicked.connect(self.open_requested)
        header.addWidget(self.btn_open)
        self.btn_fit = QPushButton("전체 보기")
        self.btn_fit.clicked.connect(self.fit)
        header.addWidget(self.btn_fit)
        header.addStretch(1)
        self.count_label = QLabel()
        self.count_label.setStyleSheet(f"color: {C_INK2};")
        header.addWidget(self.count_label)
        layout.addLayout(header)

        self.plot = pg.PlotWidget(background=C_SURFACE)
        item = self.plot.getPlotItem()
        item.showGrid(x=True, y=True, alpha=0.18)
        item.setMenuEnabled(False)
        item.hideButtons()
        for name in ("left", "bottom"):
            ax = item.getAxis(name)
            ax.setPen(pg.mkPen(C_AXIS))
            ax.setTextPen(pg.mkPen(C_INK2))
            ax.enableAutoSIPrefix(False)
        item.setLabel("bottom", "동서 거리 (m, 오른쪽이 동쪽)")
        item.setLabel("left", "남북 거리 (m, 위쪽이 북쪽)")
        vb = item.getViewBox()
        vb.setAspectLocked(True)
        vb.setLimits(minXRange=2, minYRange=2)  # 제자리에서 흔들리는 몇 cm를 크게 확대하지 않는다
        self._colors = pg.ColorMap(np.linspace(0, 1, len(RAMP)), [pg.mkColor(c) for c in RAMP])
        self._brushes = np.array(
            [pg.mkBrush(c) for c in self._colors.getLookupTable(nPts=LEVELS, mode="qcolor")], dtype=object
        )
        self._dots = pg.ScatterPlotItem(size=10, pen=pg.mkPen(C_SURFACE, width=1), pxMode=True)
        self.plot.addItem(self._dots)
        # 실시간일 때 지금 위치를 고리로 표시한다.
        self._now = pg.ScatterPlotItem(size=18, brush=None, pen=pg.mkPen(C_NOW, width=2.5), pxMode=True)
        self.plot.addItem(self._now)
        self._picked = pg.ScatterPlotItem(size=15, brush=None, pen=pg.mkPen(C_INK, width=1.5), pxMode=True)
        self.plot.addItem(self._picked, ignoreBounds=True)
        self._bar = pg.ColorBarItem(values=(0, 1), colorMap=self._colors, interactive=False, width=14,
                                    label="조도 (LUX)")
        for ax in self._bar.axis, self._bar.getAxis("left"):
            ax.setPen(pg.mkPen(C_AXIS))
            ax.setTextPen(pg.mkPen(C_INK2))
            ax.enableAutoSIPrefix(False)
        item.layout.addItem(self._bar, 2, 5)
        self._mouse = pg.SignalProxy(self.plot.scene().sigMouseMoved, rateLimit=30, slot=self._on_mouse)
        layout.addWidget(self.plot, 1)

        self.hover_label = QLabel(HINT)
        self.hover_label.setStyleSheet(f"color: {C_INK2};")
        layout.addWidget(self.hover_label)
        self.setFocusProxy(self.plot)
        self.refresh(force=True)

    # ---------------------------------------------------------------- 자료

    @property
    def source(self) -> str:
        return self.source_combo.currentData()

    @property
    def live(self) -> LuxTrack:
        return self._tracks[LIVE]

    def track(self, key: str) -> LuxTrack:
        return self._tracks[key]

    def add_live(self, t: float, lux: float, fix) -> None:
        self.live.add(t, lux, fix)
        if self.source == LIVE:
            self._dirty = True

    def set_track(self, key: str, track: LuxTrack, show: bool = False) -> None:
        """불러온 기록이나 SD 자료를 바꾼다. show=True면 그 자료로 화면을 전환한다."""
        self._tracks[key] = track
        if show and self.source != key:
            self.source_combo.setCurrentIndex(self.source_combo.findData(key))
        elif self.source == key:
            self._dirty = True
            self.refresh(force=True)

    def _on_source_changed(self) -> None:
        self._dirty = True
        self.source_changed.emit(self.source)
        self.refresh(force=True)
        self.fit()

    def fit(self) -> None:
        self.plot.getPlotItem().getViewBox().enableAutoRange()

    # ---------------------------------------------------------------- 그리기

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh(force=True)

    def refresh(self, force: bool = False) -> None:
        """바뀐 것이 있으면 다시 그린다. 점이 많아 오래 걸리면 그만큼 드물게 그린다."""
        begin = time.perf_counter()
        if not self._dirty or (not force and (not self.isVisible() or begin < self._next_draw)):
            return
        self._dirty = False
        track = self._tracks[self.source]
        n = len(track)
        text = f"점 {n:,}개"
        if track.without_position:
            text += f" · 위치 없는 조도값 {track.without_position:,}개 제외"
        self.count_label.setText(text)
        self._picked.setData([], [])
        self.hover_label.setText(HINT if n else "위치가 붙은 조도값이 없습니다.")
        self._bar.setVisible(n > 0)
        if n == 0:
            self._x = self._y = np.empty(0)
            self._dots.setData([], [])
            self._now.setData([], [])
            return
        self._x, self._y = to_local_xy(track.lat, track.lon, (track.lat[0], track.lon[0]))
        lux = np.asarray(track.lux, dtype=np.float64)
        lo, hi = float(lux.min()), float(lux.max())
        if hi <= lo:
            hi = lo + 1
        index = np.clip(((lux - lo) / (hi - lo) * (LEVELS - 1)).round().astype(int), 0, LEVELS - 1)
        self._dots.setData(x=self._x, y=self._y, brush=self._brushes[index])
        self._bar.setLevels(values=(lo, hi))
        if self.source == LIVE:
            self._now.setData(self._x[-1:], self._y[-1:])
        else:
            self._now.setData([], [])
        end = time.perf_counter()
        self._next_draw = end + (end - begin) * 20

    def _on_mouse(self, args) -> None:
        pos = args[0]
        vb = self.plot.getPlotItem().getViewBox()
        i = -1
        if len(self._x) and vb.sceneBoundingRect().contains(pos):
            p = vb.mapSceneToView(pos)
            px, _py = vb.viewPixelSize()
            gap = np.hypot(self._x - p.x(), self._y - p.y()) / px
            i = int(gap.argmin())
            if gap[i] > 14:
                i = -1
        if i < 0:
            self._picked.setData([], [])
            if len(self._x):
                self.hover_label.setText(HINT)
            return
        track = self._tracks[self.source]
        self._picked.setData([self._x[i]], [self._y[i]])
        value = track.lux[i]
        shown = f"{value:,.0f}" if float(value).is_integer() else f"{value:,.1f}"
        self.hover_label.setText(
            f"{datetime.fromtimestamp(track.t[i]):%Y-%m-%d %H:%M:%S}   {shown} LUX   ·   "
            f"{track.lat[i]:.8f}, {track.lon[i]:.8f}   ·   {quality_name(track.quality[i])}"
        )
