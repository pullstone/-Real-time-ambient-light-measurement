"""프레임 분류와 표본 유효성 규칙 테스트 (순수 모듈, Qt 불필요)."""

import subprocess
import sys
from datetime import datetime, timedelta

import pytest

from luxmon.protocol import build_frame, parse_frame
from luxmon.validity import (
    Alert,
    FrameKind,
    SampleTracker,
    clamp_base_interval,
    classify,
    is_lux_unit_name,
)

T0 = datetime(2026, 12, 15, 14, 20, 30)


def reading(channel, code, digits=100, **kw):
    return parse_frame(build_frame(channel, code, digits, **kw))


LUX500 = reading("1", "15", 500)
LUX120 = reading("1", "15", 120)
FTCD = reading("1", "16", 46)
UNKNOWN = reading("1", "99", 7)
UPPER_TEMP = reading("1", "01", 235, decimals=1)
LOWER_TEMP = reading("2", "01", 235, decimals=1)
LOWER_OTHER = reading("2", "15", 9)


def feed(tracker, r, mono):
    return tracker.on_reading(r, mono, T0 + timedelta(seconds=mono))


@pytest.fixture
def tracker():
    t = SampleTracker()
    t.on_connected(0.0)
    return t


@pytest.mark.parametrize(
    "channel, code, kind",
    [
        ("1", "15", FrameKind.LUX),
        ("1", "01", FrameKind.UPPER_TEMP),
        ("1", "02", FrameKind.UPPER_TEMP),
        ("1", "16", FrameKind.UPPER_OTHER),
        ("1", "99", FrameKind.UPPER_OTHER),
        ("2", "01", FrameKind.LOWER_TEMP),
        ("2", "02", FrameKind.LOWER_TEMP),
        ("2", "15", FrameKind.LOWER_OTHER),
        ("2", "99", FrameKind.LOWER_OTHER),
        ("3", "15", FrameKind.OTHER_CHANNEL),
        ("0", "01", FrameKind.OTHER_CHANNEL),
    ],
)
def test_classify(channel, code, kind):
    assert classify(reading(channel, code)) is kind


