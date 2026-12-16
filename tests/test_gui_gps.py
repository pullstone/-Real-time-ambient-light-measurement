"""GPS 화면 통합 테스트 (화면 없이, 가짜 입력원과 가짜 시계)."""

import csv
import queue
import time
from datetime import datetime, timedelta

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pyqtgraph")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QDialogButtonBox, QMessageBox  # noqa: E402

from luxmon.app import build_parser, create_application  # noqa: E402
from luxmon.gps import GPS_HEADER, UTC, build_nmea  # noqa: E402
from luxmon.protocol import build_frame  # noqa: E402
from luxmon.recorder import HEADER, POINT_HEADER  # noqa: E402
from luxmon.settings import AppSettings  # noqa: E402
from luxmon.sources import PortInfo  # noqa: E402
from luxmon.ui import main_window, settings_dialog  # noqa: E402
from luxmon.ui.main_window import MainWindow  # noqa: E402
from luxmon.ui.route_view import LIVE, LOADED, SD  # noqa: E402
from luxmon.ui.settings_dialog import SettingsDialog  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return create_application(["test"])


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


class Source:
    def __init__(self, name):
        self.name, self.q, self.opens, self.error = name, queue.Queue(), 0, None

    def open(self):
        if self.error is not None:
            raise self.error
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


def gga(n=0, quality=4, second=0):
    """n번째 지점의 GGA. 지점마다 위도가 0.0001도씩 올라간다."""
    if quality == 0:
        return build_nmea(f"GNGGA,0520{second:02d}.00,,,,,0,02,99.99,,,,,,")
    minutes = 30 + n * 0.006
    return build_nmea(f"GNGGA,0520{second:02d}.00,37{minutes:010.7f},N,12700.0000000,E,{quality},18,0.62,45.3,M,18.5,M,,")


class Rig:
    def __init__(self, app, folder, gps=True, start=True, **values):
        self.app, self.clock = app, Clock()
        self.lux_source, self.gps_source = Source("LUX"), Source("GPS")
        settings = AppSettings(str(folder / "settings.ini"))
        settings.save_dir = str(folder / "기록")
        for key, value in values.items():
            setattr(settings, key, value)
        self.win = MainWindow(
            settings, source_factory=lambda: self.lux_source, clock=self.clock,
            gps_source_factory=(lambda: self.gps_source) if gps else None,
        )
        self.gps = self.win.gps_panel
        self.win._retry_delay = self.gps._retry_delay = 0.05
        self.win.show()
        if start:
            self.win.connect_device()
            self.wait(lambda: self.win._link_up and (not gps or self.gps._link_up))

    def wait(self, condition, timeout=8.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.005)
        raise AssertionError("기다리던 상태가 되지 않음")

    def lux(self, value, at):
        self.clock.t = at
        target = self.win._n_good + 1
        self.lux_source.q.put(build_frame("1", "15", value))
        self.wait(lambda: self.win._n_good == target)

    def send_gps(self, data, at):
        self.clock.t = at
        before = self.win.gps_log_view.toPlainText()
        self.gps_source.q.put(data)
        self.wait(lambda: self.win.gps_log_view.toPlainText() != before)

    def at(self, t):
        self.clock.t = t
        self.win._on_tick()

    @property
    def state(self):
        return self.gps.state_label.text()

    @property
    def detail(self):
        return self.gps.detail_label.text()


@pytest.fixture
def rig(app, tmp_path):
    made = []

    def make(**kw):
        made.append(Rig(app, tmp_path, **kw))
        return made[-1]

    yield make
    for r in made:
        r.win.close()
    app.processEvents()


def rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def test_position_is_joined_to_each_lux_value(rig):
    r = rig()
    cont, pts = r.win.record_path, r.win.points_file_path
    r.lux(100, at=100.5)  # GPS 값이 아직 없음
    r.send_gps(gga(1), at=101.0)
    r.lux(200, at=101.5)  # 최신값
    r.send_gps(gga(2), at=102.0)
    r.lux(300, at=102.1)
    r.lux(400, at=103.9)
    r.win.memo_edit.setText("A")
    r.win.add_mark()
    r.lux(500, at=104.0)  # 정확히 2초 지남
    r.send_gps(gga(quality=0), at=105.0)
    r.lux(600, at=105.1)  # 위치 없음
    r.win.disconnect_device()

    got = rows(cont)
    assert got[0] == HEADER + GPS_HEADER
    lux_rows = [x for x in got[1:] if x[2]]
    assert [x[2] for x in lux_rows] == ["100", "200", "300", "400", "500", "600"]
    assert [x[6] for x in lux_rows] == ["", "37.50010000", "37.50020000", "37.50020000", "", ""]
    assert [x[7] for x in lux_rows] == ["", "127.00000000", "127.00000000", "127.00000000", "", ""]
    assert [x[9] for x in lux_rows] == ["", "4", "4", "4", "", "0"]
    assert not any(cell.startswith(("0.0", "-0.0")) for x in got[1:] for cell in x[6:8])
    # 지점 파일에는 확정한 표본을 받은 순간의 위치가 들어간다
    point = rows(pts)
    assert point[0] == POINT_HEADER + GPS_HEADER
    assert (point[1][3], point[1][6]) == ("400", "37.50020000")
    # 경로 보기에는 위치가 있는 값만 점으로 들어간다
    assert r.win.route_view.live.lux == [200.0, 300.0, 400.0]
    assert r.win.route_view.live.without_position == 3


