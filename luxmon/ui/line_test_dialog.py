"""제어선(DTR/RTS) 조합 자동 시험 창.

연결된 상태에서 네 가지 조합을 차례로 적용해 보고, 각 조합에서 정상 프레임이
들어왔는지 표로 보여 준다. 사용자가 조합을 고르면 호출한 쪽에서 설정에 저장한다.
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

# 시험 순서: (DTR, RTS)
COMBOS: list[tuple[bool, bool]] = [(True, False), (True, True), (False, True), (False, False)]

DWELL_MS = 4000  # 조합 하나에 머무는 시간
SETTLE_MS = 1000  # 조합을 바꾼 직후, 세지 않고 기다리는 시간

Counts = tuple[int, int, int]  # (정상 프레임 수, 파싱 실패 수, 받은 바이트 수) 누적값


def on_off(flag: bool) -> str:
    return "켬" if flag else "끔"


class LineTestDialog(QDialog):
    def __init__(
        self,
        apply_lines: Callable[[bool, bool], None],
        read_counts: Callable[[], Counts],
        original: tuple[bool, bool],
        parent=None,
        dwell_ms: int = DWELL_MS,
        settle_ms: int = SETTLE_MS,
        log: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._apply = apply_lines
        self._read = read_counts
        self._original = original
        self._dwell = dwell_ms
        self._settle = min(settle_ms, dwell_ms)
        self._log = log or (lambda _msg: None)
        self._run = 0  # 시험을 다시 시작하거나 창을 닫으면 값이 바뀌어 예약된 단계가 무효가 된다
        self._step = -1
        self._baseline: Counts = (0, 0, 0)
        self.results: list[Counts | None] = [None] * len(COMBOS)
        self.finished_test = False
        self.error: str | None = None
        self.chosen: tuple[bool, bool] | None = None

        self.setWindowTitle("제어선 조합 자동 시험")
        self.setMinimumWidth(560)

        intro = QLabel(
            f"DTR/RTS 네 가지 조합을 각 {dwell_ms / 1000:g}초씩 적용하며 조도계 값이 들어오는지 확인합니다. "
            f"조합을 바꾼 직후 {self._settle / 1000:g}초는 세지 않습니다. "
            "시험 중에는 조도계 전원을 켠 채로 두세요."
        )
        intro.setWordWrap(True)

        self.table = QTableWidget(len(COMBOS), 5)
        self.table.setHorizontalHeaderLabels(["DTR", "RTS", "정상 프레임", "파싱 실패", "결과"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        for col in range(4):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        for row, (dtr, rts) in enumerate(COMBOS):
            self._set(row, 0, on_off(dtr))
            self._set(row, 1, on_off(rts))
            for col in (2, 3, 4):
                self._set(row, col, "")
        self.table.setFixedHeight(
            self.table.horizontalHeader().height() + 4 * self.table.rowHeight(0) + 4
        )
        self.table.itemSelectionChanged.connect(self._update_buttons)

        self.status = QLabel()
        self.status.setWordWrap(True)

        self.btn_save = QPushButton("고른 조합으로 저장")
        self.btn_save.setEnabled(False)
        self.btn_save.clicked.connect(self._save)
        self.btn_again = QPushButton("다시 시험")
        self.btn_again.setEnabled(False)
        self.btn_again.clicked.connect(self.start)
        self.btn_close = QPushButton("닫기")
        self.btn_close.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addWidget(self.btn_again)
        buttons.addStretch(1)
        buttons.addWidget(self.btn_save)
        buttons.addWidget(self.btn_close)

        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addWidget(self.table)
        layout.addWidget(self.status)
        layout.addLayout(buttons)

        QTimer.singleShot(0, self.start)

    # ------------------------------------------------------------------ 시험 진행

    def start(self) -> None:
        self._run += 1
        self.finished_test = False
        self.error = None
        self.results = [None] * len(COMBOS)
        for row in range(len(COMBOS)):
            for col in (2, 3, 4):
                self._set(row, col, "")
        self.table.clearSelection()
        self.btn_save.setEnabled(False)
        self.btn_again.setEnabled(False)
        self._step = -1
        self._next_step(self._run)

    def _next_step(self, run: int) -> None:
        if run != self._run:
            return
        self._step += 1
        if self._step >= len(COMBOS):
            self._finish()
            return
        dtr, rts = COMBOS[self._step]
        try:
            self._apply(dtr, rts)
        except Exception as exc:
            self._abort(f"DTR {on_off(dtr)} / RTS {on_off(rts)}를 적용하지 못했습니다: {exc}")
            return
        self._set(self._step, 4, "시험 중…")
        self.status.setText(
            f"{self._step + 1}/{len(COMBOS)} — DTR {on_off(dtr)}, RTS {on_off(rts)} 적용 중"
        )
        QTimer.singleShot(self._settle, lambda: self._begin_count(run))

    def _begin_count(self, run: int) -> None:
        if run != self._run:
            return
        self._baseline = self._read()
        QTimer.singleShot(max(0, self._dwell - self._settle), lambda: self._end_count(run))

    def _end_count(self, run: int) -> None:
        if run != self._run:
            return
        now = self._read()
        good, bad, nbytes = (now[i] - self._baseline[i] for i in range(3))
        self.results[self._step] = (good, bad, nbytes)
        self._set(self._step, 2, str(good))
        self._set(self._step, 3, str(bad))
        self._set(self._step, 4, self._verdict(good, bad, nbytes))
        dtr, rts = COMBOS[self._step]
        self._log(
            f"제어선 시험: DTR {on_off(dtr)} / RTS {on_off(rts)} → 정상 프레임 {good}, "
            f"파싱 실패 {bad}, 받은 바이트 {nbytes}"
        )
        self._next_step(run)

    @staticmethod
    def _verdict(good: int, bad: int, nbytes: int) -> str:
        if good > 0:
            return "✔ 수신됨"
        if nbytes > 0 or bad > 0:
            return f"△ 바이트는 오지만 해석 실패 ({nbytes}바이트)"
        return "✗ 수신 없음"

    def _finish(self) -> None:
        self.finished_test = True
        self._restore()
        self.btn_again.setEnabled(True)
        best = self.best_row()
        if best is None:
            any_bytes = any(r is not None and (r[1] > 0 or r[2] > 0) for r in self.results)
            if any_bytes:
                self.status.setText(
                    "정상 프레임이 들어온 조합이 없습니다. 바이트는 들어왔으므로 케이블은 동작하지만 "
                    "형식이 프로그램이 아는 것과 다릅니다. 저장 폴더의 raw_*.log 파일을 확인하세요."
                )
            else:
                self.status.setText(
                    "어느 조합에서도 데이터가 들어오지 않았습니다. 조도계 전원, 3.5mm 플러그, "
                    "포트 선택(★ FTDI)을 확인한 뒤 [다시 시험]을 누르세요."
                )
        else:
            self.table.selectRow(best)
            dtr, rts = COMBOS[best]
            self.status.setText(
                f"정상 프레임이 가장 많이 들어온 조합(DTR {on_off(dtr)}, RTS {on_off(rts)})을 골라 두었습니다. "
                "다른 행을 눌러 바꿀 수 있습니다. [고른 조합으로 저장]을 누르면 설정에 저장합니다."
            )
        self._update_buttons()

    def _abort(self, message: str) -> None:
        self._run += 1
        self.error = message
        self.finished_test = True
        self._set(self._step, 4, "중단")
        self.status.setText(message)
        self._restore()
        self.btn_again.setEnabled(True)
        self._log(f"제어선 시험 중단: {message}")

    def _restore(self) -> None:
        """시험 전의 DTR/RTS로 되돌린다."""
        try:
            self._apply(*self._original)
        except Exception:
            pass

    # --------------------------------------------------------------- 결과와 선택

    def best_row(self) -> int | None:
        """정상 프레임이 가장 많았던 조합의 행. 같으면 시험 순서가 앞선 쪽. 없으면 None."""
        best, best_good = None, 0
        for row, result in enumerate(self.results):
            if result is not None and result[0] > best_good:
                best, best_good = row, result[0]
        return best

    def selected_row(self) -> int | None:
        rows = self.table.selectionModel().selectedRows()
        return rows[0].row() if rows else None

    def _update_buttons(self) -> None:
        self.btn_save.setEnabled(self.finished_test and self.selected_row() is not None)

    def _save(self) -> None:
        row = self.selected_row()
        if row is None:
            return
        self.chosen = COMBOS[row]
        self._run += 1
        try:
            self._apply(*self.chosen)
        except Exception as exc:
            self.status.setText(f"고른 조합을 적용하지 못했습니다: {exc}")
            self.chosen = None
            return
        self.accept()

    def reject(self) -> None:
        # 시험 도중에 닫으면 예약된 단계를 무효로 하고 원래 설정으로 되돌린다.
        if not self.finished_test:
            self._run += 1
            self._restore()
        super().reject()

    def _set(self, row: int, col: int, text: str) -> None:
        item = QTableWidgetItem(text)
        if col < 4:
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(row, col, item)
