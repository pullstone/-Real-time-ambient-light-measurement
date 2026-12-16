"""GPS 상태 줄: 연결/해제, 위치 상태, 경고. GPS 전용 수신 스레드를 소유한다."""

from __future__ import annotations

import html
from datetime import datetime

from PySide6.QtCore import QCoreApplication, QEvent, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout

from ..gps import (
    GpsBad,
    GpsDecoder,
    GpsFix,
    GpsJunk,
    GpsMessage,
    GpsState,
    GpsTracker,
    quality_name,
)
from ..protocol import hex_dump
from ..reader import RETRY_DELAY, LinkState, ReaderThread, Stamped
from ..settings import AppSettings
from ..sources import SerialSource, SimGpsSource
from ..track import Positions

C_INK = "#191919"
C_INK2 = "#666666"
C_GOOD = "#0aac23"
C_WARN = "#b26a00"
C_CRIT = "#dc3c3d"

NO_DATA_TEXT = "GPS 수신 없음"


class GpsPanel(QFrame):
    log_message = Signal(str, str)  # 문구, 종류 (프로그램 로그로)
    raw_text = Signal(str)  # 받은 문장들 (GPS 원본 탭으로)

    def __init__(self, settings: AppSettings, clock, simulate: bool = False,
                 sim_gps: bool = False, sim_noise: bool = False, source_factory=None,
                 parent=None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._clock = clock
        self._simulate = simulate
        self._sim_gps = sim_gps
        self._sim_noise = sim_noise
        self._source_factory = source_factory  # 테스트용: 가짜 입력원을 만드는 함수
        self._retry_delay = RETRY_DELAY
        self._thread: ReaderThread | None = None
        self._old_threads: list[ReaderThread] = []
        self._link_up = False
        self._problem = ""  # 연결되지 않은 이유
        self._told_no_message = False
        self._told_pc_date = False
        self.tracker = GpsTracker()
        self.positions = Positions()  # 이번 실행에서 받은 위치 전부 (SD 기록과 맞출 때 쓴다)
        self.n_bad = 0  # 체크섬 오류 등으로 버린 문장
        self._junk = 0  # 마지막으로 문장을 받은 뒤 들어온, 형식을 모르는 바이트

        self.setObjectName("gps")
        self.setStyleSheet("#gps { background: #ffffff; border: 1px solid #e7e7e7; border-radius: 6px; }")
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 5, 10, 5)
        row.setSpacing(10)
        self.btn_connect = QPushButton("GPS 연결")
        self.btn_connect.setMinimumWidth(90)
        self.btn_connect.clicked.connect(self.toggle)
        row.addWidget(self.btn_connect)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        self.state_label = QLabel()
        self.detail_label = QLabel()
        self.detail_label.setStyleSheet(f"color: {C_INK2};")
        for label in (self.state_label, self.detail_label):
            label.setTextFormat(Qt.TextFormat.RichText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            # 문구가 길어도 창의 최소 너비를 늘리지 않는다.
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            texts.addWidget(label)
        row.addLayout(texts, 1)
        self.refresh()

    # ---------------------------------------------------------------- 상태

    @property
    def enabled(self) -> bool:
        """GPS를 쓰도록 설정되어 있는가. 기록 파일에 위치 열을 둘지도 이것으로 정한다."""
        if self._simulate:
            return self._sim_gps  # 시뮬레이터에서는 실제 포트를 열지 않는다
        return self._source_factory is not None or bool(self._settings.gps_port)

    @property
    def running(self) -> bool:
        return self._thread is not None

    def fix_at(self, mono: float) -> GpsFix | None:
        """그 순간에 가장 최근이던 GPS 값 (2초 이상 지났으면 None)."""
        return self.tracker.latest_at(mono)

    # ---------------------------------------------------------------- 연결

    def toggle(self) -> None:
        if self.running:
            self.disconnect_gps()
        else:
            self.connect_gps()

    def connect_gps(self) -> None:
        if self.running or not self.enabled:
            return
        if self._source_factory is not None:
            source = self._source_factory()
        elif self._simulate:
            source = SimGpsSource(noise=self._sim_noise)
        else:
            source = SerialSource(self._settings.gps_port, dtr=True, rts=True,
                                  baudrate=self._settings.gps_baudrate)
        thread = ReaderThread(
            source, auto_reconnect=self._settings.auto_reconnect, retry_delay=self._retry_delay,
            parent=self, mono=self._clock, assembler=GpsDecoder(),
        )
        thread.events_ready.connect(self._on_events)
        thread.state_changed.connect(self._on_state)
        self._thread = thread
        self._problem = ""
        self._told_no_message = self._told_pc_date = False
        self._junk = 0
        self.tracker.start(self._clock())
        thread.start()
        self.refresh()

    def disconnect_gps(self) -> None:
        if not self._stop_thread():
            return
        self._problem = ""
        self.log_message.emit("GPS 연결을 해제했습니다.", "info")
        self.refresh()

    def shutdown(self) -> None:
        """프로그램을 끝낼 때 부른다."""
        self._stop_thread()
        for old in self._old_threads:
            old.wait(1000)

    def _stop_thread(self) -> bool:
        thread = self._thread
        if thread is None:
            return False
        thread.request_stop()
        if not thread.wait(3000):
            self._old_threads.append(thread)
        # 이미 받아 둔 문장까지 처리한 뒤에 끝낸다.
        QCoreApplication.sendPostedEvents(self, QEvent.Type.MetaCall.value)
        self._thread = None
        self._link_up = False
        self.tracker.stop()
        return True

    def _on_state(self, state: str, message: str) -> None:
        if self._thread is None:
            return
        name = self._thread.source_name
        if state == LinkState.CONNECTED.value:
            self._link_up = True
            self._problem = ""
            self.log_message.emit(f"GPS 연결됨: {self._port_text()}", "info")
        elif state == LinkState.RETRYING.value:
            self._link_up = False
            self.tracker.on_link_lost()
            if message != self._problem:  # 같은 이유로 되풀이되는 재시도는 한 번만 적는다
                self.log_message.emit(
                    f"GPS {name}: {message} — {self._retry_delay:g}초마다 다시 시도합니다.", "warn"
                )
            self._problem = message
        elif state == LinkState.FAILED.value:
            thread, self._thread = self._thread, None
            thread.wait(1000)
            self._link_up = False
            self.tracker.stop()
            self._problem = message
            self.log_message.emit(f"GPS 연결 실패: {message}", "error")
        self.refresh()

    # ---------------------------------------------------------------- 수신

    def _on_events(self, batch: list[Stamped]) -> None:
        lines: list[str] = []
        for stamped in batch:
            event = stamped.event
            head = f"{stamped.time:%H:%M:%S}.{stamped.time.microsecond // 1000:03d}  "
            if isinstance(event, GpsFix):
                self.tracker.on_fix(event, stamped.mono, stamped.time)
                self.positions.append(stamped.time.timestamp(), event)
                if not event.date_from_pc:
                    self._told_pc_date = False
            elif isinstance(event, GpsMessage):
                self.tracker.on_message(stamped.mono)
                self._junk = 0
                lines.append(head + event.text)
            elif isinstance(event, GpsBad):
                self.n_bad += 1
                lines.append(f"{head}✗ {event.reason}: {event.text}")
            elif isinstance(event, GpsJunk):
                self._junk += len(event.raw)
                more = " …" if len(event.raw) > 24 else ""
                lines.append(f"{head}? 알 수 없는 {len(event.raw)}바이트: {hex_dump(event.raw[:24])}{more}")
        if lines:
            self.raw_text.emit("\n".join(lines))

    # ---------------------------------------------------------------- 표시

    def _port_text(self) -> str:
        if self._thread is not None and (self._simulate or self._source_factory is not None):
            return self._thread.source_name
        return f"{self._settings.gps_port} · {self._settings.gps_baudrate:,} bps"

    def refresh(self) -> None:
        mono = self._clock()
        tracker = self.tracker
        state = tracker.state(mono)
        self.btn_connect.setText("GPS 해제" if self.running else "GPS 연결")
        self.btn_connect.setEnabled(self.enabled)

        detail: list[str] = []
        if not self.enabled:
            self._show(C_INK2, "GPS 사용 안 함", "", ["가상 GPS를 끄고 실행했습니다." if self._simulate else
                        "[설정…]에서 GPS 포트를 고르면 조도값에 위치를 함께 기록합니다."])
            return
        if state is GpsState.OFF:
            color = C_CRIT if self._problem else C_INK2
            self._show(color, "GPS 연결 실패" if self._problem else "GPS 연결 안 됨", "",
                       [self._reason(self._problem) if self._problem else self._port_text()])
            return
        if state is GpsState.NO_DATA:
            rest = f" — {int(tracker.idle_seconds(mono))}초 동안 받은 문장이 없습니다"
            if self._problem:
                detail.append(self._reason(self._problem))
            elif self._junk:
                detail.append("바이트는 들어오지만 NMEA·UBX 문장이 아닙니다. [설정…]의 GPS 통신 속도를 확인하세요.")
            else:
                detail.append(f"{self._port_text()} · 수신기 전원과 케이블, 포트 선택을 확인하세요.")
            self._show(C_CRIT, f"⚠ {NO_DATA_TEXT}", rest, detail)
            return
        if not self._link_up and self._problem:
            self._show(C_WARN, "GPS 재연결 시도 중…", "", [self._reason(self._problem)])
            return
        if state is GpsState.WAITING:
            self._show(C_INK2, "GPS 수신 대기 중…", "", [self._port_text()])
            return
        if state is GpsState.NO_POSITION_MESSAGE:
            text = "문장은 들어오지만 위치 문장(GGA 또는 NAV-PVT)이 없습니다. u-center에서 출력을 켜야 합니다."
            if not self._told_no_message and tracker.last is None:
                self._told_no_message = True
                self.log_message.emit("GPS: " + text, "warn")
            self._show(C_WARN, "⚠ GPS 위치 문장 없음", "", [text])
            return

        last = tracker.last
        fix = last.fix
        here = tracker.latest_at(mono)
        parts = [f"위성 {fix.sats if fix.sats is not None else '—'}",
                 f"HDOP {fix.hdop:.2f}" if fix.hdop is not None else "HDOP —"]
        if here is not None and here.has_position:
            parts.append(f"<b>{here.lat:.8f}, {here.lon:.8f}</b>")
            if here.alt is not None:
                parts.append(f"고도 {here.alt:.1f} m")
        else:
            parts.append("위도·경도 —")
            if not fix.has_position:
                parts.append("실외의 하늘이 트인 곳에서만 잡힙니다")
        color = C_WARN if not fix.has_position else C_GOOD if fix.quality == 4 else C_INK
        detail = [f"{self._port_text()} · {fix.source}"]
        if fix.utc is not None:
            detail.append(f"GPS 시각 {fix.kst:%H:%M:%S} (한국) / {fix.utc:%H:%M:%S} (UTC)"
                          + (" 날짜는 PC 기준" if fix.date_from_pc else ""))
        diff = tracker.pc_minus_gps
        if diff is not None:
            detail.append(f"PC 시계가 GPS보다 {abs(diff):.2f}초 {'빠름' if diff >= 0 else '느림'}")
        if self.n_bad:
            detail.append(f"버린 문장 {self.n_bad:,}")
        self._show(color, f"GPS {quality_name(fix.quality)}", " &nbsp;·&nbsp; " + " &nbsp;·&nbsp; ".join(parts),
                   detail)

    @staticmethod
    def _reason(problem: str) -> str:
        if "사용 중" in problem:
            return f"{problem} — u-center 등 포트를 쓰는 프로그램을 닫으면 자동으로 연결됩니다."
        return problem

    def _show(self, color: str, title: str, rest: str, detail: list[str]) -> None:
        """윗줄: 상태(title)와 이어지는 내용(rest, HTML). 아랫줄: 설명(일반 문자열들)."""
        self.state_label.setText(f'<b style="color:{color}">{html.escape(title)}</b>{rest}')
        text = " · ".join(detail)
        self.detail_label.setText(html.escape(text))
        self.detail_label.setToolTip(
            text + "\n\nPC 시계와 GPS 시각의 차이에는 수신기의 계산·전송 지연(보통 1초 미만)이 들어 있습니다."
        )