def test_lux_only_works_as_before(rig):
    r = rig(gps=False)
    cont = r.win.record_path
    r.lux(100, at=100.5)
    assert "GPS 사용 안 함" in r.state and not r.gps.btn_connect.isEnabled()
    assert not r.gps.running and len(r.win.route_view.live) == 0
    r.win.disconnect_device()
    assert [len(x) for x in rows(cont)] == [6, 6]


def test_gps_trouble_never_stops_lux_recording(rig):
    r = rig()
    cont = r.win.record_path
    r.gps_source.error = OSError("다른 프로그램이 포트를 사용 중 (COM8)")
    r.gps_source.q.put(OSError("케이블 빠짐"))
    r.wait(lambda: "사용 중" in r.detail)
    r.lux(100, at=101.0)
    r.lux(110, at=102.0)
    assert r.win._link_up and [x[2] for x in rows(cont)[1:]] == ["100", "110"]


def test_status_line(rig):
    r = rig()
    r.at(100.5)
    assert "수신 대기" in r.state
    for quality, name in ((1, "일반"), (2, "DGPS"), (5, "RTK 부동"), (4, "RTK 고정")):
        r.send_gps(gga(quality=quality, second=quality), at=101.0 + quality / 10)
        r.at(r.clock.t)
        assert f"GPS {name}" in r.state
    assert "위성 18" in r.state and "HDOP 0.62" in r.state
    assert "37.50000000, 127.00000000" in r.state and "고도 45.3 m" in r.state
    assert "14:20:04 (한국) / 05:20:04 (UTC)" in r.detail and "날짜는 PC 기준" in r.detail
    r.at(r.clock.t + 2.0)  # 2초 지난 위치는 지금 위치처럼 보이지 않는다
    assert "37.5" not in r.state
    r.send_gps(gga(quality=0), at=104.0)
    r.at(104.0)
    assert "GPS 위치 없음" in r.state and "실외" in r.state and "0.0000" not in r.state


def test_no_data_warning_after_five_seconds(rig):
    r = rig()
    r.send_gps(gga(), at=101.0)
    r.at(105.9)
    assert "수신 없음" not in r.state
    r.at(106.0)
    assert "GPS 수신 없음" in r.state and "5초" in r.state
    r.send_gps(gga(second=9), at=107.0)
    r.at(107.0)
    assert "RTK 고정" in r.state


def test_wrong_speed_and_missing_position_sentences_are_explained(rig):
    r = rig()
    r.send_gps(b"\xf8\x80\x9c" * 10, at=101.0)
    r.at(106.0)
    assert "수신 없음" in r.state and "통신 속도" in r.detail
    r.send_gps(build_nmea("GNVTG,,T,,M,0.0,N,0.0,K,D"), at=107.0)
    r.at(107.0)
    assert "위치 문장 없음" in r.state and "NAV-PVT" in r.detail


def test_cable_pulled_and_reconnected(rig):
    r = rig()
    r.send_gps(gga(1), at=101.0)
    r.gps_source.error = OSError("장치 없음")
    r.gps_source.q.put(OSError("케이블 빠짐"))
    r.wait(lambda: not r.gps._link_up)
    r.lux(100, at=101.2)  # 1초도 안 지났지만 끊기기 전의 위치는 쓰지 않는다
    assert rows(r.win.record_path)[-1][6] == ""
    r.wait(lambda: "장치 없음" in r.gps._problem)
    time.sleep(0.3)  # 그사이 재시도가 여러 번 일어난다
    r.gps_source.error = None
    r.wait(lambda: r.gps._link_up)
    r.send_gps(gga(2, second=5), at=102.0)
    r.lux(110, at=102.1)
    assert rows(r.win.record_path)[-1][6] == "37.50020000"
    assert r.win.log_text().count("장치 없음") == 1  # 되풀이되는 재시도로 로그를 채우지 않는다


