"""v1.2 수정 항목의 화면 통합 테스트 (화면 없이 실행).

수신 스레드와 화면이 함께 쓰는 단조 시계를 테스트가 직접 움직인다.
"""

import csv
import queue
import re
import time

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pyqtgraph")

from PySide6.QtWidgets import QMessageBox  # noqa: E402

from luxmon.app import create_application  # noqa: E402
from luxmon.protocol import build_frame  # noqa: E402
from luxmon.settings import AppSettings  # noqa: E402
from luxmon.ui.main_window import C_AXIS, C_INK, MainWindow  # noqa: E402
from luxmon.ui.settings_dialog import SettingsDialog  # noqa: E402

STAMP = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}$")


def lux(n):
    return build_frame("1", "15", n)


FTCD = build_frame("1", "16", 465, decimals=1)
UNKNOWN = build_frame("1", "99", 77)
UPPER_TEMP = build_frame("1", "01", 235, decimals=1)
LOWER_TEMP = build_frame("2", "01", 235, decimals=1)


@pytest.fixture(scope="module")
def app():
    return create_application(["test"])


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class Source:
    name = "TEST"

    def __init__(self):
        self.q = queue.Queue()
        self.opens = 0

    def open(self):
        self.opens += 1

    def read(self):
        try:
            item = self.q.get(timeout=0.02)
        except queue.Empty:
            return b""
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass

    def set_lines(self, dtr, rts):
        pass


class Rig:
    """가짜 입력원과 가짜 시계에 연결된 메인 화면."""

    def __init__(self, app, folder, **values):
        self.app, self.clock, self.source = app, Clock(), Source()
        settings = AppSettings(str(folder / "settings.ini"))
        settings.save_dir = str(folder / "기록")
        for key, value in values.items():
            setattr(settings, key, value)
        self.win = MainWindow(settings, source_factory=lambda: self.source, clock=self.clock)
        self.win._retry_delay = 0.05
        self.win.show()
        self.win.connect_device()
        self.wait(lambda: self.win._link_up)

    def wait(self, condition, timeout=8.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.005)
        raise AssertionError("기다리던 상태가 되지 않음")

    def send(self, *frames, at=None):
        """프레임들을 한 번에 읽히게 보내고 화면에 반영될 때까지 기다린다."""
        if at is not None:
            self.clock.t = at
        target = self.win._n_good + len(frames)
        self.source.q.put(b"".join(frames))
        self.wait(lambda: self.win._n_good == target)

    def at(self, t):
        self.clock.t = t
        self.win._on_tick()

    def reconnect(self):
        opens = self.source.opens
        self.source.q.put(OSError("케이블 빠짐"))
        self.wait(lambda: self.source.opens == opens + 1 and self.win._link_up)

    def mark(self, name):
        self.win.memo_edit.setText(name)
        self.win.add_mark()
        return self.win.mark_list.item(0).text()

    @property
    def alert(self):
        return self.win.alert_stack.currentWidget()


@pytest.fixture
def rig(app, tmp_path):
    rigs = []

    def make(**values):
        rigs.append(Rig(app, tmp_path, **values))
        return rigs[-1]

    yield make
    for r in rigs:
        r.win.close()
    app.processEvents()


def rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))[1:]


def value_is_dim(win):
    style = win.value_label.styleSheet()
    assert (C_AXIS in style) != (C_INK in style)
    return C_AXIS in style


# ================================================================== 1·2. 지점


