"""메인 화면."""

from __future__ import annotations

import html
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import APP_NAME, __version__
from ..protocol import EXPECTED_D14, BadFrame, Noise, Reading, hex_dump
from ..rawlog import RawCapture
from ..reader import RETRY_DELAY, LinkState, ReaderThread, Stamped, mono_clock
from ..recorder import CsvRecorder, PointRecorder, points_path, unique_path, unique_record_path
from ..sdcard import SdLog, decimals_needed, load_sd_file
from ..settings import AppSettings
from ..sources import SerialSource, SimSource, list_ports
from ..stats import TimeSeries, interval_stats
from ..track import (
    LuxTrack,
    RecordFile,
    RecordFormatError,
    load_record_csv,
    match_positions,
    save_sd_with_positions,
)
from ..validity import LUX_UNIT_NAME, Alert, FrameKind, PointResult, SampleTracker
from .gps_panel import GpsPanel
from .line_test_dialog import LineTestDialog, on_off
from .route_view import LOADED, SD, RouteView
from .settings_dialog import SettingsDialog

TICK_MS = 250
PORT_SCAN_MS = 3000

# (설정 키, 버튼 문구, 구간 길이[초])  None = 전체, "sd" = 불러온 파일 구간
RANGES: list[tuple[str, str, float | None]] = [
    ("1m", "1분", 60.0),
    ("5m", "5분", 300.0),
    ("30m", "30분", 1800.0),
    ("all", "전체", None),
]
RANGE_SD = "sd"

# 색상 (밝은 화면 기준)
C_SURFACE = "#ffffff"
C_INK = "#191919"
C_INK2 = "#666666"
C_GRID = "#e7e7e7"
C_AXIS = "#c2c2c2"
C_LIVE = "#257de0"  # 실시간 계열
C_SD = "#f47230"  # SD 카드 계열
C_GOOD = "#0aac23"
C_WARN = "#b26a00"
C_WARN_BG = "#fbb315"
C_CRIT = "#dc3c3d"

SIM_PORT = "__simulator__"

MODE_WARNING = "조도계가 조도 모드가 아닙니다. FUNCTION 버튼을 3초 눌러 LIgHt로 바꾸세요."
NOT_LUX_WARNING = "LUX 아님 · 집계 제외"
LUX_STALE_WARNING = "통신 중 · 조도 갱신 없음"
POINT_SAVE_FAILED = "지점 파일 저장 실패"
NOT_SAVED = "미저장"
NOT_RECORDING_WARNING = "⚠ 수신 중이지만 기록하고 있지 않습니다"


def fmt_num(value: float, decimals: int) -> str:
    return f"{value:,.{max(0, decimals)}f}"


def with_commas(text: str) -> str:
    """"12345.6" → "12,345.6" (소수 자릿수는 그대로 둔다)."""
    sign = "-" if text.startswith("-") else ""
    body = text.lstrip("-")
    whole, dot, frac = body.partition(".")
    try:
        whole = f"{int(whole):,}"
    except ValueError:
        return text
    return f"{sign}{whole}{dot}{frac}"


