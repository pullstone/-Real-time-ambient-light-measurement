"""수신 루프와 자동 재연결 테스트 (가짜 입력원 사용, Qt 불필요)."""

import threading
from datetime import datetime

from luxmon.protocol import BadFrame, Reading, build_frame
from luxmon.reader import LinkState, run_reader

FRAME_A = build_frame("1", "15", 1000, decimals=1)
FRAME_B = build_frame("1", "15", 2000, decimals=1)


class FakeSource:
    """대본대로 동작하는 입력원.

    script의 각 항목: bytes → 그대로 반환, Exception → read()에서 발생, None → 정지 요청.
    """

    name = "FAKE"

    def __init__(self, script, stop, open_failures=0):
        self.script = list(script)
        self.stop = stop
        self.open_failures = open_failures
        self.opens = 0
        self.closes = 0

    def open(self):
        self.opens += 1
        if self.open_failures > 0:
            self.open_failures -= 1
            raise OSError("포트 없음")

    def read(self):
        if not self.script:
            self.stop.set()
            return b""
        item = self.script.pop(0)
        if item is None:
            self.stop.set()
            return b""
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closes += 1

    def set_lines(self, dtr, rts):
        pass


def run(source, stop, **kwargs):
    events, states = [], []
    kwargs.setdefault("retry_delay", 0.01)
    run_reader(
        source,
        lambda batch: events.extend(batch),
        lambda state, msg: states.append((state, msg)),
        stop,
        **kwargs,
    )
    return events, states


def test_reads_frames_and_stamps_time():
    stop = threading.Event()
    fixed = datetime(2026, 12, 14, 9, 0, 0)
    source = FakeSource([FRAME_A, b"", FRAME_B, None], stop)
    events, states = run(source, stop, now=lambda: fixed)
    assert [e.event.text for e in events] == ["100.0", "200.0"]
    assert all(e.time == fixed for e in events)
    assert [s for s, _ in states] == [LinkState.CONNECTING, LinkState.CONNECTED, LinkState.STOPPED]
    assert source.closes >= 1


def test_reconnects_after_cable_pulled():
    """읽는 도중 예외(케이블 빠짐) → 다시 열어서 계속 수신한다."""
    stop = threading.Event()
    source = FakeSource([FRAME_A, OSError("장치가 제거됨"), FRAME_B, None], stop)
    events, states = run(source, stop)
    assert [e.event.text for e in events] == ["100.0", "200.0"]
    assert source.opens == 2
    kinds = [s for s, _ in states]
    assert kinds == [
        LinkState.CONNECTING,
        LinkState.CONNECTED,
        LinkState.RETRYING,
        LinkState.CONNECTING,
        LinkState.CONNECTED,
        LinkState.STOPPED,
    ]
    retry_message = states[2][1]
    assert "연결이 끊김" in retry_message and "장치가 제거됨" in retry_message


def test_keeps_retrying_when_port_cannot_be_opened():
    stop = threading.Event()
    source = FakeSource([FRAME_A, None], stop, open_failures=3)
    events, states = run(source, stop)
    assert source.opens == 4
    assert [e.event.text for e in events] == ["100.0"]
    assert [s for s, _ in states].count(LinkState.RETRYING) == 3
    assert "포트를 열 수 없음" in states[1][1]


def test_partial_frame_is_discarded_on_reconnect():
    """끊기기 직전의 반쪽 프레임이 재연결 뒤 첫 프레임과 섞이면 안 된다."""
    stop = threading.Event()
    source = FakeSource([FRAME_A[:9], OSError("끊김"), FRAME_B, None], stop)
    events, _ = run(source, stop)
    assert [type(e.event) for e in events] == [Reading]
    assert events[0].event.text == "200.0"
    assert not any(isinstance(e.event, BadFrame) for e in events)


def test_fails_without_auto_reconnect():
    stop = threading.Event()
    source = FakeSource([FRAME_A, OSError("끊김"), FRAME_B, None], stop)
    events, states = run(source, stop, auto_reconnect=False)
    assert [e.event.text for e in events] == ["100.0"]
    assert states[-1][0] == LinkState.FAILED
    assert source.opens == 1


def test_stop_during_retry_wait_returns_promptly():
    stop = threading.Event()
    source = FakeSource([], stop, open_failures=10**6)
    done = threading.Event()

    def target():
        run(source, stop, retry_delay=30.0)
        done.set()

    t = threading.Thread(target=target, daemon=True)
    t.start()
    stop.set()
    assert done.wait(2.0), "정지 요청 후에도 재연결 대기에서 빠져나오지 못함"


def test_monotonic_time_is_stamped_by_the_reader_right_after_read():
    """mono는 바이트를 읽은 직후에 찍는다. 한 번에 읽힌 프레임들은 같은 값을 갖는다."""
    stop = threading.Event()
    ticks = iter([1.0, 2.0, 3.5])
    source = FakeSource([FRAME_A[:5], FRAME_A[5:], b"", FRAME_B + FRAME_A, None], stop)
    events, _ = run(source, stop, mono=lambda: next(ticks))
    # 첫 조각(1.0)이 아니라 프레임이 완성된 읽기(2.0)의 시각이다
    assert [e.mono for e in events] == [2.0, 3.5, 3.5]