def test_point_keeps_the_value_seen_when_pressed(rig):
    r = rig()
    r.send(lux(500), at=101.0)
    r.clock.t = 101.4
    text = r.mark("A")
    assert "A" in text and "500 LUX" in text and "미저장" not in text
    r.send(lux(120), at=102.0)
    r.at(103.0)

    assert "500 LUX" in r.win.mark_list.item(0).text() and "120" not in r.win.mark_list.item(0).text()
    (row,) = rows(r.win.points_file_path)
    assert row[0] == "A" and row[3:] == ["500", "LUX", "정상"]
    assert STAMP.match(row[1]) and STAMP.match(row[2]) and row[2] <= row[1]
    # 표본 수신 시각으로 연속 CSV에서 같은 행을 찾을 수 있다
    cont = rows(r.win.record_path)
    assert f"{cont[0][0]}.{int(cont[0][1]):03d}" == row[2] and cont[0][2:4] == ["500", "LUX"]
    # 연속 CSV: 500, 지점 A(메모 전용 행), 120
    assert [c[2:5] for c in cont] == [["500", "LUX", ""], ["", "", "A"], ["120", "LUX", ""]]


def test_one_press_is_one_row_in_each_file(rig):
    r = rig()
    r.send(lux(500), at=101.0)
    r.mark("A")
    assert len(rows(r.win.points_file_path)) == 1
    assert [c[4] for c in rows(r.win.record_path)].count("A") == 1
    r.mark("B")  # 같은 표본이라도 두 번 누르면 두 행
    points, cont = r.win.points_file_path, r.win.record_path
    assert [p[0] for p in rows(points)] == ["A", "B"]
    assert rows(points)[0][2:] == rows(points)[1][2:]
    r.send(lux(501), at=102.0)
    r.at(110.0)
    r.win._on_tick()
    assert "조도 2건 · 지점 2건" in r.win.record_info.text()
    r.win.disconnect_device()  # 닫을 때도 행이 더 생기지 않는다
    assert [p[0] for p in rows(points)] == ["A", "B"]
    assert [c[4] for c in rows(cont) if c[4]] == ["A", "B"]
    assert points.name == cont.stem + "_points.csv"


def test_point_boundary_at_3t(rig):
    r = rig()
    r.send(lux(500), at=101.0)
    r.clock.t = 103.999
    assert "500 LUX" in r.mark("직전")
    r.clock.t = 104.0
    assert "값 없음: 표본 경과 3.0초" in r.mark("정확히 3T")
    first, second = rows(r.win.points_file_path)
    assert first[3:] == ["500", "LUX", "정상"]
    assert second[2:] == ["", "", "", "값 없음: 표본 경과 3.0초"]


def test_old_value_is_not_used_after_reconnect(rig):
    r = rig()
    r.send(lux(500), at=101.0)
    r.reconnect()  # 시계를 움직이지 않았으므로 나이만 보면 아직 새 값이다
    assert "값 없음: 재연결 후 조도 미수신" in r.mark("재연결 직후")
    assert value_is_dim(r.win)
    r.send(lux(120), at=101.5)
    assert "120 LUX" in r.mark("새 값")
    assert not value_is_dim(r.win)
    assert [p[3] for p in rows(r.win.points_file_path)] == ["", "120"]


def test_point_reason_without_any_lux_and_unsaved_label(rig):
    r = rig(auto_record=False)
    assert "값 없음: 수신된 조도 없음" in r.mark("A") and "미저장" in r.win.mark_list.item(0).text()
    r.send(lux(500), at=101.0)
    text = r.mark("B")
    assert "500 LUX" in text and "미저장" in text
    r.win.disconnect_device()
    assert "값 없음: 연결 안 됨" in r.mark("C")


# =============================================================== 2-4. 저장 실패


def fail_sync(_f):
    raise OSError("디스크가 가득 참")


def test_only_point_file_fails(rig, monkeypatch):
    r = rig()
    r.send(lux(500), at=101.0)
    with monkeypatch.context() as m:
        m.setattr(r.win._points, "_sync", fail_sync)
        text = r.mark("실패")
    assert "지점 파일 저장 실패" in text and "500 LUX" in text
    assert "지점 파일 저장 실패" in r.win.log_text()
    # 연속 기록은 계속된다
    r.send(lux(501), at=102.0)
    assert r.win.record_path is not None
    assert [c[2:5] for c in rows(r.win.record_path)] == [["500", "LUX", ""], ["", "", "실패"], ["501", "LUX", ""]]
    # 파일이 다시 써지면 다음 지점부터 정상 저장된다. 실패한 행은 파일에 남지 않는다.
    assert "저장 실패" not in r.mark("다음")
    assert [p[0] for p in rows(r.win.points_file_path)] == ["다음"]
    r.win._on_tick()
    assert "지점 파일 저장 실패 1건" in r.win.record_info.text()