def test_module_does_not_load_qt():
    """화면 없는 장치에서도 쓰므로, 규칙 모듈이 Qt를 끌어오면 안 된다."""
    code = (
        "import sys, luxmon.validity, luxmon.protocol, luxmon.recorder, luxmon.stats, luxmon.sdcard;"
        "sys.exit(any(m.startswith('PySide6') for m in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


# ---------------------------------------------------------------- 지점 유효 한계


@pytest.mark.parametrize("t", [0.2, 1.0, 1.7, 60.0])
def test_sample_is_usable_until_just_before_3t(tracker, t):
    tracker.base_interval = t
    feed(tracker, LUX500, 10.1)
    just_before = tracker.point(10.1 + 3 * t - 0.001)
    assert just_before.ok and just_before.sample.text == "500" and just_before.status == "정상"
    exactly = tracker.point(10.1 + 3 * t)
    assert not exactly.ok and exactly.status.startswith("값 없음: 표본 경과")


def test_age_reason_text(tracker):
    feed(tracker, LUX500, 10.0)
    assert tracker.point(13.2).status == "값 없음: 표본 경과 3.2초"


def test_point_result_is_fixed_once_taken(tracker):
    feed(tracker, LUX500, 1.0)
    taken = tracker.point(1.2)
    feed(tracker, LUX120, 2.0)
    feed(tracker, UPPER_TEMP, 2.1)
    assert taken.sample.text == "500" and taken.sample.time == T0 + timedelta(seconds=1)


def test_sample_age_uses_reader_time_not_arrival_order(tracker):
    """화면에 늦게 도착한 값은 받은 시각 기준으로 이미 오래된 값이다."""
    feed(tracker, LUX500, 1.0)
    assert not tracker.point(9.0).ok


# ------------------------------------------------------------------- 즉시 무효화


def test_reasons_without_a_sample():
    t = SampleTracker()
    assert t.point(0.0).status == "값 없음: 수신된 조도 없음"
    t.on_connected(0.0)
    assert t.point(0.1).status == "값 없음: 수신된 조도 없음"
    feed(t, LUX500, 1.0)
    t.on_link_lost()
    assert t.point(1.1).status == "값 없음: 연결 안 됨"
    t.on_connected(1.2)
    assert t.point(1.3).status == "값 없음: 재연결 후 조도 미수신"
    feed(t, LUX120, 1.4)
    assert t.point(1.5).sample.text == "120"


@pytest.mark.parametrize(
    "frame, reason",
    [(UPPER_TEMP, "조도 모드 아님"), (FTCD, "LUX 아님 (Ft-cd)"), (UNKNOWN, "LUX 아님 (code 99)")],
)
def test_upper_non_lux_invalidates_at_once_until_new_lux(tracker, frame, reason):
    feed(tracker, LUX500, 1.0)
    feed(tracker, frame, 1.1)
    assert tracker.point(1.1).status == f"값 없음: {reason}"
    feed(tracker, LOWER_TEMP, 1.2)  # 하단 프레임으로는 복구되지 않는다
    assert not tracker.point(1.2).ok
    feed(tracker, LUX120, 1.3)
    assert tracker.point(1.3).sample.text == "120"


@pytest.mark.parametrize("frame", [LOWER_TEMP, LOWER_OTHER, reading("3", "15")])
def test_other_frames_neither_refresh_nor_invalidate_lux(tracker, frame):
    feed(tracker, LUX500, 1.0)
    feed(tracker, frame, 3.5)
    assert tracker.last_frame_mono == 3.5
    assert tracker.point(3.9).sample.text == "500"
    assert not tracker.point(4.0).ok  # 하단 프레임이 유효 LUX 시각을 늘려 주지 않는다


def test_late_frame_after_disconnect_does_not_revive_the_sample(tracker):
    tracker.on_link_lost()
    assert feed(tracker, LUX500, 1.0) is FrameKind.LUX
    assert not tracker.point(1.0).ok


# ------------------------------------------------------------------------- 경고


def test_no_data_after_5t(tracker):
    assert tracker.alert(4.999) is Alert.NONE
    assert tracker.alert(5.0) is Alert.NO_DATA  # 연결만 되고 아무것도 안 옴
    feed(tracker, LUX500, 6.0)
    assert tracker.alert(10.999) is Alert.NONE
    assert tracker.alert(11.0) is Alert.NO_DATA


def test_lower_only_means_lux_is_stale_then_silence_means_no_data(tracker):
    feed(tracker, LUX500, 1.0)
    for m in range(2, 8):
        feed(tracker, LOWER_TEMP, float(m))
    assert tracker.alert(5.9) is Alert.NONE
    assert tracker.alert(7.0) is Alert.LUX_STALE
    assert tracker.alert(12.0) is Alert.NO_DATA  # 전부 끊기면 1순위로 올라간다
    feed(tracker, LUX120, 12.1)
    assert tracker.alert(12.2) is Alert.NONE


def test_upper_frames_have_priority_over_stale_lux(tracker):
    for m in range(1, 9):
        feed(tracker, UPPER_TEMP, float(m))
    assert tracker.alert(8.5) is Alert.WRONG_MODE
    for m in range(9, 16):
        feed(tracker, FTCD, float(m))
    assert tracker.alert(15.5) is Alert.NOT_LUX


def test_mode_warning_gives_way_when_only_lower_frames_remain(tracker):
    """상단 온도가 더는 들어오지 않으면 "수신 중"이 아니므로 조도 갱신 없음으로 바뀐다."""
    feed(tracker, UPPER_TEMP, 1.0)
    for m in range(2, 8):
        feed(tracker, LOWER_TEMP, float(m))
    assert tracker.alert(5.9) is Alert.WRONG_MODE
    assert tracker.alert(7.0) is Alert.LUX_STALE


def test_limits_follow_base_interval(tracker):
    feed(tracker, LUX500, 0.0)
    tracker.base_interval = 2.0
    assert (tracker.point_limit, tracker.stale_limit) == (6.0, 10.0)
    assert tracker.point(5.9).ok and tracker.alert(9.9) is Alert.NONE
    tracker.base_interval = 0.5  # 바꾸면 이미 받은 표본에도 바로 적용된다
    assert not tracker.point(1.5).ok and tracker.alert(2.5) is Alert.NO_DATA


def test_no_alert_while_disconnected():
    assert SampleTracker().alert(1000.0) is Alert.NONE


# ------------------------------------------------------------------------- 보조


@pytest.mark.parametrize(
    "value, expected",
    [(1, 1.0), ("2.5", 2.5), (0.01, 0.2), (999, 60.0), ("x", 1.0), (None, 1.0), (float("nan"), 1.0)],
)
def test_clamp_base_interval(value, expected):
    assert clamp_base_interval(value) == expected


def test_lux_unit_name():
    assert all(is_lux_unit_name(t) for t in ("LUX", "Lux", " lux "))
    assert not any(is_lux_unit_name(t) for t in ("", "Ft-cd", "code 15", "kLUX"))


def test_reconnect_alone_invalidates_the_sample(tracker):
    """끊김 통지를 받지 못하고 다시 연결됐다는 것만 알아도 이전 값은 버린다."""
    feed(tracker, LUX500, 1.0)
    tracker.on_connected(1.1)
    assert tracker.sample is None
    assert tracker.point(1.2).status == "값 없음: 재연결 후 조도 미수신"
