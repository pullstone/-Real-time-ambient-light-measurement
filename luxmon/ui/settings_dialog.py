"""설정 화면: DTR/RTS, 제어선 조합 자동 시험, 자동 재연결, 기준 간격, 자동 기록, 저장 폴더."""

from __future__ import annotations

from typing import Callable

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from ..settings import AppSettings
from ..validity import (
    BASE_INTERVAL_MAX,
    BASE_INTERVAL_MIN,
    POINT_LIMIT_FACTOR,
    STALE_FACTOR,
)

# 제어선 시험을 실행하는 함수. 부모 창을 받아, 사용자가 고른 (DTR, RTS) 또는 None을 돌려준다.
LineTest = Callable[[QDialog], "tuple[bool, bool] | None"]


class SettingsDialog(QDialog):
    def __init__(
        self,
        settings: AppSettings,
        parent=None,
        line_test: LineTest | None = None,
        line_test_note: str = "",
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._line_test = line_test
        self.setWindowTitle("설정")
        self.setMinimumWidth(560)

        # 통신
        serial_box = QGroupBox("통신")
        fixed = QLabel("9600 bps · 데이터 8비트 · 패리티 없음 · 스톱 1비트 · 흐름 제어 없음 (고정)")
        fixed.setWordWrap(True)
        self.dtr_check = QCheckBox("포트를 열 때 DTR 켜기")
        self.rts_check = QCheckBox("포트를 열 때 RTS 켜기")
        hint = QLabel(
            "케이블이 PC의 DTR/RTS 신호를 전원처럼 쓰는 경우가 있고, 어느 조합이 맞는지는 케이블마다 다릅니다. "
            "기본값은 DTR 켬 / RTS 끔입니다. 값이 들어오지 않으면 연결한 상태에서 아래 자동 시험을 실행하세요. "
            "연결 중에 바꾸면 바로 적용됩니다."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #666666;")

        self.btn_line_test = QPushButton("제어선 조합 자동 시험…")
        self.btn_line_test.setEnabled(line_test is not None)
        self.btn_line_test.clicked.connect(self._run_line_test)
        self.line_test_note = QLabel(line_test_note)
        self.line_test_note.setWordWrap(True)
        self.line_test_note.setStyleSheet("color: #666666;")
        test_row = QHBoxLayout()
        test_row.addWidget(self.btn_line_test)
        test_row.addWidget(self.line_test_note, 1)

        self.reconnect_check = QCheckBox("연결이 끊기면 자동으로 재연결 시도")

        serial_layout = QVBoxLayout(serial_box)
        serial_layout.addWidget(fixed)
        serial_layout.addWidget(self.dtr_check)
        serial_layout.addWidget(self.rts_check)
        serial_layout.addWidget(hint)
        serial_layout.addLayout(test_row)
        serial_layout.addWidget(self.reconnect_check)

        # 판정 기준
        timing_box = QGroupBox("판정 기준")
        self.interval_spin = QDoubleSpinBox()
        self.interval_spin.setRange(BASE_INTERVAL_MIN, BASE_INTERVAL_MAX)
        self.interval_spin.setDecimals(2)
        self.interval_spin.setSingleStep(0.1)
        self.interval_spin.setSuffix(" 초")
        self.interval_note = QLabel()
        self.interval_note.setWordWrap(True)
        self.interval_note.setStyleSheet("color: #666666;")
        self.interval_spin.valueChanged.connect(self._update_interval_note)
        timing_row = QFormLayout()
        timing_row.addRow("기준 간격 T", self.interval_spin)
        timing_layout = QVBoxLayout(timing_box)
        timing_layout.addLayout(timing_row)
        timing_layout.addWidget(self.interval_note)

        # 기록
        record_box = QGroupBox("기록")
        self.auto_record_check = QCheckBox("연결되면 자동으로 기록 시작 (해제하면 기록 정지)")
        self.dir_edit = QLineEdit()
        browse = QPushButton("찾아보기…")
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.dir_edit, 1)
        row.addWidget(browse)
        form = QFormLayout()
        form.addRow("저장 폴더", row)
        folder_hint = QLabel("CSV 기록(lux_*.csv), 지점 파일(lux_*_points.csv), 원본 바이트 로그(raw_*.log)가 이 폴더에 저장됩니다.")
        folder_hint.setWordWrap(True)
        folder_hint.setStyleSheet("color: #666666;")
        record_layout = QVBoxLayout(record_box)
        record_layout.addWidget(self.auto_record_check)
        record_layout.addLayout(form)
        record_layout.addWidget(folder_hint)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("확인")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("취소")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(serial_box)
        layout.addWidget(timing_box)
        layout.addWidget(record_box)
        layout.addWidget(buttons)

        self.dtr_check.setChecked(settings.dtr)
        self.rts_check.setChecked(settings.rts)
        self.reconnect_check.setChecked(settings.auto_reconnect)
        self.auto_record_check.setChecked(settings.auto_record)
        self.interval_spin.setValue(settings.base_interval)
        self._update_interval_note()
        self.dir_edit.setText(settings.save_dir)

    def _update_interval_note(self, _value: float = 0.0) -> None:
        t = self.interval_spin.value()
        self.interval_note.setText(
            f"조도계가 값을 보내는 간격입니다. 지점은 {POINT_LIMIT_FACTOR * t:g}초({POINT_LIMIT_FACTOR}T)보다 "
            f"새로운 값만 쓰고, {STALE_FACTOR * t:g}초({STALE_FACTOR}T) 동안 갱신이 없으면 경고합니다. "
            "프로그램이 스스로 바꾸지 않으니, 진단 패널의 수신 간격을 보고 정하세요. 바꾸면 바로 적용됩니다."
        )

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "저장 폴더 선택", self.dir_edit.text())
        if folder:
            self.dir_edit.setText(folder)

    def _run_line_test(self) -> None:
        if self._line_test is None:
            return
        chosen = self._line_test(self)
        if chosen is not None:
            # 시험 창에서 고른 조합은 이미 설정에 저장되어 있다. 체크박스도 맞춘다.
            self.dtr_check.setChecked(chosen[0])
            self.rts_check.setChecked(chosen[1])

    def accept(self) -> None:
        s = self._settings
        s.dtr = self.dtr_check.isChecked()
        s.rts = self.rts_check.isChecked()
        s.auto_reconnect = self.reconnect_check.isChecked()
        s.auto_record = self.auto_record_check.isChecked()
        s.base_interval = self.interval_spin.value()
        folder = self.dir_edit.text().strip()
        if folder:
            s.save_dir = folder
        s.sync()
        super().accept()