def test_point_file_cannot_be_created(rig, monkeypatch):
    from luxmon.recorder import PointRecorder

    with monkeypatch.context() as m:
        m.setattr(PointRecorder, "_sync", lambda self, f: fail_sync(f))
        r = rig()
        assert r.win.record_path is not None, "지점 파일을 못 만들어도 연속 기록은 시작해야 함"
        r.send(lux(500), at=101.0)
        assert "지점 파일 저장 실패" in r.mark("A")
    assert len(rows(r.win.record_path)) == 2
    assert "저장 실패" not in r.mark("B")  # 다시 만들 수 있게 되면 그때부터 저장한다
    assert [p[0] for p in rows(r.win.points_file_path)] == ["B"]


def test_only_continuous_file_fails(rig, monkeypatch):
    r = rig()
    r.send(lux(500), at=101.0)
    r.mark("A")
    cont, points = r.win.record_path, r.win.points_file_path
    monkeypatch.setattr(r.win._recorder, "_sync", fail_sync)
    r.send(lux(501), at=102.0)
    assert r.win.record_path is None and r.win.points_file_path is None  # 둘 다 닫는다
    assert "기록을 정지했습니다" in r.win.log_text() and "기록 오류로 정지" in r.win.record_info.text()
    assert len(rows(cont)) == 2 and [p[0] for p in rows(points)] == ["A"]
    r.send(lux(502), at=103.0)  # 수신과 화면은 계속된다
    assert r.win.value_label.text() == "502"
    assert "미저장" in r.mark("B")


def test_continuous_file_fails_while_marking(rig, monkeypatch):
    """지점 행은 결과 파일에 먼저 남고, 연속 파일 쓰기 실패로 기록이 정지한다."""
    r = rig()
    r.send(lux(500), at=101.0)
    points = r.win.points_file_path
    monkeypatch.setattr(r.win._recorder, "_sync", fail_sync)
    text = r.mark("A")
    assert "미저장" not in text and "저장 실패" not in text
    assert [p[0] for p in rows(points)] == ["A"]
    assert r.win.record_path is None


# ===================================================================== 3. 단위


def test_only_lux_is_aggregated(rig):
    r = rig()
    win = r.win
    axis = win.plot.getPlotItem().getAxis("left")
    r.send(lux(500), at=101.0)

    r.send(FTCD, at=101.5)
    assert (win.value_label.text(), win.unit_label.text()) == ("46.5", "Ft-cd")
    assert r.alert is win.not_lux_label and "LUX 아님 · 집계 제외" in win.not_lux_label.text()
    assert "값 없음: LUX 아님 (Ft-cd)" in r.mark("가")

    r.send(UNKNOWN, at=102.0)
    assert (win.value_label.text(), win.unit_label.text()) == ("77", "code 99")
    assert r.alert is win.not_lux_label and "code 99" in win.not_lux_label.text()
    assert "값 없음: LUX 아님 (code 99)" in r.mark("나")

    r.send(lux(120), at=102.5)
    assert (win.value_label.text(), win.unit_label.text()) == ("120", "LUX")
    assert r.alert is not win.not_lux_label
    r.mark("다")
    r.at(102.6)

    assert list(win._series.values) == [500, 120]
    assert list(win._curve.getData()[1]) == [500, 120]
    assert "최소 <b>120</b>" in win.stats_label.text() and "최대 <b>500</b>" in win.stats_label.text()
    assert "(2개)" in win.stats_label.text() and "LUX" in win.stats_label.text()
    assert axis.labelText == "조도 (LUX)"
    assert [p[3:5] for p in rows(win.points_file_path)] == [["", ""], ["", ""], ["120", "LUX"]]
    assert [c[2:4] for c in rows(win.record_path) if c[2]] == [
        ["500", "LUX"], ["46.5", "Ft-cd"], ["77", "code 99"], ["120", "LUX"],
    ]
    assert "조도 2건 · 지점 3건 · 타 단위 2건" in win.record_info.text()