def test_connect_button_and_raw_tab(rig):
    r = rig(start=False)
    r.gps.btn_connect.click()
    r.wait(lambda: r.gps._link_up)
    assert not r.win._link_up and r.gps.btn_connect.text() == "GPS 해제"
    r.send_gps(gga() + gga()[:-4] + b"00\r\n", at=101.0)
    r.at(101.0)
    raw = r.win.gps_log_view.toPlainText()
    assert "$GNGGA" in raw and "체크섬 오류" in raw and "버린 문장 1" in r.detail
    assert "$GNGGA" not in r.win.log_text()
    assert r.win.log_tabs.tabText(1) == "GPS 원본"
    r.gps.btn_connect.click()
    assert not r.gps.running and "연결 안 됨" in r.state


def test_clock_difference_is_shown(rig):
    r = rig()
    utc = datetime.now(UTC) - timedelta(seconds=12)
    t = f"{utc:%H%M%S}.00"
    r.send_gps(build_nmea(f"GNRMC,{t},A,3730.0,N,12700.0,E,0.0,,{utc:%d%m%y},,,A,V")
               + build_nmea(f"GNGGA,{t},3730.0,N,12700.0,E,1,09,1.10,45.3,M,18.5,M,,"), at=101.0)
    r.at(101.0)
    assert "PC 시계가 GPS보다 12." in r.detail and "빠름" in r.detail and "PC 기준" not in r.detail


# ------------------------------------------------------------------ 포트와 설정


PORTS = [PortInfo("COM4", "u-blox GNSS", 0x1546, 0x01A9), PortInfo("COM9", "USB Serial Port", 0x0403, 0x6001)]


def test_settings_choose_gps_port(app, tmp_path, monkeypatch):
    monkeypatch.setattr(settings_dialog, "list_ports", lambda: PORTS[::-1])
    s = AppSettings(str(tmp_path / "s.ini"))
    assert (s.gps_port, s.gps_baudrate) == ("", 38400)
    dialog = SettingsDialog(s, lux_port="COM9")
    combo = dialog.gps_port_combo
    assert [combo.itemData(i) for i in range(combo.count())] == ["", "COM4", "COM9"]
    assert combo.itemText(1).startswith("◆ u-blox GPS")
    ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    combo.setCurrentIndex(2)  # 조도계와 같은 포트는 고를 수 없다
    assert not ok.isEnabled() and "조도계 포트" in dialog.gps_note.text()
    combo.setCurrentIndex(1)
    assert ok.isEnabled()
    dialog.gps_baud_combo.setCurrentIndex(dialog.gps_baud_combo.findData(115200))
    dialog.accept()
    again = AppSettings(str(tmp_path / "s.ini"))
    assert (again.gps_port, again.gps_baudrate) == ("COM4", 115200)
    monkeypatch.setattr(settings_dialog, "list_ports", lambda: [])
    assert "연결되어 있지 않음" in SettingsDialog(again).gps_port_combo.currentText()


def test_gps_port_is_not_taken_by_the_lux_meter(app, tmp_path, monkeypatch):
    ftdi_gps = [PortInfo("COM3", "USB Serial Port", 0x0403, 0x6015), *PORTS]
    monkeypatch.setattr(main_window, "list_ports", lambda: ftdi_gps)
    told = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: told.append(a[2]))
    s = AppSettings(str(tmp_path / "s.ini"))
    s.gps_port = "COM3"  # GPS가 FTDI 변환기를 쓰는 경우
    win = MainWindow(s)
    try:
        assert win.port_combo.currentData() == "COM9"
        win.port_combo.setCurrentIndex(win.port_combo.findData("COM3"))
        win.connect_device()
        assert win._thread is None and "GPS 포트로 정해져" in told[0]
    finally:
        win.close()


def test_turning_gps_on_while_recording_starts_a_new_file(rig, monkeypatch):
    r = rig(gps=False)
    first = r.win.record_path
    r.lux(100, at=101.0)
    made = []
    monkeypatch.setattr("luxmon.ui.gps_panel.SerialSource",
                        lambda port, **kw: made.append((port, kw)) or r.gps_source)
    r.win.settings.gps_port = "COM8"
    r.win._apply_gps_settings()
    r.wait(lambda: r.gps._link_up)
    assert made == [("COM8", {"dtr": True, "rts": True, "baudrate": 38400})]
    second = r.win.record_path
    assert second != first
    r.send_gps(gga(1), at=102.0)
    r.lux(200, at=102.1)
    assert [len(x) for x in rows(first)] == [6, 6]
    assert rows(second)[1][6] == "37.50010000"


# -------------------------------------------------------------------- 2단계


def walk(r, n=5):
    for i in range(n):
        r.send_gps(gga(i, second=i), at=101.0 + i)
        r.lux(100 * (i + 1), at=101.2 + i)


