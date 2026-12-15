"""시뮬레이터 모드로 메인 화면을 실제로 띄워 보는 통합 테스트 (화면 없이 실행)."""

import csv
import time

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pyqtgraph")

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from luxmon.app import create_application, install_exception_hooks  # noqa: E402
from luxmon.settings import AppSettings  # noqa: E402
from luxmon.ui.main_window import MainWindow  # noqa: E402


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


@pytest.fixture
def window(app, tmp_path):
    settings = AppSettings(str(tmp_path / "settings.ini"))
    settings.save_dir = str(tmp_path / "기록")
    win = MainWindow(settings, simulate=True, sim_interval=0.05)
    win.show()
    yield win
    win.close()
    app.processEvents()


def read_rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def test_live_display_graph_record_and_mark(app, window, tmp_path):
    # 실시간 표시
    assert wait_until(app, lambda: len(window._series) >= 5), "시뮬레이터 프레임이 들어오지 않음"
    assert window.unit_label.text() == "LUX"
    assert float(window.value_label.text().replace(",", "")) >= 0
    assert "마지막 수신" in window.last_label.text() and "—" not in window.last_label.text()
    assert not window.stale_label.isVisible()
    assert wait_until(app, lambda: "°C" in window.sub_label.text()), "온도 프레임이 표시되지 않음"

    # 그래프와 구간 통계
    x, y = window._curve.getData()
    assert len(x) == len(window._series) >= 5
    for key in ("1m", "5m", "30m", "all"):
        window.set_range(key)
        app.processEvents()
        assert window._range_buttons[key].isChecked()
    assert wait_until(app, lambda: "최소 <b>" in window.stats_label.text())

    # v1.1: 연결되면서 자동으로 기록이 시작되어 있다. 수동 조작을 시험하려고 먼저 정지한다.
    assert wait_until(app, lambda: window.record_path is not None), "자동 기록이 시작되지 않음"
    QTest.mouseClick(window.btn_record, Qt.MouseButton.LeftButton)
    assert window.record_path is None

    # 기록 + 지점 기록 (Space 단축키)
    QTest.mouseClick(window.btn_record, Qt.MouseButton.LeftButton)
    path = window.record_path
    assert path is not None and path.parent == tmp_path / "기록"
    assert wait_until(app, lambda: window._recorder.rows >= 3)

    window.memo_edit.setText("3층 복도")
    window.plot.setFocus()
    QTest.keyClick(window, Qt.Key.Key_Space)
    app.processEvents()
    QTest.mouseClick(window.btn_mark, Qt.MouseButton.LeftButton)
    assert [m for _t, m in window.marks] == ["3층 복도", "지점 2"]
    assert window.mark_list.count() == 2
    rows_at_mark = window._recorder.rows
    assert wait_until(app, lambda: window._recorder.rows >= rows_at_mark + 3)

    # 기록 중인 파일을 닫기 전에 읽어도 내용이 있어야 한다 (즉시 기록)
    assert len(read_rows(path)) >= 4

    QTest.mouseClick(window.btn_record, Qt.MouseButton.LeftButton)
    assert window.record_path is None

    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    rows = read_rows(path)
    assert rows[0] == ["시각", "밀리초", "조도값", "단위", "지점 메모", "원본 프레임"]
    data = rows[1:]
    assert len(data) >= 6
    assert all(0 <= int(r[1]) <= 999 for r in data)
    readings = [r for r in data if not r[4]]
    assert all(r[3] == "LUX" for r in readings)
    assert all(r[5].startswith("02 34 31 31 35") and r[5].endswith("0D") for r in readings)

    # v1.2: 지점은 메모만 있는 행으로 한 번에 한 행씩 남는다
    marks = [r for r in data if r[4]]
    assert [r[4] for r in marks] == ["3층 복도", "지점 2"]
    assert all(r[2] == r[3] == r[5] == "" for r in marks)
    points = read_rows(path.with_name(path.stem + "_points.csv"))
    assert [r[0] for r in points[1:]] == ["3층 복도", "지점 2"]
    assert all(r[4:] == ["LUX", "정상"] for r in points[1:])

    # 진단: 16진수 로그와 카운터
    assert "02 34 31 31 35" in window.log_text()
    assert window._n_good >= 5 and window._n_bad == 0

    # 그래프에 마우스를 올리면 가장 가까운 측정값을 보여 준다
    window.set_range("all")
    app.processEvents()
    center = window.plot.getPlotItem().sceneBoundingRect().center()
    window._on_mouse_moved((center,))
    assert "실시간" in window.hover_label.text() and "LUX" in window.hover_label.text()