class MainWindow(QMainWindow):
    # 다른 스레드에서도 안전하게 로그를 남기기 위한 시그널 (문구, 종류)
    log_requested = Signal(str, str)

    def __init__(
        self,
        settings: AppSettings,
        simulate: bool = False,
        sim_interval: float = 1.0,
        sim_noise: bool = False,
        source_factory=None,
        clock=mono_clock,
        gps_source_factory=None,
        simulate_gps: bool = False,
    ) -> None:
        super().__init__()
        self.settings = settings
        self._simulate = simulate
        self._sim_interval = sim_interval
        self._sim_noise = sim_noise
        # 테스트용: 실제 포트 대신 쓸 입력원을 만드는 함수. 보통은 None.
        self._source_factory = source_factory
        self._gps_source_factory = gps_source_factory
        self._simulate_gps = simulate_gps  # 가상 GPS 경로도 함께 만든다 (--simulate의 기본)
        self._retry_delay = RETRY_DELAY
        # 단조 시계. 수신 스레드도 같은 것을 쓴다 (테스트에서 바꿔 끼울 수 있다).
        self._clock = clock
        # 어떤 값이 유효한 조도인지, 어떤 경고를 보일지는 모두 여기서 판정한다.
        self._tracker = SampleTracker(settings.base_interval)
        self._lux_segments: list[list[float]] = [[]]  # 연결별 유효 LUX 수신 시각(단조 시계)
        self._intervals_changed = False
        # 시뮬레이터가 만든 파일이 실제 측정 파일과 섞이지 않도록 이름 앞에 표시를 붙인다.
        self._file_prefix = "sim_" if simulate else ""

        self._raw: RawCapture | None = None
        self._auto_record_pending = False
        self._last_d14 = EXPECTED_D14
        self._seen_channels: set[str] = set()
        self._seen_lower_units: set[str] = set()
        self._n_bytes = 0
        self._sd_t0: np.ndarray | None = None  # 정렬된 SD 시각 (보정 전)
        self._sd_t: np.ndarray | None = None  # 시각 보정을 더한 값
        self._sd_v: np.ndarray | None = None
        self._sd_decimals = 0
        self._sd_matches: list = []  # SD의 LUX 행마다 (GPS 값, 시각 차이) 또는 None
        self._record_file: RecordFile | None = None  # 경로 보기로 불러온 기록 파일

        self._thread: ReaderThread | None = None
        self._old_threads: list[ReaderThread] = []
        self._closed = False
        self._link_up = False
        self._unit = ""  # 상단 표시값의 마지막 단위 (바뀌었을 때 알리는 용도)
        self._decimals = 0
        self._series = TimeSeries()
        self._recorder: CsvRecorder | None = None
        self._points: PointRecorder | None = None
        self._point_errors = 0
        self._marks: list[tuple[datetime, str, pg.InfiniteLine]] = []
        self._mark_no = 1
        self._sd: SdLog | None = None
        self._sd_name = ""
        self._legend = None
        self._n_good = 0
        self._n_bad = 0
        self._n_noise = 0
        self._known_ports: tuple[str, ...] = ()
        self._range_key = "5m"

        title = f"{APP_NAME} v{__version__}"
        if simulate:
            title += "  [시뮬레이터 모드]"
        self.setWindowTitle(title)
        self.resize(1200, 800)

        self.log_requested.connect(self._append_log)
        self._build_ui()
        self._restore()

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(TICK_MS)
        self._tick_timer.timeout.connect(self._on_tick)
        self._tick_timer.start()

        self._port_timer = QTimer(self)
        self._port_timer.setInterval(PORT_SCAN_MS)
        self._port_timer.timeout.connect(self._auto_refresh_ports)
        if not simulate:
            self._port_timer.start()

        self.log(f"프로그램 시작 (설정 파일: {self.settings.file_name})")
        if simulate:
            self.log("시뮬레이터 모드: 가상 프레임을 생성합니다. 실제 장비 값이 아닙니다.", "warn")
            QTimer.singleShot(0, self.connect_device)

    # ================================================================ 화면 구성

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        root.addLayout(self._build_connection_bar())

        body = QHBoxLayout()
        body.setSpacing(10)
        root.addLayout(body, 1)

        left = QVBoxLayout()
        left.setSpacing(8)
        left.addWidget(self._build_display_card())
        left.addWidget(self._build_record_box())
        left.addWidget(self._build_mark_box(), 1)
        left.addWidget(self._build_sd_box())
        left_widget = QWidget()
        left_widget.setLayout(left)
        left_widget.setFixedWidth(380)
        left.setContentsMargins(0, 0, 0, 0)
        body.addWidget(left_widget)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self._build_view_tabs())
        splitter.addWidget(self._build_diagnostics_panel())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([520, 200])
        # GPS 상태 줄은 오른쪽 열 위에 둔다. 왼쪽 열이 이미 높이를 다 쓰고 있어, 창 전체에
        # 한 줄을 더하면 작은 노트북 화면을 넘친다.
        right = QVBoxLayout()
        right.setSpacing(6)
        right.addWidget(self._build_gps_panel())
        right.addWidget(splitter, 1)
        body.addLayout(right, 1)

        # 단축키 Space: 지점 기록. 메모 입력란에 글자를 치는 중에는 공백이 입력된다.
        self._space = QShortcut(QKeySequence(Qt.Key.Key_Space), self)
        self._space.setContext(Qt.ShortcutContext.WindowShortcut)
        self._space.setAutoRepeat(False)
        self._space.activated.connect(self.add_mark)

    def _build_connection_bar(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        bar.addWidget(QLabel("포트"))
        self.port_combo = QComboBox()
        self.port_combo.setMinimumWidth(360)
        self.port_combo.setToolTip("★ FTDI 표시가 있는 포트가 USB-RS232 변환 케이블입니다.")
        bar.addWidget(self.port_combo)
        self.btn_refresh = QPushButton("새로고침")
        self.btn_refresh.clicked.connect(lambda: self.refresh_ports(announce=True))
        bar.addWidget(self.btn_refresh)
        self.btn_connect = QPushButton("연결")
        self.btn_connect.setMinimumWidth(90)
        self.btn_connect.clicked.connect(self._toggle_connection)
        bar.addWidget(self.btn_connect)
        self.btn_settings = QPushButton("설정…")
        self.btn_settings.clicked.connect(self._open_settings)
        bar.addWidget(self.btn_settings)
        bar.addSpacing(12)
        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.TextFormat.RichText)
        bar.addWidget(self.status_label, 1)
        self._set_status(C_INK2, "연결 안 됨")
        return bar

    def _build_gps_panel(self) -> QWidget:
        self.gps_panel = GpsPanel(
            self.settings, self._clock, simulate=self._simulate, sim_gps=self._simulate_gps, sim_noise=self._sim_noise,
            source_factory=self._gps_source_factory, parent=self,
        )
        self.gps_panel.log_message.connect(self.log)
        self.gps_panel.raw_text.connect(self._append_gps_raw)
        return self.gps_panel

    def _build_view_tabs(self) -> QWidget:
        self.view_tabs = QTabWidget()
        self.view_tabs.setDocumentMode(True)
        self.view_tabs.tabBar().setFocusPolicy(Qt.FocusPolicy.NoFocus)  # Space가 지점 기록으로 가게 한다
        self.view_tabs.addTab(self._build_graph_panel(), "조도 그래프")
        self.route_view = RouteView()
        self.route_view.open_requested.connect(self._choose_record_file)
        self.route_view.source_changed.connect(self._on_route_source_changed)
        self.view_tabs.addTab(self.route_view, "경로 (GPS)")
        return self.view_tabs

    def _build_display_card(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        card.setStyleSheet(
            f"#card {{ background: {C_SURFACE}; border: 1px solid {C_GRID}; border-radius: 8px; }}"
        )
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(4)

        caption = QLabel("현재 조도")
        caption.setStyleSheet(f"color: {C_INK2};")
        layout.addWidget(caption)

        row = QHBoxLayout()
        self.value_label = QLabel("—")
        font = QFont(self.font())
        font.setPointSize(52)
        font.setBold(True)
        self.value_label.setFont(font)
        self.value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        self._value_color = C_AXIS
        self.value_label.setStyleSheet(f"color: {self._value_color};")
        self.value_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        row.addWidget(self.value_label, 1)
        self.unit_label = QLabel("")
        unit_font = QFont(self.font())
        unit_font.setPointSize(18)
        self.unit_label.setFont(unit_font)
        self.unit_label.setStyleSheet(f"color: {C_INK2}; padding-bottom: 12px;")
        self.unit_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        self.unit_label.setMinimumWidth(70)
        row.addWidget(self.unit_label)
        layout.addLayout(row)

        self.last_label = QLabel("마지막 수신: —")
        self.last_label.setStyleSheet(f"color: {C_INK2};")
        layout.addWidget(self.last_label)

        self.sub_label = QLabel("온도: —")
        self.sub_label.setStyleSheet(f"color: {C_INK2};")
        self.sub_label.setToolTip("하단 표시값 프레임(D13='2') 가운데 단위가 온도인 것만 여기에 표시합니다.")
        layout.addWidget(self.sub_label)

        # 경고 자리: 한 번에 하나만 보인다. 무엇을 보일지는 validity.SampleTracker.alert()가 정한다.
        self.stale_label = QLabel("⚠ 수신 없음")
        self.stale_label.setWordWrap(True)
        self.stale_label.setStyleSheet(
            f"background: {C_CRIT}; color: white; font-weight: bold; "
            "border-radius: 4px; padding: 6px 8px;"
        )
        self.mode_label = QLabel("⚠ " + MODE_WARNING)
        self.mode_label.setWordWrap(True)
        self.mode_label.setStyleSheet(
            f"background: {C_WARN_BG}; color: {C_INK}; font-weight: bold; "
            "border-radius: 4px; padding: 6px 8px;"
        )
        self.not_lux_label = QLabel("⚠ " + NOT_LUX_WARNING)
        self.lux_stale_label = QLabel("⚠ " + LUX_STALE_WARNING)
        for label in (self.not_lux_label, self.lux_stale_label):
            label.setWordWrap(True)
            label.setStyleSheet(self.mode_label.styleSheet())
        self.alert_stack = QStackedWidget()
        self._alert_pages = {
            Alert.NONE: QWidget(),
            Alert.NO_DATA: self.stale_label,
            Alert.WRONG_MODE: self.mode_label,
            Alert.NOT_LUX: self.not_lux_label,
            Alert.LUX_STALE: self.lux_stale_label,
        }
        for page in self._alert_pages.values():
            self.alert_stack.addWidget(page)
        self.alert_stack.setFixedHeight(56)
        layout.addWidget(self.alert_stack)
        return card

    def _refresh_alert(self) -> Alert:
        """표시 카드의 경고와 큰 숫자의 색을 지금 상태에 맞춘다."""
        mono = self._clock()
        tracker = self._tracker
        alert = tracker.alert(mono)
        if alert is Alert.NO_DATA:
            self.stale_label.setText(
                f"⚠ 수신 없음 — {int(tracker.idle_seconds(mono))}초 동안 데이터가 없습니다.\n"
                "조도계 전원 · 케이블 · DTR/RTS 설정을 확인하세요."
            )
        elif alert is Alert.LUX_STALE:
            self.lux_stale_label.setText(
                f"⚠ {LUX_STALE_WARNING} — {int(tracker.lux_wait_seconds(mono))}초 동안\n"
                "새 조도값이 없습니다. 흐린 숫자는 지금 값이 아닙니다."
            )
        page = self._alert_pages[alert]
        if self.alert_stack.currentWidget() is not page:
            self.alert_stack.setCurrentWidget(page)

        # 지금 들어오고 있는 값일 때만 진하게 보인다. 나머지는 흐리게 해서 예전 값이
        # 현재 값처럼 보이지 않게 한다.
        live = alert is Alert.NOT_LUX or (alert is Alert.NONE and tracker.sample is not None)
        color = C_INK if live else C_AXIS
        if color != self._value_color:
            self._value_color = color
            self.value_label.setStyleSheet(f"color: {color};")
        return alert

    def _build_record_box(self) -> QWidget:
        box = QGroupBox("기록 (CSV)")
        layout = QVBoxLayout(box)
        row = QHBoxLayout()
        self.btn_record = QPushButton("● 기록 시작")
        self.btn_record.setMinimumHeight(34)
        self.btn_record.clicked.connect(self.toggle_record)
        row.addWidget(self.btn_record, 1)
        self.btn_open_folder = QPushButton("폴더 열기")
        self.btn_open_folder.setMinimumHeight(34)
        self.btn_open_folder.clicked.connect(self._open_save_folder)
        row.addWidget(self.btn_open_folder)
        layout.addLayout(row)
        self.record_info = QLabel("기록 중이 아님")
        self.record_info.setWordWrap(True)
        self.record_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.record_info)
        self.record_warn = QLabel(NOT_RECORDING_WARNING)
        self.record_warn.setStyleSheet(f"color: {C_WARN}; font-weight: bold;")
        self.record_warn.hide()
        layout.addWidget(self.record_warn)
        self.folder_label = QLabel()
        self.folder_label.setStyleSheet(f"color: {C_INK2};")
        layout.addWidget(self.folder_label)
        return box

    def _build_mark_box(self) -> QWidget:
        box = QGroupBox("지점 표시")
        layout = QVBoxLayout(box)
        self.memo_edit = QLineEdit()
        self.memo_edit.setPlaceholderText("지점 메모 (비우면 '지점 1', '지점 2' …)")
        self.memo_edit.returnPressed.connect(self.add_mark)
        layout.addWidget(self.memo_edit)
        self.btn_mark = QPushButton("지점 기록 (Space)")
        self.btn_mark.setMinimumHeight(34)
        self.btn_mark.setToolTip("누른 순간의 조도값을 확정해 지점 파일에 한 행으로 남기고, 그래프에 세로선으로 표시합니다.")
        self.btn_mark.clicked.connect(self.add_mark)
        layout.addWidget(self.btn_mark)
        self.mark_list = QListWidget()
        self.mark_list.setMinimumHeight(60)
        self.mark_list.setWordWrap(True)
        self.mark_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addWidget(self.mark_list, 1)
        return box

    def _build_sd_box(self) -> QWidget:
        box = QGroupBox("SD 카드 기록 비교")
        layout = QVBoxLayout(box)
        row = QHBoxLayout()
        self.btn_sd_load = QPushButton("SD 파일 불러오기…")
        self.btn_sd_load.clicked.connect(self._choose_sd_file)
        row.addWidget(self.btn_sd_load, 1)
        self.btn_sd_clear = QPushButton("지우기")
        self.btn_sd_clear.setEnabled(False)
        self.btn_sd_clear.clicked.connect(self.clear_sd)
        row.addWidget(self.btn_sd_clear)
        layout.addLayout(row)
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("시각 보정"))
        self.sd_offset = QSpinBox()
        self.sd_offset.setRange(-86400, 86400)
        self.sd_offset.setSuffix(" 초")
        self.sd_offset.setToolTip(
            "조도계 시계와 PC 시계가 어긋나 있을 때, SD 기록의 시각에 더할 값입니다."
        )
        self.sd_offset.valueChanged.connect(self._on_sd_offset_changed)
        row2.addWidget(self.sd_offset)
        row2.addStretch(1)
        self.btn_sd_gps = QPushButton("위치 붙여 저장…")
        self.btn_sd_gps.setToolTip(
            "SD 기록의 각 행에, 보정한 시각과 2초 안쪽으로 가장 가까운 GPS 위치를 붙여 CSV로 저장합니다.\n"
            "위치는 이번 실행에서 받은 것과 [경로] 탭에서 불러온 기록 파일의 것을 씁니다."
        )
        self.btn_sd_gps.setEnabled(False)
        self.btn_sd_gps.clicked.connect(self._choose_sd_gps_file)
        row2.addWidget(self.btn_sd_gps)
        layout.addLayout(row2)
        self.sd_nul_check = QCheckBox("빈 문자(NUL)를 소수점으로 해석")
        self.sd_nul_check.setToolTip(
            "SD 파일의 값 가운데에 들어 있는 빈 문자(NUL)를 소수점으로 봅니다.\n"
            "예: 00007 + NUL + 1 → 끔: 71, 켬: 7.1\n"
            "조도계 화면의 값과 대조해 맞는 쪽을 고르세요."
        )
        self.sd_nul_check.toggled.connect(self._on_sd_nul_toggled)
        layout.addWidget(self.sd_nul_check)
        self.sd_info = QLabel("불러온 파일 없음")
        self.sd_info.setWordWrap(True)
        self.sd_info.setStyleSheet(f"color: {C_INK2};")
        layout.addWidget(self.sd_info)
        return box

    def _build_graph_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.addWidget(QLabel("표시 구간"))
        self._range_group = QButtonGroup(self)
        self._range_group.setExclusive(True)
        self._range_buttons: dict[str, QPushButton] = {}
        for key, text, _seconds in RANGES + [(RANGE_SD, "불러온 파일", None)]:
            btn = QPushButton(text)
            btn.setCheckable(True)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.clicked.connect(lambda _checked=False, k=key: self.set_range(k))
            self._range_group.addButton(btn)
            self._range_buttons[key] = btn
            header.addWidget(btn)
        self._range_buttons[RANGE_SD].setEnabled(False)
        self._range_buttons[RANGE_SD].setToolTip("SD 파일을 불러오면 그 기록 구간을 볼 수 있습니다.")
        header.addStretch(1)
        self.stats_label = QLabel()
        self.stats_label.setTextFormat(Qt.TextFormat.RichText)
        header.addWidget(self.stats_label)
        layout.addLayout(header)

        pg.setConfigOptions(antialias=True)
        axis = pg.DateAxisItem(orientation="bottom")
        self.plot = pg.PlotWidget(axisItems={"bottom": axis}, background=C_SURFACE)
        item = self.plot.getPlotItem()
        item.showGrid(x=True, y=True, alpha=0.18)
        item.setMenuEnabled(False)
        item.hideButtons()
        for name in ("left", "bottom"):
            ax = item.getAxis(name)
            ax.setPen(pg.mkPen(C_AXIS))
            ax.setTextPen(pg.mkPen(C_INK2))
            ax.enableAutoSIPrefix(False)
        item.setLabel("left", f"조도 ({LUX_UNIT_NAME})")
        vb = item.getViewBox()
        vb.setMouseEnabled(x=False, y=False)
        vb.enableAutoRange(axis=pg.ViewBox.YAxis)
        vb.setAutoVisible(y=True)
        # 세로축에만 여백을 넉넉히 둔다: 지점 라벨이 곡선 위쪽 빈 공간에 놓인다.
        vb.suggestPadding = lambda axis: 0.14 if axis == pg.ViewBox.YAxis else 0.02

        self._curve = pg.PlotDataItem(pen=pg.mkPen(C_LIVE, width=2))
        self._curve.setZValue(10)
        self.plot.addItem(self._curve)
        self._sd_curve = pg.PlotDataItem(pen=pg.mkPen(C_SD, width=2))
        self._sd_curve.setZValue(5)
        self.plot.addItem(self._sd_curve)

        # 마우스를 올리면 가장 가까운 측정값을 보여 준다.
        self._hover_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen(C_AXIS, width=1))
        self._hover_line.hide()
        self.plot.addItem(self._hover_line, ignoreBounds=True)
        self._hover_dot = pg.ScatterPlotItem(
            size=10, brush=pg.mkBrush(C_LIVE), pen=pg.mkPen(C_SURFACE, width=2)
        )
        self._hover_dot.setZValue(20)
        self.plot.addItem(self._hover_dot, ignoreBounds=True)
        self._mouse_proxy = pg.SignalProxy(
            self.plot.scene().sigMouseMoved, rateLimit=30, slot=self._on_mouse_moved
        )
        layout.addWidget(self.plot, 1)

        self.hover_label = QLabel("그래프에 마우스를 올리면 그 시각의 값을 표시합니다.")
        self.hover_label.setStyleSheet(f"color: {C_INK2};")
        layout.addWidget(self.hover_label)
        self._update_stats(None, None)
        return panel

    def _build_diagnostics_panel(self) -> QWidget:
        box = QGroupBox("진단")
        layout = QVBoxLayout(box)
        header = QHBoxLayout()
        self.count_label = QLabel()
        self.count_label.setTextFormat(Qt.TextFormat.RichText)
        header.addWidget(self.count_label, 1)
        self.raw_capture_check = QCheckBox("원본 바이트 저장")
        self.raw_capture_check.setToolTip(
            "포트에서 받은 바이트를 해석 여부와 관계없이 저장 폴더의 raw_날짜_시각.log 파일에 남깁니다.\n"
            "형식이 예상과 달라 값이 나오지 않을 때 원인을 찾는 자료가 됩니다."
        )
        self.raw_capture_check.setChecked(self.settings.raw_capture)
        self.raw_capture_check.toggled.connect(self._on_raw_capture_toggled)
        header.addWidget(self.raw_capture_check)
        self.raw_check = QCheckBox("원본 프레임(16진수) 표시")
        self.raw_check.setChecked(True)
        header.addWidget(self.raw_check)
        clear = QPushButton("로그 지우기")
        clear.setToolTip("지금 보고 있는 탭의 내용을 지웁니다.")
        clear.clicked.connect(lambda: self.log_tabs.currentWidget().clear())
        header.addWidget(clear)
        layout.addLayout(header)

        interval_row = QHBoxLayout()
        self.interval_label = QLabel()
        self.interval_label.setTextFormat(Qt.TextFormat.RichText)
        self.interval_label.setWordWrap(True)
        self.interval_label.setToolTip(
            "유효 LUX 프레임이 PC에 도착한 간격입니다. 재연결을 넘어서는 간격은 넣지 않습니다.\n"
            "묶음 수신: 한 번에 읽혀 도착 시각이 같은 프레임이 둘 이상이던 횟수. 중앙값·최소·최대에서는 뺍니다.\n"
            "총 경과 시간 ÷ (프레임 수 − 1): 묶음 수신까지 포함한 평균 주기입니다."
        )
        interval_row.addWidget(self.interval_label, 1)
        self.btn_interval_reset = QPushButton("간격 측정 초기화")
        self.btn_interval_reset.setToolTip("LOG를 끈 상태와 켠 상태를 따로 잴 때, 상태를 바꾼 뒤 누르세요.")
        self.btn_interval_reset.clicked.connect(self.reset_intervals)
        interval_row.addWidget(self.btn_interval_reset)
        layout.addLayout(interval_row)

        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(9)
        self.log_view = QPlainTextEdit()  # 프로그램 로그와 조도계 원본 프레임
        self.gps_log_view = QPlainTextEdit()  # GPS 수신기가 보낸 문장
        self.log_tabs = QTabWidget()
        self.log_tabs.setDocumentMode(True)
        self.log_tabs.tabBar().setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for view, title in ((self.log_view, "조도계 · 프로그램"), (self.gps_log_view, "GPS 원본")):
            view.setReadOnly(True)
            view.setMaximumBlockCount(2000)
            view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            view.setFont(mono)
            self.log_tabs.addTab(view, title)
        layout.addWidget(self.log_tabs, 1)
        self._update_counts()
        self._update_intervals()
        return box

    def _restore(self) -> None:
        geometry = self.settings.geometry
        if geometry is not None:
            self.restoreGeometry(geometry)
        self._update_folder_label()
        self.refresh_ports()
        key = self.settings.range_key
        valid = {k for k, _t, _s in RANGES}
        self.set_range(key if key in valid else "5m")

    # ==================================================================== 로그

    def log(self, message: str, kind: str = "info") -> None:
        """로그 창에 한 줄을 남긴다. 어느 스레드에서 불러도 안전하다."""
        self.log_requested.emit(message, kind)

    def log_text(self) -> str:
        return self.log_view.toPlainText()

    def _append_log(self, message: str, kind: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        color, prefix = {
            "info": (C_INK, ""),
            "frame": (C_INK2, ""),
            "warn": (C_WARN, "⚠ "),
            "error": (C_CRIT, "✗ "),
        }.get(kind, (C_INK, ""))
        # 맨 아래를 보고 있을 때만 새 줄을 따라 내려간다 (위로 올려 읽는 중이면 그대로 둔다).
        bar = self.log_view.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 2
        for i, line in enumerate(message.rstrip("\n").split("\n")):
            head = f"{stamp}  {prefix}" if i == 0 else " " * (len(stamp) + 2)
            text = html.escape(head + line).replace(" ", "&nbsp;")
            self.log_view.appendHtml(f'<span style="color:{color}">{text}</span>')
        if follow:
            bar.setValue(bar.maximum())

    def _append_gps_raw(self, text: str) -> None:
        bar = self.gps_log_view.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 2
        self.gps_log_view.appendPlainText(text)
        if follow:
            bar.setValue(bar.maximum())

    def _update_counts(self) -> None:
        bad_color = C_CRIT if self._n_bad else C_INK
        self.count_label.setText(
            f"수신 프레임 <b>{self._n_good:,}</b>"
            f" &nbsp;·&nbsp; 파싱 실패 <b style='color:{bad_color}'>{self._n_bad:,}</b>"
            f" &nbsp;·&nbsp; 잡음 <b>{self._n_noise:,}</b>바이트"
        )

    def _update_intervals(self) -> None:
        self._intervals_changed = False
        st = interval_stats(self._lux_segments)

        def sec(value: float | None) -> str:
            return "—" if value is None else f"{value:.3f}초"

        self.interval_label.setText(
            f"LUX 수신 간격: 중앙값 <b>{sec(st.median)}</b> · 최소 {sec(st.minimum)} · 최대 {sec(st.maximum)}"
            f" · 간격 {st.count:,}개<br>"
            f"묶음 수신 {st.bundles:,}회 · 총 경과 시간 ÷ (프레임 수 − 1) {sec(st.per_frame)}"
        )

    def reset_intervals(self) -> None:
        """수신 간격 측정을 지금부터 새로 시작한다."""
        self._lux_segments = [[]]
        self._update_intervals()
        self.log("LUX 수신 간격 측정을 초기화했습니다.")

    # ==================================================================== 연결

    def refresh_ports(self, announce: bool = False) -> None:
        combo = self.port_combo
        if self._simulate:
            combo.clear()
            combo.addItem("시뮬레이터 (가상 조도계)", SIM_PORT)
            combo.setEnabled(False)
            self.btn_refresh.setEnabled(False)
            return
        try:
            ports = list_ports()
        except Exception as exc:
            self.log(f"포트 검색 실패: {exc}", "error")
            ports = []

        wanted = combo.currentData() or self.settings.port
        combo.blockSignals(True)
        combo.clear()
        for p in ports:
            combo.addItem(p.label, p.device)
        if not ports:
            combo.addItem("(검색된 COM 포트 없음)", None)
        index = combo.findData(wanted) if wanted else -1
        if index < 0:
            # GPS 포트로 정해 둔 것과 u-blox 장치는 조도계 포트로 자동 선택하지 않는다.
            gps = self.settings.gps_port
            index = next((i for i, p in enumerate(ports) if p.is_ftdi and p.device != gps), -1)
            if index < 0:
                index = next((i for i, p in enumerate(ports) if not p.is_ublox and p.device != gps), 0)
        combo.setCurrentIndex(index)
        combo.blockSignals(False)
        self._known_ports = tuple(p.device for p in ports)

        if announce:
            if ports:
                ftdi = sum(1 for p in ports if p.is_ftdi)
                self.log(f"포트 검색: {len(ports)}개 (FTDI {ftdi}개) — " + ", ".join(p.device for p in ports))
            else:
                self.log("포트 검색: COM 포트를 찾지 못했습니다. USB 케이블과 드라이버를 확인하세요.", "warn")

    def _auto_refresh_ports(self) -> None:
        """연결하지 않은 동안 포트 목록이 바뀌면 자동으로 갱신한다."""
        if self._thread is not None or self.port_combo.view().isVisible():
            return
        try:
            current = tuple(p.device for p in list_ports())
        except Exception:
            return
        if current != self._known_ports:
            self.refresh_ports()
            self.log("포트 목록이 바뀌었습니다: " + (", ".join(current) or "없음"))

    def _toggle_connection(self) -> None:
        if self._thread is None:
            self.connect_device()
        else:
            self.disconnect_device()

    def connect_device(self) -> None:
        if self._thread is not None or self._closed:
            return
        if self._source_factory is not None:
            source = self._source_factory()
        elif self._simulate:
            source = SimSource(interval=self._sim_interval, noise=self._sim_noise)
        else:
            device = self.port_combo.currentData()
            if not device:
                QMessageBox.warning(
                    self, "연결", "연결할 COM 포트가 없습니다.\nUSB 케이블을 꽂고 [새로고침]을 누르세요."
                )
                return
            if device == self.settings.gps_port:
                QMessageBox.warning(
                    self, "연결",
                    f"{device}은(는) GPS 포트로 정해져 있습니다.\n"
                    "조도계 포트를 다르게 고르거나 [설정]에서 GPS 포트를 바꾸세요.",
                )
                return
            self.settings.port = device
            source = SerialSource(device, dtr=self.settings.dtr, rts=self.settings.rts)

        thread = ReaderThread(
            source,
            auto_reconnect=self.settings.auto_reconnect,
            retry_delay=self._retry_delay,
            parent=self,
            mono=self._clock,
        )
        thread.events_ready.connect(self._on_events)
        thread.state_changed.connect(self._on_state)
        thread.raw_failed.connect(self._on_raw_failed)
        self._thread = thread
        self._last_d14 = EXPECTED_D14
        self._seen_channels.clear()
        self._seen_lower_units.clear()
        self._auto_record_pending = True
        self.btn_connect.setText("해제")
        self.port_combo.setEnabled(False)
        self.btn_refresh.setEnabled(False)
        # 첫 바이트부터 남도록, 스레드를 시작하기 전에 원본 바이트 파일을 연다.
        if self.raw_capture_check.isChecked():
            self._start_raw_capture()
        thread.start()
        self.gps_panel.connect_gps()  # GPS를 쓰도록 설정되어 있을 때만, 아직 연결 전이면 함께 연결한다

    def disconnect_device(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._thread = None
        thread.request_stop()
        if not thread.wait(3000):
            # 포트 열기가 오래 걸리는 경우. 스레드가 끝날 때까지 객체를 잡아 둔다.
            self._old_threads.append(thread)
            self.log("수신 스레드가 아직 끝나지 않았습니다. 잠시 후 정리됩니다.", "warn")
        self._drain_reader_events()
        thread.set_raw_sink(None)
        self._stop_raw_capture()
        self._set_disconnected_ui("연결 안 됨")
        self.log("연결을 해제했습니다.")
        self._stop_auto_record()

    def _drain_reader_events(self) -> None:
        """수신 스레드가 이미 보냈지만 아직 처리하지 않은 프레임을 마저 처리한다.

        기록을 닫기 전에 불러야 마지막 수신분이 원본 바이트 로그에만 있고 CSV에는 없는 일이 없다.
        """
        # 조도 프레임에 붙일 위치가 먼저 반영되어 있도록 GPS 쪽부터 처리한다.
        for receiver in (self.gps_panel, self):
            QCoreApplication.sendPostedEvents(receiver, QEvent.Type.MetaCall.value)

    def _stop_auto_record(self) -> None:
        """자동 기록이 켜져 있으면, 연결이 끝날 때 기록도 정지한다."""
        if self.settings.auto_record and self._recorder is not None:
            self.stop_record()

    def _set_disconnected_ui(self, status: str, color: str = C_INK2) -> None:
        self._link_up = False
        self._tracker.on_link_lost()
        self._auto_record_pending = False
        self.btn_connect.setText("연결")
        if not self._simulate:
            self.port_combo.setEnabled(True)
            self.btn_refresh.setEnabled(True)
        self._refresh_alert()
        self.record_warn.hide()
        self._set_status(color, status)

    def _connected_detail(self) -> str:
        name = self._thread.source_name if self._thread is not None else ""
        if self._simulate:
            return f"{name} (가상 프레임, {self._sim_interval:g}초 간격)"
        return (
            f"{name} · 9600 8N1 · DTR {on_off(self.settings.dtr)}"
            f" · RTS {on_off(self.settings.rts)}"
        )

    # ------------------------------------------------------------ 원본 바이트 저장

    def _start_raw_capture(self) -> None:
        """원본 바이트 파일을 새로 만들고 수신 스레드에 연결한다."""
        if self._raw is not None or self._thread is None:
            return
        capture = RawCapture(
            unique_path(self.settings.save_dir, datetime.now(), stem="raw", suffix=".log",
                        prefix=self._file_prefix)
        )
        try:
            capture.open()
        except OSError as exc:
            self.log(f"원본 바이트 파일을 만들 수 없습니다 (수신은 계속합니다): {exc}", "error")
            return
        self._raw = capture
        self._thread.set_raw_sink(capture)
        self.log(f"원본 바이트 저장 시작: {capture.path}")

    def _stop_raw_capture(self) -> None:
        capture, self._raw = self._raw, None
        if capture is None:
            return
        if self._thread is not None:
            self._thread.set_raw_sink(None)
        try:
            capture.close()
        except OSError as exc:
            self.log(f"원본 바이트 파일을 닫는 중 오류: {exc}", "error")
        self.log(f"원본 바이트 저장 종료: {capture.bytes_written:,}바이트 → {capture.path}")

    def _on_raw_capture_toggled(self, checked: bool) -> None:
        self.settings.raw_capture = checked
        if checked:
            self._start_raw_capture()
        else:
            self._stop_raw_capture()

    def _on_raw_failed(self, message: str) -> None:
        """원본 바이트 쓰기 오류: 캡처만 끄고 수신은 계속한다. 저장된 설정은 바꾸지 않는다."""
        self.log(f"원본 바이트 저장 오류 — 저장만 끄고 수신은 계속합니다: {message}", "error")
        self._stop_raw_capture()
        self.raw_capture_check.blockSignals(True)
        self.raw_capture_check.setChecked(False)
        self.raw_capture_check.blockSignals(False)

    @property
    def raw_path(self) -> Path | None:
        return self._raw.path if self._raw is not None else None

    def _set_status(self, color: str, text: str) -> None:
        self.status_label.setText(
            f'<span style="color:{color}">●</span> {html.escape(text)}'
        )
        self.status_label.setToolTip(text)

    def _on_state(self, state: str, message: str) -> None:
        if self._thread is None:
            return  # 이미 사용자가 해제했다
        name = self._thread.source_name
        if state == LinkState.CONNECTING.value:
            self._set_status(C_INK2, f"연결 중… ({name})")
        elif state == LinkState.CONNECTED.value:
            self._link_up = True
            self._tracker.on_connected(self._clock())
            self._lux_segments.append([])  # 재연결을 넘어서는 간격은 재지 않는다
            self._refresh_alert()
            detail = self._connected_detail()
            self._set_status(C_GOOD, f"연결됨: {detail}")
            self.log(f"연결됨: {detail}")
            # 사용자가 [연결]을 누른 뒤 처음 열렸을 때만 자동으로 기록을 시작한다.
            # (케이블이 빠졌다 다시 붙은 재연결에서는 기록 상태를 건드리지 않는다.)
            if self._auto_record_pending:
                self._auto_record_pending = False
                if self.settings.auto_record and self._recorder is None:
                    self.start_record(auto=True)
        elif state == LinkState.RETRYING.value:
            self._link_up = False
            self._tracker.on_link_lost()
            self._refresh_alert()
            self._set_status(C_WARN, f"재연결 시도 중… ({name}) {message}")
            self.log(f"{message} — {self._retry_delay:g}초 뒤 다시 시도합니다.", "warn")
        elif state == LinkState.FAILED.value:
            thread, self._thread = self._thread, None
            thread.wait(1000)
            thread.set_raw_sink(None)
            self._stop_raw_capture()
            self._set_disconnected_ui(f"연결 실패: {message}", C_CRIT)
            self.log(f"연결 실패: {message}", "error")
            self._stop_auto_record()

    # ============================================================== 프레임 처리

    def _on_events(self, batch: list[Stamped]) -> None:
        new_points = False
        for stamped in batch:
            event = stamped.event
            self._n_bytes += len(event.raw)
            if isinstance(event, Reading):
                self._n_good += 1
                new_points |= self._handle_reading(stamped, event)
            elif isinstance(event, BadFrame):
                self._n_bad += 1
                self.log(f"파싱 실패: {event.reason}  |  {hex_dump(event.raw)}", "error")
            elif isinstance(event, Noise):
                self._n_noise += len(event.raw)
                shown = hex_dump(event.raw[:32]) + (" …" if len(event.raw) > 32 else "")
                self.log(f"잡음 {len(event.raw)}바이트 버림  |  {shown}", "warn")
        self._update_counts()
        self._refresh_alert()
        if new_points:
            self._refresh_curve()

    def _handle_reading(self, stamped: Stamped, r: Reading) -> bool:
        """정상 프레임 하나를 화면과 기록에 반영한다. 그래프에 점이 늘었으면 True."""
        when = stamped.time
        previous = self._tracker.upper_kind
        kind = self._tracker.on_reading(r, stamped.mono, when)
        if self.raw_check.isChecked():
            name = {
                FrameKind.LOWER_TEMP: "온도",
                FrameKind.LOWER_OTHER: "하단",
                FrameKind.OTHER_CHANNEL: f"D13={r.channel}",
            }.get(kind, "조도" if kind is FrameKind.LUX else "상단")
            self.log(f"{hex_dump(r.raw)}  →  {name} {r.text} {r.unit}", "frame")
        self._check_d14(r)

        if kind is FrameKind.LOWER_TEMP:
            self.sub_label.setText(f"온도: {r.text} {r.unit}   ({when:%H:%M:%S})")
            return False
        if kind is FrameKind.LOWER_OTHER:
            if r.unit_code not in self._seen_lower_units:
                self._seen_lower_units.add(r.unit_code)
                self.log(
                    f"하단 표시값의 단위가 온도가 아닙니다: 단위 코드 {r.unit_code} ({r.unit}), 값 {r.text}. "
                    "온도 줄에 표시하지 않습니다 (같은 단위 코드는 다시 알리지 않음).  |  "
                    f"{hex_dump(r.raw)}",
                    "warn",
                )
            return False
        if kind is FrameKind.OTHER_CHANNEL:
            # 상단('1')도 하단('2')도 아닌 프레임: 화면에는 쓰지 않는다. 처음 한 번만 알린다.
            if r.channel not in self._seen_channels:
                self._seen_channels.add(r.channel)
                self.log(
                    f"D13(표시 구분)이 '1'도 '2'도 아닌 프레임을 받았습니다: D13={r.channel!r}, "
                    f"값 {r.text} {r.unit}. 화면과 기록에는 쓰지 않습니다 (같은 D13 값은 다시 알리지 않음).  |  "
                    f"{hex_dump(r.raw)}",
                    "warn",
                )
            return False

        self.last_label.setText(f"마지막 수신: {when:%H:%M:%S}")
        if kind is FrameKind.UPPER_TEMP:
            # 상단 표시값에 온도 단위가 실려 왔다: 조도계가 조도 모드가 아니다.
            # 이 값은 조도 그래프·통계·CSV에 넣지 않고 온도 줄에만 보인다.
            if previous is not FrameKind.UPPER_TEMP:
                self.log(
                    f"상단 표시값의 단위가 온도({r.unit})입니다. {MODE_WARNING} "
                    "이 값은 그래프·통계·CSV에 넣지 않습니다.",
                    "warn",
                )
            # 앞서 받은 조도값이 지금 값처럼 보이지 않도록 큰 숫자는 비운다.
            self.value_label.setText("—")
            self.unit_label.setText("")
            self.sub_label.setText(f"온도: {r.text} {r.unit}   ({when:%H:%M:%S}, 상단 표시값)")
            return False
        if previous is FrameKind.UPPER_TEMP:
            self.log("상단 표시값이 온도에서 벗어났습니다" + (" (조도 모드)." if kind is FrameKind.LUX else "."))

        if r.unit != self._unit:
            if self._unit:
                self.log(f"단위가 바뀌었습니다: {self._unit} → {r.unit}", "warn")
            if kind is FrameKind.UPPER_OTHER:
                known = "" if r.unit_known else f"모르는 단위 코드 {r.unit_code}입니다. "
                self.log(
                    f"{NOT_LUX_WARNING}: {known}'{r.unit}' 값은 화면과 연속 CSV에 원래 단위로 남기고, "
                    "그래프·통계·지점에는 쓰지 않습니다.",
                    "warn",
                )
                self.not_lux_label.setText(
                    f"⚠ {NOT_LUX_WARNING} ({r.unit})\n그래프·통계·지점에는 LUX 값만 씁니다."
                )
            self._unit = r.unit

        # 상단 값(LUX와 타 단위)은 원래 단위 그대로 보여 주고 연속 CSV에 남긴다.
        self.value_label.setText(with_commas(r.text))
        self.unit_label.setText(r.unit)
        fix = self.gps_panel.fix_at(stamped.mono)  # 이 프레임을 받은 순간에 가장 최근이던 GPS 값
        if self._recorder is not None:
            try:
                self._recorder.write_reading(when, r.text, r.unit, hex_dump(r.raw), fix)
            except OSError as exc:
                self._stop_record_on_error(exc)
        if kind is not FrameKind.LUX:
            return False

        # 여기부터는 유효 LUX만: 그래프, 통계, 수신 간격.
        self._decimals = r.decimals
        self._series.append(when.timestamp(), r.value)
        if self.gps_panel.enabled:
            self.route_view.add_live(when.timestamp(), r.value, fix)
        self._lux_segments[-1].append(stamped.mono)
        self._intervals_changed = True
        return True

    def _check_d14(self, r: Reading) -> None:
        """D14가 문서('4')와 달라도 해석은 계속한다. 값이 바뀔 때만 한 번 알린다."""
        if r.d14 == self._last_d14:
            return
        if r.d14 != EXPECTED_D14:
            self.log(
                f"D14가 문서와 다릅니다: {r.d14!r} (0x{ord(r.d14):02X}, 문서상 '4'). "
                "나머지 자리가 올바르므로 해석은 계속합니다. 이 값이 바뀌기 전에는 다시 알리지 않습니다.",
                "warn",
            )
        else:
            self.log("D14가 문서와 같은 '4'로 돌아왔습니다.")
        self._last_d14 = r.d14

    def _refresh_curve(self) -> None:
        self._curve.setData(self._series.times.copy(), self._series.values.copy())

    # ================================================================ 주기 갱신

    def _on_tick(self) -> None:
        now = time.time()

        # 경고와 숫자 색. 판정 규칙은 validity 모듈에 있다.
        alert = self._refresh_alert()
        receiving = self._tracker.last_frame_mono is not None and alert is not Alert.NO_DATA
        if self._intervals_changed:
            self._update_intervals()

        self.gps_panel.refresh()
        self.route_view.refresh()

        # 값이 들어오는데 기록하고 있지 않으면 기록 상자에 알린다.
        self.record_warn.setVisible(receiving and self._recorder is None)

        # 그래프 구간과 통계
        seconds = self._range_seconds()
        if seconds is not None:
            self.plot.setXRange(now - seconds, now, padding=0)
            self._update_stats(now - seconds, now)
        elif self._range_key == RANGE_SD and self._sd_bounds() is not None:
            t0, t1 = self._sd_bounds()
            self._update_stats(t0, t1)
        else:
            self._update_stats(None, None)

        # 기록 상태
        if self._recorder is not None:
            self.record_info.setText(
                f"<b style='color:{C_CRIT}'>●</b> 기록 중 — {self._record_counts(self._recorder)}<br>"
                f"{html.escape(self._recorder.path.name)}"
            )

        # 끝난 예전 스레드 정리
        self._old_threads = [t for t in self._old_threads if t.isRunning()]

    # ==================================================================== 그래프

    def _range_seconds(self) -> float | None:
        for key, _text, seconds in RANGES:
            if key == self._range_key:
                return seconds
        return None

    def set_range(self, key: str) -> None:
        """표시 구간을 바꾼다: "1m", "5m", "30m", "all", "sd"."""
        if key == RANGE_SD and self._sd is None:
            key = "all"
        self._range_key = key
        self._range_buttons[key].setChecked(True)
        vb = self.plot.getPlotItem().getViewBox()
        seconds = self._range_seconds()
        if seconds is not None:
            vb.setMouseEnabled(x=False, y=False)
            vb.disableAutoRange(axis=pg.ViewBox.XAxis)
            now = time.time()
            self.plot.setXRange(now - seconds, now, padding=0)
        elif key == RANGE_SD:
            vb.setMouseEnabled(x=True, y=False)
            vb.disableAutoRange(axis=pg.ViewBox.XAxis)
            t0, t1 = self._sd_bounds()
            self.plot.setXRange(t0, max(t1, t0 + 1), padding=0.02)
        else:
            vb.setMouseEnabled(x=True, y=False)
            vb.enableAutoRange(axis=pg.ViewBox.XAxis)
        vb.enableAutoRange(axis=pg.ViewBox.YAxis)
        if key != RANGE_SD:
            self.settings.range_key = key

    def _update_stats(self, t_from: float | None, t_to: float | None) -> None:
        stats = self._series.stats(t_from, t_to)
        if stats is None:
            self.stats_label.setText(f"<span style='color:{C_INK2}'>최소 — · 최대 — · 평균 —</span>")
            return
        d = self._decimals
        self.stats_label.setText(
            f"최소 <b>{fmt_num(stats.minimum, d)}</b> &nbsp;·&nbsp; "
            f"최대 <b>{fmt_num(stats.maximum, d)}</b> &nbsp;·&nbsp; "
            f"평균 <b>{fmt_num(stats.mean, d + 1)}</b> {LUX_UNIT_NAME} "
            f"<span style='color:{C_INK2}'>({stats.count:,}개)</span>"
        )

    def _on_mouse_moved(self, args) -> None:
        pos = args[0]
        item = self.plot.getPlotItem()
        times = self._series.times
        if not item.sceneBoundingRect().contains(pos) or len(times) == 0:
            self._hover_line.hide()
            self._hover_dot.setData([], [])
            return
        x = item.getViewBox().mapSceneToView(pos).x()
        i = int(np.clip(np.searchsorted(times, x), 0, len(times) - 1))
        if i > 0 and abs(times[i - 1] - x) <= abs(times[i] - x):
            i -= 1
        t, v = float(times[i]), float(self._series.values[i])
        self._hover_line.setPos(t)
        self._hover_line.show()
        self._hover_dot.setData([t], [v])
        text = f"{datetime.fromtimestamp(t):%Y-%m-%d %H:%M:%S}   실시간 {fmt_num(v, self._decimals)} {LUX_UNIT_NAME}"
        sd = self._sd_arrays()
        if sd is not None:
            st, sv = sd
            j = int(np.clip(np.searchsorted(st, t), 0, len(st) - 1))
            if j > 0 and abs(st[j - 1] - t) <= abs(st[j] - t):
                j -= 1
            if abs(st[j] - t) <= 5:
                text += f"   ·   SD 카드 {fmt_num(float(sv[j]), self._sd_decimals)} {LUX_UNIT_NAME}"
        self.hover_label.setText(text)

    # ====================================================================== 기록

    def _update_folder_label(self) -> None:
        folder = self.settings.save_dir
        metrics = self.folder_label.fontMetrics()
        self.folder_label.setText(
            metrics.elidedText(f"저장 폴더: {folder}", Qt.TextElideMode.ElideMiddle, 340)
        )
        self.folder_label.setToolTip(folder)

    def toggle_record(self) -> None:
        if self._recorder is None:
            self.start_record()
        else:
            self.stop_record()

    def start_record(self, auto: bool = False) -> None:
        """CSV 기록을 시작한다. auto=True는 연결되면서 자동으로 시작한 경우."""
        if self._recorder is not None:
            return
        now = datetime.now()
        try:
            recorder = CsvRecorder(
                unique_record_path(self.settings.save_dir, now, prefix=self._file_prefix),
                gps=self.gps_panel.enabled,
            )
            recorder.open()
        except OSError as exc:
            self.log(f"기록 파일을 만들 수 없습니다: {exc}", "error")
            self.record_info.setText(f"<b style='color:{C_CRIT}'>✗ 기록 파일을 만들 수 없음</b>")
            if not auto:
                # 자동 시작일 때는 창을 띄워 수신을 멈추게 하지 않는다. 기록 상자의 경고로 알린다.
                QMessageBox.warning(
                    self, "기록", f"기록 파일을 만들 수 없습니다.\n{exc}\n\n[설정]에서 저장 폴더를 확인하세요."
                )
            return
        self._recorder = recorder
        self._point_errors = 0
        self._points = PointRecorder(points_path(recorder.path), gps=recorder.gps)
        try:
            self._points.open()
        except OSError as exc:
            # 연속 기록은 계속한다. 지점을 누를 때 파일 만들기를 다시 시도한다.
            self.log(f"{POINT_SAVE_FAILED}: 지점 파일을 만들 수 없습니다 (연속 기록은 계속합니다): {exc}", "error")
        self.btn_record.setText("■ 기록 정지")
        self.record_warn.hide()
        self.log(f"기록 시작{' (연결되어 자동으로)' if auto else ''}: {recorder.path}"
                 + (" — GPS 위치 열 포함" if recorder.gps else ""))
        if self._points.is_open:
            self.log(f"지점 파일: {self._points.path}")

    def _record_counts(self, recorder: CsvRecorder) -> str:
        """"조도 N건 · 지점 M건". LUX가 아닌 값이 섞였거나 지점 저장에 실패했으면 그것도 알린다."""
        text = f"조도 {recorder.lux_rows:,}건 · 지점 {recorder.mark_rows:,}건"
        if recorder.other_rows:
            text += f" · 타 단위 {recorder.other_rows:,}건"
        if self._point_errors:
            text += f" · {POINT_SAVE_FAILED} {self._point_errors:,}건"
        return text

    def _close_points(self) -> None:
        points, self._points = self._points, None
        if points is not None:
            try:
                points.close()
            except OSError as exc:
                self.log(f"지점 파일을 닫는 중 오류: {exc}", "error")

    def stop_record(self) -> None:
        recorder = self._recorder
        if recorder is None:
            return
        self._recorder = None
        self._close_points()
        try:
            recorder.close()
        except OSError as exc:
            self.log(f"기록 파일을 닫는 중 오류: {exc}", "error")
        self.btn_record.setText("● 기록 시작")
        counts = self._record_counts(recorder)
        self.record_info.setText(f"기록 정지 — {counts}<br>{html.escape(recorder.path.name)}")
        self.log(f"기록 정지: {counts} → {recorder.path}")

    def _stop_record_on_error(self, exc: Exception) -> None:
        recorder, self._recorder = self._recorder, None
        self._close_points()
        self.btn_record.setText("● 기록 시작")
        self.record_info.setText(f"<b style='color:{C_CRIT}'>✗ 기록 오류로 정지</b>")
        self.log(f"CSV 쓰기 오류로 기록을 정지했습니다: {exc}", "error")
        if recorder is not None:
            try:
                recorder.close()
            except OSError:
                pass

    @property
    def record_path(self) -> Path | None:
        return self._recorder.path if self._recorder is not None else None

    @property
    def points_file_path(self) -> Path | None:
        return self._points.path if self._points is not None else None

    def _open_save_folder(self) -> None:
        folder = Path(self.settings.save_dir)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log(f"저장 폴더를 만들 수 없습니다: {exc}", "error")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    # ================================================================= 지점 표시

    def add_mark(self) -> None:
        """누른 순간의 유효 LUX를 확정해 지점으로 남긴다. 이후에 들어온 값으로 바뀌지 않는다."""
        now = datetime.now()
        result = self._tracker.point(self._clock())
        memo = self.memo_edit.text().strip() or f"지점 {self._mark_no}"
        self._mark_no += 1

        line = pg.InfiniteLine(
            pos=now.timestamp(),
            angle=90,
            movable=False,
            pen=pg.mkPen(C_INK2, width=1, style=Qt.PenStyle.DashLine),
            label=memo,
            labelOpts={
                "position": 0.96,
                "color": C_INK,
                "fill": pg.mkBrush(255, 255, 255, 220),
                "movable": False,
            },
        )
        line.setZValue(1)  # 측정 곡선보다 아래: 라벨이 곡선을 가리지 않게 한다
        self.plot.addItem(line, ignoreBounds=True)
        self._marks.append((now, memo, line))

        if result.sample is not None:
            shown = f"{with_commas(result.sample.text)} {result.sample.unit}"
        else:
            shown = result.status
        note = self._save_point(memo, now, result)
        text = f"{now:%H:%M:%S}   {memo}   {shown}" + (f"   — {note}" if note else "")
        entry = QListWidgetItem(text)
        entry.setToolTip(text)
        if note or not result.ok:
            entry.setForeground(QColor(C_CRIT if note == POINT_SAVE_FAILED else C_WARN))
        self.mark_list.insertItem(0, entry)
        self.log(f"지점 기록: {memo} — {shown}" + (f" ({note})" if note else ""),
                 "warn" if note or not result.ok else "info")

        self.memo_edit.clear()
        self.memo_edit.clearFocus()
        (self.route_view if self.route_view.isVisible() else self.plot).setFocus()

    def _save_point(self, memo: str, now: datetime, result: PointResult) -> str:
        """지점 하나를 두 파일에 한 행씩 쓴다. 저장하지 못했으면 목록에 붙일 말을 돌려준다."""
        if self._recorder is None or self._points is None:
            return NOT_SAVED
        note = ""
        try:
            if not self._points.is_open:
                self._points.open()
                self.log(f"지점 파일: {self._points.path}")
            # 확정한 표본을 받은 순간의 위치. 연속 CSV의 같은 행과 같은 값이다.
            fix = self.gps_panel.fix_at(result.sample.mono) if result.sample is not None else None
            self._points.write_point(memo, now, result, fix)
        except OSError as exc:
            note = POINT_SAVE_FAILED
            self._point_errors += 1
            self.log(f"{POINT_SAVE_FAILED} (연속 기록은 계속합니다): {memo} — {exc}", "error")
        try:
            self._recorder.write_mark(now, memo)
        except OSError as exc:
            self._stop_record_on_error(exc)
        return note

    @property
    def marks(self) -> list[tuple[datetime, str]]:
        return [(t, m) for t, m, _line in self._marks]

    # =================================================================== SD 카드

    def _choose_sd_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "SD 카드 기록 파일 열기",
            self.settings.sd_dir,
            "SD 카드 기록 (*.xls *.XLS *.txt);;모든 파일 (*)",
        )
        if path:
            self.settings.sd_dir = str(Path(path).parent)
            self.load_sd_path(path)

    def load_sd_path(self, path: str | Path) -> bool:
        """SD 카드 기록 파일을 불러와 그래프에 겹친다."""
        path = Path(path)
        try:
            sd = load_sd_file(path)
        except OSError as exc:
            self.log(f"SD 파일을 읽을 수 없습니다: {exc}", "error")
            QMessageBox.warning(self, "SD 파일", f"파일을 읽을 수 없습니다.\n{exc}")
            return False
        for note in sd.skipped[:10]:
            self.log(f"SD 파일 {note}", "warn")
        if len(sd.skipped) > 10:
            self.log(f"SD 파일: 그 밖에 {len(sd.skipped) - 10}행을 건너뛰었습니다.", "warn")
        if not sd.records:
            self.log(f"SD 파일에서 해석할 수 있는 행을 찾지 못했습니다: {path.name}", "error")
            QMessageBox.warning(
                self, "SD 파일",
                "해석할 수 있는 행이 없습니다.\n조도계 SD 카드의 기록 파일(LXC01001.XLS 등)이 맞는지 확인하세요.",
            )
            return False

        if sd.excluded_rows:
            self.log(
                f"SD 파일에서 LUX가 아닌 {sd.excluded_rows:,}행을 제외했습니다 ({self._excluded_units(sd)}). "
                "곡선·통계·마우스 표시에는 LUX 행만 씁니다.",
                "warn",
            )
        if not sd.lux_records:
            self.log(f"SD 파일에 LUX 행이 하나도 없습니다: {path.name}", "error")
            if self._sd is None:
                self.sd_info.setText(
                    f"{path.name} — LUX 행이 하나도 없음 (제외 {sd.excluded_rows:,}행: {self._excluded_units(sd)})"
                )
            QMessageBox.warning(
                self, "SD 파일",
                f"LUX 행이 하나도 없어 그래프에 겹칠 수 없습니다.\n"
                f"제외 {sd.excluded_rows:,}행: {self._excluded_units(sd)}",
            )
            return False

        self._sd = sd
        self._sd_name = path.name
        self.btn_sd_clear.setEnabled(True)
        self._range_buttons[RANGE_SD].setEnabled(True)
        self._rebuild_sd_arrays()
        self._refresh_sd_curve()
        self._show_legend(True)
        self.btn_sd_gps.setEnabled(True)
        self._match_sd()
        self.log(
            f"SD 파일 불러옴: {path.name} — LUX {len(sd.lux_records):,}행, "
            f"{sd.start:%Y-%m-%d %H:%M:%S} ~ {sd.end:%Y-%m-%d %H:%M:%S}"
        )
        self._log_sd_raw_values(sd)

        # 실시간 기록과 시간이 겹치면 전체 구간, 아니면 파일 구간을 보여 준다.
        t0, t1 = self._sd_bounds()
        live = self._series.times
        overlaps = len(live) > 0 and live[0] <= t1 and live[-1] >= t0
        self.set_range("all" if overlaps else RANGE_SD)
        if not overlaps:
            self.log(
                "불러온 기록이 실시간 기록과 시간이 겹치지 않아 [불러온 파일] 구간으로 전환했습니다. "
                "시계 차이는 '시각 보정'으로 맞출 수 있습니다."
            )
        return True

    @staticmethod
    def _excluded_units(sd: SdLog) -> str:
        return ", ".join(f"{unit or '단위 없음'} {n:,}행" for unit, n in sd.excluded_units.items())

    def _log_sd_raw_values(self, sd: SdLog) -> None:
        """Value 열이 실제로 어떻게 들어 있는지 눈으로 대조할 수 있게 로그에 남긴다."""
        nul_on = self.sd_nul_check.isChecked()
        for i, r in enumerate(sd.records[:3], start=1):
            self.log(
                f"SD 값 원본 {i}행: {hex_dump(r.raw_value)}  →  기본 해석 {r.value:g}"
                f" / NUL을 소수점으로 {r.value_as(True):g}"
            )
        total = len(sd.records)
        if sd.nul_rows:
            where = ", ".join(f"{pos}번째 자리 {n:,}행" for pos, n in sd.nul_positions.items())
            self.log(
                f"SD 값에 빈 문자(NUL)가 든 행: {sd.nul_rows:,}/{total:,}행 — 위치: {where}. "
                f"지금 해석: {'NUL을 소수점으로' if nul_on else 'NUL 제거(기본)'}. "
                "조도계 화면의 값과 다르면 SD 상자의 'NUL을 소수점으로 해석'을 바꿔 보세요.",
                "warn",
            )
        else:
            self.log(f"SD 값에 빈 문자(NUL)가 든 행: 0/{total:,}행")

    def _update_sd_info(self) -> None:
        sd = self._sd
        if sd is None or self._sd_v is None or len(self._sd_v) == 0:
            return
        values = self._sd_v
        d = self._sd_decimals
        matched = sum(m is not None for m in self._sd_matches)
        self.sd_info.setText(
            f"{self._sd_name} — LUX {len(sd.lux_records):,}행"
            + (f" (위치 결합 {matched:,}행)" if matched or self._has_positions() else "")
            + (f"\nLUX 아님 제외 {sd.excluded_rows:,}행 ({self._excluded_units(sd)})" if sd.excluded_rows else "")
            + (f" (건너뜀 {len(sd.skipped)}행)" if sd.skipped else "")
            + f"\n{sd.start:%Y-%m-%d %H:%M:%S} ~ {sd.end:%H:%M:%S}"
            f"\n최소 {fmt_num(float(values.min()), d)} · 최대 {fmt_num(float(values.max()), d)}"
            f" · 평균 {fmt_num(float(values.mean()), d + 1)} {LUX_UNIT_NAME}"
        )

    def _rebuild_sd_arrays(self) -> None:
        """SD 기록을 정렬된 numpy 배열로 한 번 만들어 둔다 (불러올 때, 해석 방식을 바꿀 때만)."""
        if self._sd is None or not self._sd.lux_records:
            self._sd_t0 = self._sd_t = self._sd_v = None
            self._sd_decimals = 0
            return
        self._sd_t0, self._sd_v = self._sd.arrays(self.sd_nul_check.isChecked())
        self._sd_t = self._sd_t0 + float(self.sd_offset.value())
        self._sd_decimals = decimals_needed(self._sd_v)

    def _on_sd_offset_changed(self, _value: int = 0) -> None:
        # 다시 정렬하지 않는다: 보관해 둔 시각 배열에 보정값만 더한다.
        if self._sd_t0 is not None:
            self._sd_t = self._sd_t0 + float(self.sd_offset.value())
            self._match_sd()
        self._refresh_sd_curve()

    def _on_sd_nul_toggled(self, checked: bool) -> None:
        if self._sd is None:
            return
        self._rebuild_sd_arrays()
        self._refresh_sd_curve()
        self._match_sd()
        self.log(
            "SD 값 해석을 바꿨습니다: "
            + ("빈 문자(NUL)를 소수점으로 봅니다." if checked else "빈 문자(NUL)를 지웁니다 (기본).")
        )

    def clear_sd(self) -> None:
        self._sd = None
        self._sd_name = ""
        self._sd_t0 = self._sd_t = self._sd_v = None
        self._sd_decimals = 0
        self._sd_matches = []
        self.btn_sd_gps.setEnabled(False)
        self.route_view.set_track(SD, LuxTrack())
        self._sd_curve.setData([], [])
        self._show_legend(False)
        self.btn_sd_clear.setEnabled(False)
        self._range_buttons[RANGE_SD].setEnabled(False)
        self.sd_info.setText("불러온 파일 없음")
        if self._range_key == RANGE_SD:
            self.set_range("all")
        self.log("SD 카드 기록을 그래프에서 지웠습니다.")

    # ------------------------------------------------- SD 기록에 GPS 위치 붙이기

    def _has_positions(self) -> bool:
        return len(self.gps_panel.positions) > 0 or self._record_file is not None

    def _match_sd(self) -> None:
        """SD의 LUX 행마다 보정한 시각과 가장 가까운 위치를 찾는다."""
        arrays = self._sd_arrays()
        if arrays is None:
            return
        sources = [self.gps_panel.positions]
        if self._record_file is not None:
            sources.append(self._record_file.positions)
        times, values = arrays
        self._sd_matches = match_positions(times, sources)
        track = LuxTrack()
        for t, value, match in zip(times.tolist(), values.tolist(), self._sd_matches):
            track.add(t, value, match[0] if match is not None else None)
        self.route_view.set_track(SD, track)
        self._update_sd_info()

    def _choose_sd_gps_file(self) -> None:
        name = f"{Path(self._sd_name).stem}_gps.csv"
        path, _ = QFileDialog.getSaveFileName(
            self, "위치를 붙인 SD 기록 저장", str(Path(self.settings.save_dir) / name), "CSV (*.csv)"
        )
        if path:
            self.save_sd_gps(path)

    def save_sd_gps(self, path: str | Path) -> bool:
        if self._sd_t0 is None:
            return False
        self._match_sd()  # 불러온 뒤에 더 받은 위치까지 반영한다
        matched = sum(m is not None for m in self._sd_matches)
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            save_sd_with_positions(
                path, self._sd_t0.tolist(), float(self.sd_offset.value()), self._sd_v.tolist(),
                self._sd_decimals, self._sd_matches,
            )
        except OSError as exc:
            self.log(f"위치를 붙인 SD 기록을 저장하지 못했습니다: {exc}", "error")
            QMessageBox.warning(self, "SD 기록", f"저장하지 못했습니다.\n{exc}")
            return False
        self.log(
            f"위치를 붙인 SD 기록 저장: {len(self._sd_matches):,}행 가운데 {matched:,}행에 위치 있음 → {path}",
            "info" if matched else "warn",
        )
        return True

    def _choose_record_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "GPS 위치가 든 기록 파일 열기", self.settings.save_dir, "CSV 기록 (*.csv);;모든 파일 (*)"
        )
        if path:
            self.load_record_path(path)

    def load_record_path(self, path: str | Path) -> bool:
        """지난 기록(연속 CSV)을 경로 보기에 불러온다. 그 위치는 SD 기록과 맞출 때도 쓴다."""
        path = Path(path)
        try:
            record = load_record_csv(path)
        except (OSError, RecordFormatError) as exc:
            self.log(f"기록 파일을 불러올 수 없습니다: {path.name} — {exc}", "error")
            QMessageBox.warning(self, "기록 파일", f"불러올 수 없습니다.\n{exc}")
            return False
        self._record_file = record
        self.log(
            f"기록 파일 불러옴: {path.name} — 위치가 있는 조도값 {len(record.track):,}개, "
            f"위치 없음 {record.track.without_position:,}개"
            + (f", 해석하지 못한 행 {record.skipped:,}개" if record.skipped else ""),
            "warn" if record.skipped else "info",
        )
        self.route_view.set_track(LOADED, record.track, show=True)
        self._match_sd()
        return True

    def _on_route_source_changed(self, key: str) -> None:
        if key == SD:
            self._match_sd()

    def _sd_arrays(self) -> tuple[np.ndarray, np.ndarray] | None:
        """(시각 보정을 더한 시각 배열, 값 배열). 미리 만들어 둔 배열을 그대로 돌려준다."""
        if self._sd_t is None or self._sd_v is None:
            return None
        return self._sd_t, self._sd_v

    def _sd_bounds(self) -> tuple[float, float] | None:
        arrays = self._sd_arrays()
        if arrays is None:
            return None
        return float(arrays[0][0]), float(arrays[0][-1])

    def _refresh_sd_curve(self) -> None:
        arrays = self._sd_arrays()
        if arrays is None:
            return
        self._sd_curve.setData(arrays[0], arrays[1])
        if self._range_key == RANGE_SD:
            self.set_range(RANGE_SD)

    def _show_legend(self, show: bool) -> None:
        # 계열이 둘일 때만 범례를 보인다. 범례는 한 번 만들어 두고 보이기/숨기기만 한다.
        # (장면에서 떼었다 붙였다 하면 종료 시 pyqtgraph가 비정상 종료하는 경우가 있다.)
        if self._legend is None:
            if not show:
                return
            self._legend = self.plot.getPlotItem().addLegend(offset=(12, 12), labelTextColor=C_INK2)
            self._legend.addItem(self._curve, "실시간 (RS232)")
            self._legend.addItem(self._sd_curve, "SD 카드 기록")
        self._legend.setVisible(show)

    # ====================================================================== 설정

    def _open_settings(self) -> None:
        can_test, note = self.line_test_available()
        gps_before = (self.settings.gps_port, self.settings.gps_baudrate)
        dialog = SettingsDialog(
            self.settings,
            self,
            line_test=self.run_line_test if can_test else None,
            line_test_note=note,
            lux_port="" if self._simulate else str(self.port_combo.currentData() or ""),
        )
        accepted = bool(dialog.exec())
        if accepted:
            self._update_folder_label()
            self._tracker.base_interval = self.settings.base_interval  # 바로 적용한다
            self._refresh_alert()
            self.log(
                f"설정 저장: 기준 간격 {self.settings.base_interval:g}초 "
                f"(지점 유효 한계 {self._tracker.point_limit:g}초, 경고 {self._tracker.stale_limit:g}초), "
                f" DTR {on_off(self.settings.dtr)}, RTS {on_off(self.settings.rts)}, "
                f"자동 재연결 {on_off(self.settings.auto_reconnect)}, "
                f"자동 기록 {on_off(self.settings.auto_record)}, 저장 폴더 {self.settings.save_dir}, "
                f"GPS 포트 {self.settings.gps_port or '사용 안 함'}"
            )
            if not self._simulate and (self.settings.gps_port, self.settings.gps_baudrate) != gps_before:
                self._apply_gps_settings()
        # 취소했더라도, 연결 중인 포트는 항상 저장된 설정과 같게 맞춘다
        # (제어선 시험에서 조합을 골라 저장한 뒤 설정 창을 취소한 경우 등).
        if self._thread is not None and not self._simulate:
            try:
                self._thread.set_lines(self.settings.dtr, self.settings.rts)
            except Exception as exc:
                self.log(f"DTR/RTS를 바꾸지 못했습니다: {exc}", "error")
            else:
                if accepted:
                    self.log("연결 중인 포트에 DTR/RTS 설정을 적용했습니다. (자동 재연결 설정은 다음 연결부터 적용)")
            if self._link_up:
                self._set_status(C_GOOD, f"연결됨: {self._connected_detail()}")

    def _apply_gps_settings(self) -> None:
        """GPS 포트나 속도가 바뀌었다. 쓰던 중이면 새 설정으로 다시 연결한다."""
        was_running = self.gps_panel.running
        self.gps_panel.disconnect_gps()
        if was_running or self._thread is not None:
            self.gps_panel.connect_gps()
        self.gps_panel.refresh()
        if self._recorder is not None and self.gps_panel.enabled and not self._recorder.gps:
            # 기록 중인 파일에는 위치를 적을 열이 없다. 새 파일로 이어 기록한다.
            self.log("GPS를 쓰도록 바꿔, 위치 열이 있는 새 파일로 이어서 기록합니다.")
            self.stop_record()
            self.start_record()

    # ------------------------------------------------------- 제어선 조합 자동 시험

    def line_test_available(self) -> tuple[bool, str]:
        """(시험할 수 있는지, 설정 화면에 보일 안내)."""
        if self._simulate:
            return False, "시뮬레이터 모드에서는 쓸 수 없습니다."
        if self._thread is None or not self._link_up:
            return False, "포트에 연결된 상태에서만 쓸 수 있습니다. 먼저 [연결]을 누르세요."
        return True, "네 조합을 4초씩, 약 16초 동안 시험합니다."

    def _line_counts(self) -> tuple[int, int, int]:
        return self._n_good, self._n_bad, self._n_bytes

    def _apply_lines(self, dtr: bool, rts: bool) -> None:
        if self._thread is None:
            raise OSError("연결이 끊겼습니다")
        self._thread.set_lines(dtr, rts)

    def run_line_test(self, parent=None, dwell_ms: int | None = None, settle_ms: int | None = None,
                      dialog_hook=None):
        """제어선 조합 자동 시험 창을 띄운다. 고른 (DTR, RTS)를 저장하고 돌려준다. 없으면 None."""
        ok, note = self.line_test_available()
        if not ok:
            self.log(f"제어선 조합 자동 시험을 시작할 수 없습니다: {note}", "warn")
            return None
        kwargs = {}
        if dwell_ms is not None:
            kwargs["dwell_ms"] = dwell_ms
        if settle_ms is not None:
            kwargs["settle_ms"] = settle_ms
        original = (self.settings.dtr, self.settings.rts)
        self.log(f"제어선 조합 자동 시험 시작 (지금 설정: DTR {on_off(original[0])}, RTS {on_off(original[1])})")
        dialog = LineTestDialog(
            self._apply_lines, self._line_counts, original, parent or self, log=self.log, **kwargs
        )
        if dialog_hook is not None:
            dialog_hook(dialog)
        dialog.exec()
        chosen = dialog.chosen
        if chosen is None:
            self.log("제어선 조합 자동 시험을 닫았습니다. 설정은 바꾸지 않았습니다.")
            return None
        self.settings.dtr, self.settings.rts = chosen
        self.settings.sync()
        self.log(f"제어선 시험 결과를 설정에 저장했습니다: DTR {on_off(chosen[0])}, RTS {on_off(chosen[1])}")
        if self._link_up:
            self._set_status(C_GOOD, f"연결됨: {self._connected_detail()}")
        return chosen

    # ====================================================================== 종료

    def closeEvent(self, event) -> None:
        self._closed = True  # 이후에는 새 수신 스레드를 만들지 않는다
        self._tick_timer.stop()
        self._port_timer.stop()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.request_stop()
            thread.wait(3000)
            self._drain_reader_events()
            thread.set_raw_sink(None)
        self.gps_panel.shutdown()
        if self._recorder is not None:
            self.stop_record()
        self._stop_raw_capture()
        for old in self._old_threads:
            old.wait(1000)
        self.settings.geometry = self.saveGeometry()
        self.settings.sync()
        super().closeEvent(event)