SD_HEAD = b"Place\tDate\tTime\tValue\tUnit\r"


def test_sd_file_with_mixed_units(rig, tmp_path):
    r = rig()
    sd = tmp_path / "LXC01001.XLS"
    sd.write_bytes(
        SD_HEAD
        + b"1\t2026/12/01\t10:00:00\t000046\tFt-cd\r"
        + b"2\t2026/12/01\t10:00:01\t000500\tLUX\r"
        + b"3\t2026/12/01\t10:00:02\t000120\tLUX\r"
    )
    assert r.win.load_sd_path(sd)
    assert list(r.win._sd_curve.getData()[1]) == [500, 120]
    info = r.win.sd_info.text()
    assert "LUX 2행" in info and "제외 1행 (Ft-cd 1행)" in info and "최소 120 · 최대 500" in info
    assert "LUX가 아닌 1행을 제외" in r.win.log_text()


def test_sd_file_without_lux(rig, tmp_path, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: shown.append(a[2]))
    r = rig()
    sd = tmp_path / "LXC01001.XLS"
    sd.write_bytes(SD_HEAD + b"1\t2026/12/01\t10:00:00\t000046\tFt-cd\r")
    assert not r.win.load_sd_path(sd)
    assert "LUX 행이 하나도 없" in r.win.sd_info.text() and "LUX 행이 하나도 없" in r.win.log_text()
    assert len(shown) == 1 and r.win._sd is None
    r.win._on_tick()


# ===================================================================== 4. 경고


def test_alert_when_only_lower_frames_arrive_then_nothing(rig):
    r = rig()
    win = r.win
    r.send(lux(500), at=101.0)
    assert not value_is_dim(win)
    for t in (102.0, 103.0, 104.0, 105.0):
        r.send(LOWER_TEMP, at=t)
    r.at(105.9)
    assert r.alert is not win.lux_stale_label
    r.send(LOWER_TEMP, at=106.0)
    assert r.alert is win.lux_stale_label and "통신 중 · 조도 갱신 없음" in win.lux_stale_label.text()
    assert value_is_dim(win) and win.value_label.text() == "500"

    r.at(110.9)
    assert r.alert is win.lux_stale_label
    r.at(111.0)  # 마지막 하단 프레임에서 5T
    assert r.alert is win.stale_label and "수신 없음" in win.stale_label.text()

    r.send(LOWER_TEMP, at=111.5)  # 하단만으로는 정상 표시로 돌아가지 않는다
    assert r.alert is win.lux_stale_label and value_is_dim(win)
    r.send(lux(120), at=112.0)
    assert win.alert_stack.currentWidget() not in (win.stale_label, win.lux_stale_label)
    assert not value_is_dim(win) and win.value_label.text() == "120"


def test_mode_warning_beats_stale_lux(rig):
    r = rig()
    r.send(lux(500), at=101.0)
    for t in range(102, 110):
        r.send(UPPER_TEMP, at=float(t))
    assert r.alert is r.win.mode_label


# ===================================================================== 5. 하단