def test_space_in_memo_field_types_a_space(app, window):
    window.activateWindow()
    window.memo_edit.setFocus()
    app.processEvents()
    QTest.keyClicks(window.memo_edit, "A B")
    assert window.memo_edit.text() == "A B"
    assert window.marks == []


def test_stale_warning_after_disconnecting_source(app, window, monkeypatch):
    assert wait_until(app, lambda: len(window._series) >= 2)
    window._tracker.base_interval = 0.2  # 경고 한계 5T = 1초
    # 프레임이 더 오지 않는 상황을 만든다: 입력원의 read를 빈 값만 돌려주게 바꾼다.
    monkeypatch.setattr(window._thread._source, "read", lambda: time.sleep(0.02) or b"")
    assert wait_until(app, lambda: window.stale_label.isVisible(), timeout=5.0)
    assert "수신 없음" in window.stale_label.text()


def test_noise_mode_counts_parse_failures(app, tmp_path):
    settings = AppSettings(str(tmp_path / "settings.ini"))
    settings.save_dir = str(tmp_path / "기록")
    win = MainWindow(settings, simulate=True, sim_interval=0.005, sim_noise=True)
    win.show()
    try:
        assert wait_until(app, lambda: win._n_bad >= 1 and win._n_noise >= 1, timeout=15.0)
        assert "파싱 실패" in win.log_text()
        assert win._n_good > 0
    finally:
        win.close()


def test_exception_in_slot_is_logged_and_app_survives(app, window):
    install_exception_hooks(window)
    QTimer.singleShot(0, lambda: 1 / 0)
    assert wait_until(app, lambda: "ZeroDivisionError" in window.log_text(), timeout=3.0)
    before = len(window._series)
    assert wait_until(app, lambda: len(window._series) > before), "예외 뒤에 수신이 멈춤"


def test_sd_overlay(app, window, tmp_path):
    sd = tmp_path / "LXC01001.XLS"
    sd.write_bytes(
        b"Place\tDate\tTime\tValue\tUnit\r"
        b"1\t2026/12/01\t10:00:00\t00007\x001\tLUX\r"
        b"2\t2026/12/01\t10:00:01\t00008\x000\tLUX\r"
        b"3\t2026/12/01\t10:00:02\t00009\x005\tLUX\r"
    )
    assert window.load_sd_path(sd)
    x, y = window._sd_curve.getData()
    assert list(y) == [71, 80, 95]
    assert window._range_buttons["sd"].isEnabled()
    assert window._range_key == "sd"  # 실시간 기록과 시간이 겹치지 않으므로
    assert "3행" in window.sd_info.text()

    window.sd_offset.setValue(60)
    x2, _ = window._sd_curve.getData()
    assert x2[0] - x[0] == pytest.approx(60)

    window.clear_sd()
    assert window._sd is None
    assert not window._range_buttons["sd"].isEnabled()


def test_no_reader_thread_is_started_after_close(app, tmp_path):
    """창을 띄우자마자 닫아도 예약된 자동 연결이 뒤늦게 스레드를 만들면 안 된다."""
    settings = AppSettings(str(tmp_path / "s.ini"))
    settings.save_dir = str(tmp_path / "기록")
    win = MainWindow(settings, simulate=True, sim_interval=0.05)
    win.show()
    win.close()
    for _ in range(20):
        app.processEvents()
        time.sleep(0.01)
    assert win._thread is None


def test_settings_are_restored(app, tmp_path):
    ini = str(tmp_path / "restore.ini")
    first = AppSettings(ini)
    first.port = "COM7"
    first.dtr = False
    first.rts = True
    first.save_dir = str(tmp_path / "out")
    first.range_key = "30m"
    first.sync()

    second = AppSettings(ini)
    assert (second.port, second.dtr, second.rts) == ("COM7", False, True)
    assert second.save_dir == str(tmp_path / "out")
    assert second.range_key == "30m"

    fresh = AppSettings(str(tmp_path / "fresh.ini"))
    # v1.1 기본값: DTR 켬 / RTS 끔, 자동 기록 켬, 원본 바이트 저장 켬
    assert (fresh.dtr, fresh.rts, fresh.auto_reconnect) == (True, False, True)
    assert (fresh.auto_record, fresh.raw_capture) == (True, True)
