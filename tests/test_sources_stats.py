"""시뮬레이터, 포트 표시, 구간 통계 테스트."""

import time

import numpy as np
import pytest

from luxmon.protocol import BadFrame, FrameAssembler, Noise, Reading
from luxmon.sources import PortInfo, SimSource, sort_ports
from luxmon.stats import TimeSeries, interval_stats, window_stats

# ------------------------------------------------------------------ 시뮬레이터


def drain(source, seconds):
    asm = FrameAssembler()
    events = []
    source.open()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        events += asm.feed(source.read())
    source.close()
    return asm, events


def test_simulator_frames_parse_cleanly():
    asm, events = drain(SimSource(interval=0.02, seed=1, temp_every=3), 0.8)
    readings = [e for e in events if isinstance(e, Reading)]
    assert asm.bad_frames == 0 and asm.noise_bytes == 0
    assert len([r for r in readings if r.is_main]) >= 10
    assert any(r.is_sub and r.unit == "°C" for r in readings)
    # v1.2: 실물의 LUX처럼 소수점 없는 정수
    main = [r for r in readings if r.is_main]
    assert all(r.unit == "LUX" and r.decimals == 0 and r.value >= 0 for r in main)
    assert all("." not in r.text for r in main)


def test_simulator_noise_mode_produces_bad_frames_and_noise():
    asm, events = drain(SimSource(interval=0.005, noise=True, seed=7), 1.5)
    assert asm.good_frames > 20
    assert any(isinstance(e, BadFrame) for e in events)
    assert any(isinstance(e, Noise) for e in events)


def test_simulator_read_requires_open():
    with pytest.raises(OSError):
        SimSource().read()


# -------------------------------------------------------------------- 포트 표시


def test_ftdi_port_is_marked():
    ftdi = PortInfo("COM5", "USB Serial Port (COM5)", vid=0x0403, pid=0x6001)
    other = PortInfo("COM1", "통신 포트 (COM1)")
    assert ftdi.is_ftdi and not other.is_ftdi
    assert ftdi.label.startswith("★ FTDI")
    assert "0403:6001" in ftdi.label
    assert "★" not in other.label
    assert other.label.startswith("COM1")


def test_ports_sorted_ftdi_first_then_by_number():
    ports = [
        PortInfo("COM10", "a"),
        PortInfo("COM3", "b"),
        PortInfo("COM12", "c", vid=0x0403, pid=0x6001),
        PortInfo("COM4", "d", vid=0x0403, pid=0x6001),
        PortInfo("COM2", "e", vid=0x1A86, pid=0x7523),
    ]
    assert [p.device for p in sort_ports(ports)] == ["COM4", "COM12", "COM2", "COM3", "COM10"]


# -------------------------------------------------------------------- 구간 통계


def test_window_stats():
    t = np.array([0, 10, 20, 30, 40], dtype=float)
    v = np.array([5, 1, 9, 3, 7], dtype=float)
    s = window_stats(t, v, 10, 30)
    assert (s.count, s.minimum, s.maximum) == (3, 1, 9)
    assert s.mean == pytest.approx(13 / 3)
    whole = window_stats(t, v)
    assert (whole.count, whole.minimum, whole.maximum, whole.mean) == (5, 1, 9, 5)
    assert window_stats(t, v, 100, 200) is None
    assert window_stats(np.array([]), np.array([])) is None


def test_time_series_grows_past_capacity():
    series = TimeSeries(capacity=4)
    for i in range(1000):
        series.append(float(i), float(i * 2))
    assert len(series) == 1000
    assert series.times[-1] == 999 and series.values[-1] == 1998
    s = series.stats(990, None)
    assert (s.count, s.minimum, s.maximum) == (10, 1980, 1998)
    series.clear()
    assert len(series) == 0 and series.stats() is None


# ---------------------------------------------------------- v1.2: 수신 간격


def test_interval_stats_single_link():
    s = interval_stats([[10.0, 11.0, 12.5, 13.5]])
    assert (s.frames, s.count, s.bundles) == (4, 3, 0)
    assert (s.median, s.minimum, s.maximum) == (1.0, 1.0, 1.5)
    assert s.per_frame == pytest.approx(3.5 / 3)  # 총 경과 시간 ÷ (프레임 수 − 1)


def test_bundled_frames_do_not_enter_the_median():
    # 2초마다 두 프레임씩 한꺼번에 읽힌 경우
    s = interval_stats([[0.0, 0.0, 2.0, 2.0, 4.0, 4.0]])
    assert s.bundles == 3 and s.count == 2
    assert (s.median, s.minimum, s.maximum) == (2.0, 2.0, 2.0)
    assert s.per_frame == pytest.approx(4.0 / 5)
    # 셋이 한꺼번에 읽혀도 묶음 하나다
    assert interval_stats([[0.0, 1.0, 1.0, 1.0, 2.0]]).bundles == 1


def test_gap_across_reconnect_is_not_counted():
    s = interval_stats([[0.0, 1.0, 2.0], [], [500.0, 501.0], [900.0]])
    assert (s.frames, s.count) == (6, 3)
    assert (s.median, s.minimum, s.maximum) == (1.0, 1.0, 1.0)
    assert s.per_frame == pytest.approx(1.0)


@pytest.mark.parametrize("segments", [[], [[]], [[5.0]], [[5.0], [9.0]]])
def test_interval_stats_without_enough_frames(segments):
    s = interval_stats(segments)
    assert s.count == 0 and s.bundles == 0
    assert s.median is s.minimum is s.maximum is s.per_frame is None