def test_lower_non_temperature_is_not_shown_as_temperature(rig):
    r = rig()
    r.send(LOWER_TEMP, at=101.0)
    before = r.win.sub_label.text()
    assert "23.5 °C" in before
    other = build_frame("2", "15", 888)
    for t in (101.1, 101.2, 101.3):
        r.send(other, at=t)
    r.send(build_frame("2", "77", 999), at=101.4)
    assert r.win.sub_label.text() == before
    log = r.win.log_text()
    assert log.count("하단 표시값의 단위가 온도가 아닙니다") == 2  # 코드마다 처음 한 번
    assert "단위 코드 15" in log and "단위 코드 77" in log
    assert len(r.win._series) == 0 and r.win._recorder.rows == 0


# ============================================================ 1-2. 기준 간격 설정


def test_base_interval_is_saved_and_applied_at_once(rig, monkeypatch):
    r = rig()
    win = r.win
    assert win.settings.base_interval == 1.0  # 기본값
    r.send(lux(500), at=101.0)
    r.at(106.0)
    assert r.alert is win.stale_label

    def accept_with_2s(dialog):
        assert (dialog.interval_spin.minimum(), dialog.interval_spin.maximum()) == (0.2, 60.0)
        dialog.interval_spin.setValue(2.0)
        assert "6초(3T)" in dialog.interval_note.text() and "10초(5T)" in dialog.interval_note.text()
        dialog.accept()
        return 1

    monkeypatch.setattr(SettingsDialog, "exec", accept_with_2s)
    win._open_settings()
    assert r.alert is not win.stale_label
    assert "500 LUX" in r.mark("5초 된 값")  # 한계가 6초로 늘었다
    assert AppSettings(win.settings.file_name).base_interval == 2.0


def test_out_of_range_base_interval_in_file_is_clamped(tmp_path):
    ini = tmp_path / "s.ini"
    ini.write_text("[timing]\nbase_interval=0.01\n", encoding="utf-8")
    assert AppSettings(str(ini)).base_interval == 0.2


# ================================================================= 7. 수신 간격


def test_interval_display_ignores_bundles_and_reconnect(rig):
    r = rig()
    win = r.win
    for t in (101.0, 102.0, 103.0):
        r.send(lux(500), at=t)
    r.send(lux(500), lux(501), at=104.0)  # 한 번에 읽힌 두 프레임
    r.send(LOWER_TEMP, at=104.5)  # 유효 LUX가 아닌 프레임은 세지 않는다
    r.clock.t = 400.0
    r.reconnect()
    r.send(lux(502), at=401.0)
    r.send(lux(503), at=403.0)
    win._on_tick()
    text = win.interval_label.text()
    assert "중앙값 <b>1.000초</b>" in text and "최소 1.000초 · 최대 2.000초" in text
    assert "간격 4개" in text and "묶음 수신 1회" in text
    assert "총 경과 시간 ÷ (프레임 수 − 1) 1.000초" in text  # (3 + 2)초 ÷ (4 + 1)

    win.btn_interval_reset.click()
    assert "중앙값 <b>—</b>" in win.interval_label.text() and "간격 0개" in win.interval_label.text()
    r.send(lux(504), at=410.0)
    r.send(lux(505), at=410.5)
    win._on_tick()
    assert "중앙값 <b>0.500초</b>" in win.interval_label.text()


# =================================================== 해제·종료 직전의 마지막 수신분


@pytest.mark.parametrize("how", ["disconnect_device", "close"])
def test_last_frames_before_stopping_reach_the_csv(rig, how):
    """수신 스레드가 이미 받은 프레임은 화면이 처리하기 전에 멈춰도 CSV에 남는다."""
    r = rig()
    r.send(lux(500), at=101.0)
    cont, raw = r.win.record_path, r.win.raw_path
    r.source.q.put(lux(120))
    end = time.monotonic() + 5
    while raw.read_text().count("\n") < 2 and time.monotonic() < end:
        time.sleep(0.01)  # 화면 이벤트는 돌리지 않는다: 프레임이 큐에만 있는 상태
    time.sleep(0.05)
    getattr(r.win, how)()
    r.app.processEvents()
    assert [c[2] for c in rows(cont)] == ["500", "120"]
