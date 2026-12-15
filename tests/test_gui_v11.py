"""v1.1 수정 항목의 화면 통합 테스트 (화면 없이 실행).

실제 포트 대신, 테스트가 바이트를 직접 밀어 넣는 가짜 입력원을 쓴다.
"""

import csv
import queue
import random
import time
from datetime import datetime, timedelta

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pyqtgraph")

from PySide6.QtCore import QTimer  # noqa: E402

from luxmon.app import create_application  # noqa: E402
from luxmon.protocol import build_frame  # noqa: E402
from luxmon.rawlog import read_raw_log  # noqa: E402
from luxmon.settings import AppSettings  # noqa: E402
from luxmon.ui.line_test_dialog import COMBOS  # noqa: E402
from luxmon.ui.main_window import MODE_WARNING, NOT_RECORDING_WARNING, MainWindow  # noqa: E402
from luxmon.ui.settings_dialog import SettingsDialog  # noqa: E402

LUX = build_frame("1", "15", 3456, decimals=1)  # 345.6 LUX
TEMP_SUB = build_frame("2", "01", 235, decimals=1)  # 하단 표시값 23.5 °C


@pytest.fixture(scope="module")
def app():
    return create_application(["test"])


def wait_until(app, condition, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


def pump(app, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def read_rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


class QueueSource:
    """테스트가 push()로 넣은 바이트를 그대로 내주는 입력원."""

    name = "TEST"

    def __init__(self):
        self._q = queue.Queue()
        self.opens = 0
        self.lines = []  # set_lines 호출 기록
        self.respond_to = None  # (DTR, RTS)가 이 값일 때만 프레임을 스스로 보낸다
        self.current = None

    def push(self, item):
        self._q.put(item)

    def open(self):
        self.opens += 1

    def read(self):
        if self.respond_to is not None:
            time.sleep(0.01)
            return LUX if self.current == self.respond_to else b""
        try:
            item = self._q.get(timeout=0.02)
        except queue.Empty:
            return b""
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass

    def set_lines(self, dtr, rts):
        self.current = (dtr, rts)
        self.lines.append((dtr, rts))


@pytest.fixture
def make_window(app, tmp_path):
    """가짜 입력원에 연결된 메인 화면을 만든다 (시뮬레이터 모드가 아님)."""
    windows = []

    def factory(connect=True, **settings_values):
        settings = AppSettings(str(tmp_path / f"settings{len(windows)}.ini"))
        settings.save_dir = str(tmp_path / "기록")
        for key, value in settings_values.items():
            setattr(settings, key, value)
        source = QueueSource()
        win = MainWindow(settings, source_factory=lambda: source)
        win._retry_delay = 0.05
        win.show()
        windows.append(win)
        if connect:
            win.connect_device()
            assert wait_until(app, lambda: win._link_up), "가짜 입력원에 연결되지 않음"
        return win, source

    yield factory
    for win in windows:
        win.close()
    app.processEvents()


@pytest.fixture
def sim_window(app, tmp_path):
    settings = AppSettings(str(tmp_path / "sim.ini"))
    settings.save_dir = str(tmp_path / "기록")
    win = MainWindow(settings, simulate=True, sim_interval=0.05)
    win.show()
    yield win
    win.close()
    app.processEvents()


# ====================================================== 1. 원본 바이트 캡처


def test_raw_capture_is_on_by_default_and_saves_every_byte(app, make_window, tmp_path):
    win, source = make_window()
    assert win.raw_capture_check.isChecked()
    path = win.raw_path
    assert path is not None and path.parent == tmp_path / "기록"
    assert path.name.startswith("raw_") and path.suffix == ".log"

    broken = bytearray(LUX)
    broken[6] = ord("x")
    sent = [b"\xff\xfe", LUX[:4], LUX[4:], bytes(broken), TEMP_SUB]
    for chunk in sent:
        source.push(chunk)
    assert wait_until(app, lambda: win._n_good >= 2 and win._n_bad >= 1 and win._n_noise >= 2)

    # 연결 중에 다른 핸들로 읽어도 이미 파일에 있어야 한다 (쓸 때마다 flush)
    assert [data for _t, data in read_raw_log(path)] == sent

    win.disconnect_device()
    assert win.raw_path is None  # 해제하면 닫는다
    assert [data for _t, data in read_raw_log(path)] == sent
    assert "원본 바이트 저장 시작" in win.log_text()


def test_new_raw_file_for_each_connection(app, make_window):
    win, source = make_window()
    first = win.raw_path
    win.disconnect_device()
    win.connect_device()
    assert wait_until(app, lambda: win._link_up)
    second = win.raw_path
    assert second is not None and second != first and first.exists()


def test_raw_file_continues_across_auto_reconnect(app, make_window):
    win, source = make_window()
    path = win.raw_path
    source.push(LUX)
    assert wait_until(app, lambda: win._n_good == 1)
    source.push(OSError("케이블 빠짐"))
    assert wait_until(app, lambda: source.opens == 2 and win._link_up, timeout=5.0)
    source.push(LUX)
    assert wait_until(app, lambda: win._n_good == 2)
    assert win.raw_path == path  # 재연결해도 같은 파일
    assert [data for _t, data in read_raw_log(path)] == [LUX, LUX]


def test_raw_capture_checkbox_turns_capture_on_and_off(app, make_window):
    win, source = make_window()
    first = win.raw_path
    win.raw_capture_check.setChecked(False)
    assert win.raw_path is None
    assert win.settings.raw_capture is False  # 설정에 저장된다
    source.push(LUX)
    assert wait_until(app, lambda: win._n_good == 1)
    assert read_raw_log(first) == []  # 끈 동안에는 쓰지 않는다

    win.raw_capture_check.setChecked(True)
    assert win.settings.raw_capture is True
    second = win.raw_path
    assert second is not None and second != first
    source.push(LUX)
    assert wait_until(app, lambda: win._n_good == 2)
    assert [data for _t, data in read_raw_log(second)] == [LUX]


def test_raw_capture_stays_off_when_disabled_in_settings(app, make_window, tmp_path):
    win, source = make_window(raw_capture=False)
    assert not win.raw_capture_check.isChecked()
    assert win.raw_path is None
    source.push(LUX)
    assert wait_until(app, lambda: win._n_good == 1)
    assert list((tmp_path / "기록").glob("raw_*.log")) == []


def test_raw_write_error_turns_capture_off_but_keeps_receiving(app, make_window, monkeypatch):
    win, source = make_window()

    def fail(when, data):
        raise OSError("디스크가 가득 참")

    monkeypatch.setattr(win._raw, "write", fail)
    source.push(LUX)
    assert wait_until(app, lambda: "원본 바이트 저장 오류" in win.log_text())
    assert not win.raw_capture_check.isChecked()
    assert win.raw_path is None
    # 오류 알림과 프레임 이벤트는 따로 도착한다. 오류를 낸 그 바이트도 해석은 돼야 한다.
    assert wait_until(app, lambda: win._n_good == 1)
    source.push(LUX)
    assert wait_until(app, lambda: win._n_good == 2), "쓰기 오류 뒤에 수신이 멈춤"
    assert win._link_up


def test_raw_file_cannot_be_created_but_connection_proceeds(app, make_window, tmp_path):
    blocker = tmp_path / "파일"
    blocker.write_text("x")
    win, source = make_window(connect=False, save_dir=str(blocker / "하위"), auto_record=False)
    win.connect_device()
    assert wait_until(app, lambda: win._link_up)
    assert "원본 바이트 파일을 만들 수 없습니다" in win.log_text()
    source.push(LUX)
    assert wait_until(app, lambda: win._n_good == 1)


def test_simulator_files_are_marked(app, sim_window, tmp_path):
    """시뮬레이터가 만든 파일이 실제 측정 파일과 섞이지 않게 이름 앞에 sim_을 붙인다."""
    assert wait_until(app, lambda: sim_window.record_path is not None and sim_window.raw_path is not None)
    assert sim_window.record_path.name.startswith("sim_lux_")
    assert sim_window.raw_path.name.startswith("sim_raw_")


# ======================================================= 1. 관대한 해석 (D14, D13)


def test_wrong_d14_is_displayed_and_warned_once_per_change(app, make_window):
    win, source = make_window()
    seven = build_frame("1", "15", 3456, decimals=1, d14="7")
    for frame in (seven, seven, seven, LUX, seven, seven):
        source.push(frame)
    assert wait_until(app, lambda: win._n_good == 6)
    assert win._n_bad == 0
    assert len(win._series) == 6  # 버리지 않고 그래프에 들어간다
    assert win.value_label.text() == "345.6" and win.unit_label.text() == "LUX"
    log = win.log_text()
    assert log.count("D14가 문서와 다릅니다") == 2  # '4'→'7' 두 번, 값이 바뀔 때만
    assert log.count("D14가 문서와 같은 '4'로 돌아왔습니다") == 1
    rows = read_rows(win.record_path)
    assert len(rows) == 1 + 6 and rows[1][5].startswith("02 37 31 31 35")


def test_unknown_display_channel_is_warned_once(app, make_window):
    win, source = make_window()
    for _ in range(3):
        source.push(build_frame("3", "15", 111))
    source.push(build_frame("7", "15", 222))
    assert wait_until(app, lambda: win._n_good == 4)
    log = win.log_text()
    assert log.count("D13(표시 구분)이 '1'도 '2'도 아닌 프레임") == 2  # '3' 한 번, '7' 한 번
    assert "D13='3'" in log and "D13='7'" in log
    assert len(win._series) == 0
    assert win._recorder.rows == 0


# ===================================================== 2. 조도 모드가 아닐 때


def test_temperature_on_upper_display_shows_warning_and_is_not_recorded(app, make_window):
    win, source = make_window()
    assert win.alert_stack.currentWidget() is not win.mode_label

    source.push(build_frame("1", "01", 235, decimals=1))  # 상단 표시값이 23.5 °C
    assert wait_until(app, lambda: win._n_good == 1)
    assert win.alert_stack.currentWidget() is win.mode_label and win.mode_label.isVisible()
    assert MODE_WARNING == "조도계가 조도 모드가 아닙니다. FUNCTION 버튼을 3초 눌러 LIgHt로 바꾸세요."
    assert MODE_WARNING in win.mode_label.text()
    assert "23.5 °C" in win.sub_label.text()  # 온도 줄에만 표시
    assert win.value_label.text() == "—" and win.unit_label.text() == ""  # 큰 숫자에는 쓰지 않는다
    assert len(win._series) == 0  # 그래프와 통계에 넣지 않는다
    assert "—" in win.stats_label.text()
    assert win._recorder is not None and win._recorder.rows == 0  # CSV에도 넣지 않는다

    win.add_mark()  # 이때 누른 지점 기록에는 조도값을 붙이지 않는다
    assert "값 없음: 조도 모드 아님" in win.mark_list.item(0).text()

    source.push(build_frame("1", "02", 743, decimals=1))  # °F도 같다
    assert wait_until(app, lambda: win._n_good == 2)
    assert "74.3 °F" in win.sub_label.text() and len(win._series) == 0
    pump(app, 0.4)  # 주기 갱신이 돌아도 경고가 남아 있어야 한다
    assert win.alert_stack.currentWidget() is win.mode_label
    assert win.log_text().count("상단 표시값의 단위가 온도") == 1

    source.push(LUX)  # 조도 모드로 돌아오면 경고가 사라지고 다시 기록한다
    assert wait_until(app, lambda: len(win._series) == 1)
    assert win.alert_stack.currentWidget() is not win.mode_label
    assert win.value_label.text() == "345.6"
    assert (win._recorder.lux_rows, win._recorder.mark_rows) == (1, 1)
    rows = read_rows(win.record_path)
    # v1.2: 지점 메모는 다음 조도 행에 붙지 않고, 누른 시각에 따로 한 행으로 남는다
    assert [r[2:5] for r in rows[1:]] == [["", "", "지점 1"], ["345.6", "LUX", ""]]


def test_unknown_unit_code_is_still_displayed_and_recorded(app, make_window):
    win, source = make_window()
    source.push(build_frame("1", "99", 500))
    assert wait_until(app, lambda: win._n_good == 1)
    assert len(win._series) == 0  # v1.2: LUX가 아니므로 그래프와 통계에는 넣지 않는다
    assert win.unit_label.text() == "code 99" and win.value_label.text() == "500"
    assert win.alert_stack.currentWidget() is not win.mode_label
    assert read_rows(win.record_path)[1][2:4] == ["500", "code 99"]


# ================================================= 3. 제어선 기본값과 조합 시험


def test_fresh_default_is_dtr_on_rts_off_and_saved_values_are_kept(tmp_path):
    fresh = AppSettings(str(tmp_path / "fresh.ini"))
    assert (fresh.dtr, fresh.rts) == (True, False)

    # v1.0에서 저장해 둔 값(둘 다 켬)은 건드리지 않는다
    ini = tmp_path / "old.ini"
    ini.write_text("[serial]\ndtr=true\nrts=true\n", encoding="utf-8")
    old = AppSettings(str(ini))
    assert (old.dtr, old.rts) == (True, True)

    ini2 = tmp_path / "old2.ini"
    ini2.write_text("[serial]\ndtr=false\nrts=false\n", encoding="utf-8")
    old2 = AppSettings(str(ini2))
    assert (old2.dtr, old2.rts) == (False, False)


def run_line_test(app, win, action):
    """시험 창이 끝나면 action(dialog)을 실행한다. (창, 반환값)을 돌려준다."""
    seen = {}

    def hook(dialog):
        seen["dialog"] = dialog
        timer = QTimer(dialog)
        timer.setInterval(20)

        def poll():
            if dialog.finished_test:
                timer.stop()
                seen["results"] = list(dialog.results)
                seen["selected"] = dialog.selected_row()
                seen["status"] = dialog.status.text()
                action(dialog)

        timer.timeout.connect(poll)
        timer.start()

    chosen = win.run_line_test(dwell_ms=340, settle_ms=120, dialog_hook=hook)
    return seen, chosen


def test_line_test_finds_the_working_combination_and_saves_it(app, make_window):
    win, source = make_window(auto_record=False)
    assert (win.settings.dtr, win.settings.rts) == (True, False)
    source.respond_to = (True, True)  # 이 케이블은 DTR·RTS 둘 다 켜야 값이 나온다고 가정

    seen, chosen = run_line_test(app, win, lambda dialog: dialog.btn_save.click())

    assert source.lines[:4] == COMBOS == [(True, False), (True, True), (False, True), (False, False)]
    good = [r[0] for r in seen["results"]]
    assert good[1] > 0 and good[0] == good[2] == good[3] == 0
    assert seen["selected"] == 1  # 수신된 조합이 미리 골라져 있다
    assert chosen == (True, True)
    assert (win.settings.dtr, win.settings.rts) == (True, True)
    assert AppSettings(win.settings.file_name).rts is True  # 파일에 저장됐다
    assert source.lines[-1] == (True, True)  # 고른 조합이 포트에 적용된 채로 끝난다
    assert "RTS 켬" in win.status_label.text()
    assert "제어선 시험 결과를 설정에 저장했습니다" in win.log_text()


def test_line_test_user_can_pick_another_row(app, make_window):
    win, source = make_window(auto_record=False)
    source.respond_to = (True, True)

    def pick_last(dialog):
        dialog.table.selectRow(3)
        dialog.btn_save.click()

    _seen, chosen = run_line_test(app, win, pick_last)
    assert chosen == (False, False)
    assert (win.settings.dtr, win.settings.rts) == (False, False)


def test_line_test_closed_without_saving_restores_lines(app, make_window):
    win, source = make_window(auto_record=False, dtr=False, rts=True)
    source.respond_to = (True, False)
    seen, chosen = run_line_test(app, win, lambda dialog: dialog.btn_close.click())
    assert chosen is None
    assert (win.settings.dtr, win.settings.rts) == (False, True)  # 설정은 그대로
    assert source.lines[-1] == (False, True)  # 포트도 원래대로
    assert [r[0] > 0 for r in seen["results"]] == [True, False, False, False]


def test_line_test_reports_when_nothing_is_received(app, make_window):
    win, source = make_window(auto_record=False)
    source.respond_to = (None, None)  # 어떤 조합에도 응답하지 않는다
    seen, chosen = run_line_test(app, win, lambda dialog: dialog.btn_close.click())
    assert chosen is None
    assert all(r == (0, 0, 0) for r in seen["results"])
    assert seen["selected"] is None
    assert "어느 조합에서도 데이터가 들어오지 않았습니다" in seen["status"]
    assert not seen["dialog"].btn_save.isEnabled()


def test_line_test_needs_a_connection(app, make_window):
    win, source = make_window(connect=False)
    ok, note = win.line_test_available()
    assert not ok and "연결" in note
    assert win.run_line_test() is None
    dialog = SettingsDialog(win.settings, win, line_test=None, line_test_note=note)
    assert not dialog.btn_line_test.isEnabled()
    dialog.deleteLater()


def test_line_test_is_disabled_in_simulator_mode(app, sim_window):
    assert wait_until(app, lambda: sim_window._link_up)
    ok, note = sim_window.line_test_available()
    assert not ok and "시뮬레이터" in note
    assert sim_window.run_line_test() is None


def test_settings_dialog_has_working_line_test_button_when_connected(app, make_window):
    win, source = make_window(auto_record=False)
    ok, note = win.line_test_available()
    assert ok
    calls = []
    dialog = SettingsDialog(
        win.settings, win, line_test=lambda parent: calls.append(parent) or (False, True),
        line_test_note=note,
    )
    assert dialog.btn_line_test.isEnabled()
    assert (dialog.dtr_check.isChecked(), dialog.rts_check.isChecked()) == (True, False)
    dialog.btn_line_test.click()
    assert calls == [dialog]
    # 시험에서 고른 조합이 체크박스에도 반영된다
    assert (dialog.dtr_check.isChecked(), dialog.rts_check.isChecked()) == (False, True)
    dialog.deleteLater()


# ============================================================ 4. 기록 빠뜨림 방지


def test_recording_starts_automatically_when_connected(app, make_window, tmp_path):
    win, source = make_window()
    assert win.settings.auto_record is True  # 기본값
    path = win.record_path
    assert path is not None and path.parent == tmp_path / "기록"
    assert "■" in win.btn_record.text()
    source.push(LUX)
    assert wait_until(app, lambda: win._recorder.rows == 1)
    pump(app, 0.4)
    assert not win.record_warn.isVisible()

    win.disconnect_device()  # 자동 기록이면 해제할 때 기록도 정지한다
    assert win.record_path is None
    assert len(read_rows(path)) == 2


def test_auto_reconnect_does_not_restart_recording_the_user_stopped(app, make_window):
    win, source = make_window()
    win.stop_record()
    source.push(OSError("케이블 빠짐"))
    assert wait_until(app, lambda: source.opens == 2 and win._link_up, timeout=5.0)
    pump(app, 0.2)
    assert win.record_path is None


def test_warning_when_receiving_without_recording(app, make_window):
    win, source = make_window(auto_record=False)
    assert win.record_path is None  # 자동 기록을 끄면 스스로 시작하지 않는다
    pump(app, 0.4)
    assert not win.record_warn.isVisible()  # 아직 값이 들어오지 않았다

    source.push(LUX)
    assert wait_until(app, lambda: win.record_warn.isVisible(), timeout=3.0)
    assert win.record_warn.text() == NOT_RECORDING_WARNING
    assert "수신 중이지만 기록하고 있지 않습니다" in NOT_RECORDING_WARNING

    win.start_record()
    assert not win.record_warn.isVisible()
    win.stop_record()
    source.push(LUX)
    assert wait_until(app, lambda: win.record_warn.isVisible(), timeout=3.0)

    win.disconnect_device()
    assert not win.record_warn.isVisible()  # 수신 중이 아니면 보이지 않는다


def test_auto_record_setting_is_saved_by_the_settings_dialog(app, make_window):
    win, _source = make_window(connect=False)
    dialog = SettingsDialog(win.settings, win)
    assert dialog.auto_record_check.isChecked()
    assert "연결되면 자동으로 기록 시작" in dialog.auto_record_check.text()
    dialog.auto_record_check.setChecked(False)
    dialog.accept()
    assert AppSettings(win.settings.file_name).auto_record is False


# ============================================================ 5. CSV 밀리초


def test_csv_has_millisecond_column_from_receive_time(app, make_window):
    win, source = make_window()
    for _ in range(3):
        source.push(LUX)
        pump(app, 0.05)
    assert wait_until(app, lambda: win._recorder.rows == 3)
    path, raw_path = win.record_path, win.raw_path
    win.disconnect_device()
    rows = read_rows(path)
    assert rows[0][:2] == ["시각", "밀리초"]
    # 밀리초 열은 원본 바이트 로그에 찍힌 수신 시각과 같은 값이다
    stamps = [t for t, _data in read_raw_log(raw_path)]
    assert [r[0] for r in rows[1:]] == [t.strftime("%Y-%m-%d %H:%M:%S") for t in stamps]
    assert [int(r[1]) for r in rows[1:]] == [t.microsecond // 1000 for t in stamps]


# ====================================================== 6. SD 겹쳐 보기 성능


def write_big_sd(path, rows=30_000):
    base = datetime(2026, 12, 1, 0, 0, 0)
    lines = [
        f"{i + 1}\t{base + timedelta(seconds=i):%Y/%m/%d\t%H:%M:%S}\t{i % 2000:05d}\x00{i % 10}\tLUX".encode("latin-1")
        for i in range(rows)
    ]
    random.Random(1).shuffle(lines)  # 일부러 순서를 섞어, 불러올 때 정렬되는지 본다
    path.write_bytes(b"Place\tDate\tTime\tValue\tUnit\r" + b"\r".join(lines) + b"\r")
    return base


def test_sd_arrays_are_sorted_once_and_reused(app, make_window, tmp_path):
    win, _source = make_window(connect=False)
    base = write_big_sd(tmp_path / "LXC01001.XLS")
    assert win.load_sd_path(tmp_path / "LXC01001.XLS")

    times, values = win._sd_arrays()
    assert len(times) == len(values) == 30_000
    assert times[0] == base.timestamp() and bool((times[1:] > times[:-1]).all())  # 정렬됨
    assert values[0] == 0 and values[12345] == (12345 % 2000) * 10 + 5

    start = time.perf_counter()
    for _ in range(100):
        again = win._sd_arrays()
    elapsed = time.perf_counter() - start
    assert again[0] is times and again[1] is values  # 다시 만들지 않고 보관한 배열을 돌려준다
    # v1.0은 호출할 때마다 3만 행을 다시 정렬해 100번에 몇 초가 걸렸다.
    assert elapsed < 0.05, f"_sd_arrays() 100번에 {elapsed:.3f}초"

    # 시각 보정은 보관한 배열에 더하기만 한다
    win.sd_offset.setValue(90)
    shifted, same_values = win._sd_arrays()
    assert shifted[0] == base.timestamp() + 90 and shifted[-1] == times[-1] + 90
    assert same_values is values
    assert win._sd_bounds() == (shifted[0], shifted[-1])
    x, _y = win._sd_curve.getData()
    assert x[0] == shifted[0]
    win.sd_offset.setValue(0)
    assert win._sd_arrays()[0][0] == base.timestamp()


# ======================================================== 7. SD 값 해석 확인


def test_sd_nul_checkbox_reinterprets_values_and_load_is_logged(app, make_window, tmp_path):
    win, _source = make_window(connect=False)
    sd = tmp_path / "LXC01001.XLS"
    sd.write_bytes(
        b"Place\tDate\tTime\tValue\tUnit\r"
        b"1\t2026/12/01\t10:00:00\t00007\x001\tLUX\r"
        b"2\t2026/12/01\t10:00:01\t00008\x000\tLUX\r"
        b"3\t2026/12/01\t10:00:02\t00009\x005\tLUX\r"
        b"4\t2026/12/01\t10:00:03\t000100\tLUX\r"
    )
    assert not win.sd_nul_check.isChecked()  # 기본 해석은 지금대로
    assert win.load_sd_path(sd)
    assert list(win._sd_curve.getData()[1]) == [71, 80, 95, 100]
    assert "최소 71 · 최대 100" in win.sd_info.text()

    log = win.log_text()
    assert "SD 값 원본 1행: 30 30 30 30 37 00 31" in log
    assert "SD 값 원본 2행: 30 30 30 30 38 00 30" in log
    assert "SD 값 원본 3행: 30 30 30 30 39 00 35" in log
    assert "SD 값 원본 4행" not in log  # 처음 3행만
    assert "3/4행" in log and "6번째 자리 3행" in log

    win.sd_nul_check.setChecked(True)
    assert list(win._sd_curve.getData()[1]) == pytest.approx([7.1, 8.0, 9.5, 100])
    assert "최소 7.1 · 최대 100.0" in win.sd_info.text()

    win.sd_nul_check.setChecked(False)
    assert list(win._sd_curve.getData()[1]) == [71, 80, 95, 100]
    assert "최소 71 · 최대 100" in win.sd_info.text()


def test_sd_file_with_comma_decimals_loads(app, make_window, tmp_path):
    win, _source = make_window(connect=False)
    sd = tmp_path / "LXC01002.XLS"
    sd.write_bytes(
        b"Place\tDate\tTime\tValue\tUnit\r"
        b"1\t2026/12/01\t10:00:00\t00007,1\tLUX\r"
        b"2\t2026/12/01\t10:00:01\t00008,0\tLUX\r"
    )
    assert win.load_sd_path(sd)
    assert list(win._sd_curve.getData()[1]) == pytest.approx([7.1, 8.0])
    assert "0/2행" in win.log_text()