def test_route_view(rig):
    r = rig()
    view = r.win.route_view
    r.win.view_tabs.setCurrentWidget(view)
    walk(r)
    view._next_draw = 0
    view.refresh()
    x, y = view._dots.getData()
    assert len(x) == 5 and y[4] == pytest.approx(0.0004 * 110_990, rel=1e-3) and abs(x).max() < 1e-6
    colors = [b.color().lightness() for b in view._dots.data["brush"]]
    assert colors == sorted(colors, reverse=True) and colors[0] > colors[-1]  # 밝은 곳일수록 짙다
    assert view._bar.levels() == (100.0, 500.0)
    assert "점 5개" in view.count_label.text()
    # 경로 탭을 보고 있어도 Space로 지점을 찍을 수 있다
    r.win.memo_edit.setText("A")
    r.win.memo_edit.setFocus()
    r.win.add_mark()
    QTest.keyClick(r.win, Qt.Key.Key_Space)
    assert [m for _t, m in r.win.marks] == ["A", "지점 2"]


def test_loading_a_past_record(rig, tmp_path, monkeypatch):
    r = rig()
    path = r.win.record_path
    walk(r)
    r.win.disconnect_device()
    assert r.win.load_record_path(path)
    view = r.win.route_view
    assert view.source == LOADED and len(view.track(LOADED)) == 5
    assert view.track(LOADED).lat == pytest.approx(view.track(LIVE).lat, abs=1e-8)
    told = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: told.append(a[2]))
    assert not r.win.load_record_path(tmp_path / "없는파일.csv") and told


def sd_file(path, start, values):
    lines = [f"1\t{start + timedelta(seconds=i):%Y/%m/%d\t%H:%M:%S}\t{v}\tLUX" for i, v in enumerate(values)]
    path.write_bytes("\r".join(["Place\tDate\tTime\tValue\tUnit", *lines]).encode("latin-1") + b"\r")
    return path


def test_positions_are_attached_to_sd_records(rig, tmp_path):
    r = rig()
    base = datetime(2026, 12, 16, 14, 0, 0)
    # 수신 시각(PC)을 정해 둔 위치 다섯 개
    from luxmon.gps import GpsFix

    for i in range(5):
        r.gps.positions.append((base + timedelta(seconds=i)).timestamp(),
                               GpsFix("NMEA", 4, 37.5 + i / 10000, 127.0, 10.0, 18, 0.6, None))
    sd = sd_file(tmp_path / "LXC01001.XLS", base - timedelta(seconds=60), [10, 20, 30, 40, 50, 60, 70, 80])
    assert not r.win.btn_sd_gps.isEnabled()
    r.win.load_sd_path(sd)
    assert r.win.btn_sd_gps.isEnabled() and "LUX 8행 (위치 결합 0행)" in r.win.sd_info.text()
    r.win.sd_offset.setValue(60)  # 조도계 시계가 60초 느린 경우
    assert "LUX 8행 (위치 결합 6행)" in r.win.sd_info.text()  # 마지막 위치보다 2초 이상 뒤인 두 행은 빈칸
    track = r.win.route_view.track(SD)
    assert track.lux == [10, 20, 30, 40, 50, 60] and track.without_position == 2
    out = tmp_path / "out" / "sd_gps.csv"
    assert r.win.save_sd_gps(out)
    saved = rows(out)
    assert len(saved) == 9
    assert saved[2][:5] == ["2026-12-16 13:59:01", "2026-12-16 14:00:01", "20", "LUX", "37.50010000"]
    assert saved[8][2] == "80" and saved[8][4:] == [""] * 8
    r.win.clear_sd()
    assert len(r.win.route_view.track(SD)) == 0 and not r.win.btn_sd_gps.isEnabled()


# ------------------------------------------------------------------ 시뮬레이터


def test_simulator_records_positions(app, tmp_path):
    s = AppSettings(str(tmp_path / "s.ini"))
    s.save_dir = str(tmp_path)
    win = MainWindow(s, simulate=True, sim_interval=0.05, simulate_gps=True)
    win.show()
    try:
        end = time.monotonic() + 12
        while time.monotonic() < end and len(win.route_view.live) < 10:
            app.processEvents()
            time.sleep(0.005)
        path = win.record_path
        assert path.name.startswith("sim_lux_") and len(win.route_view.live) >= 10
    finally:
        win.close()
    got = [x for x in rows(path)[1:] if x[6]]
    assert len(got) >= 10 and all(37.51 < float(x[6]) < 37.53 and x[9] in "1245" for x in got)
    blank = [x for x in rows(path)[1:] if not x[6]]
    assert blank and all(x[2] for x in blank)  # 처음 몇 초(위치 없음)의 조도값도 기록된다


def test_simulator_option():
    args = build_parser().parse_args(["--simulate", "--sim-no-gps"])
    assert args.simulate and args.sim_no_gps
