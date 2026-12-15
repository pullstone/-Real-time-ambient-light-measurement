"""원본 바이트 캡처 테스트 (v1.1 항목 1). Qt 불필요."""

import threading
from datetime import datetime

from luxmon.protocol import BadFrame, Noise, Reading, build_frame
from luxmon.rawlog import RawCapture, format_stamp, read_raw_log
from luxmon.reader import RawTap, run_reader

T0 = datetime(2026, 12, 15, 13, 5, 22, 123456)
FRAME = build_frame("1", "15", 3456, decimals=1)


class ScriptSource:
    """대본대로 동작하는 입력원. bytes → 반환, Exception → 발생, 끝나면 정지 요청."""

    name = "FAKE"

    def __init__(self, script, stop):
        self.script = list(script)
        self.stop = stop
        self.opens = 0

    def open(self):
        self.opens += 1

    def read(self):
        if not self.script:
            self.stop.set()
            return b""
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass

    def set_lines(self, dtr, rts):
        pass


def run(script, raw, **kwargs):
    stop = threading.Event()
    source = ScriptSource(script, stop)
    events, errors = [], []
    run_reader(
        source,
        lambda batch: events.extend(s.event for s in batch),
        lambda state, msg: None,
        stop,
        retry_delay=0.01,
        raw=raw,
        on_raw_error=errors.append,
        **kwargs,
    )
    return source, events, errors


# ------------------------------------------------------------------ 파일 형식


def test_line_format_is_time_with_milliseconds_tab_hex(tmp_path):
    cap = RawCapture(tmp_path / "raw.log")
    cap.open()
    cap.write(T0, b"\x02\x34\x0d")
    cap.close()
    assert (tmp_path / "raw.log").read_bytes() == b"2026-12-15 13:05:22.123\t02 34 0D\n"


def test_format_stamp_pads_milliseconds():
    assert format_stamp(datetime(2026, 1, 2, 3, 4, 5, 7000)) == "2026-01-02 03:04:05.007"
    assert format_stamp(datetime(2026, 1, 2, 3, 4, 5, 0)) == "2026-01-02 03:04:05.000"


def test_each_write_is_on_disk_immediately(tmp_path):
    """쓸 때마다 flush: 닫지 않아도 다른 핸들로 읽으면 내용이 있어야 한다."""
    cap = RawCapture(tmp_path / "raw.log")
    cap.open()
    cap.write(T0, b"\x01\x02")
    assert (tmp_path / "raw.log").read_bytes().count(b"\n") == 1
    cap.write(T0, b"\x03")
    assert (tmp_path / "raw.log").read_bytes().count(b"\n") == 2
    assert cap.bytes_written == 3
    cap.close()


def test_empty_data_writes_nothing_and_write_after_close_is_ignored(tmp_path):
    cap = RawCapture(tmp_path / "raw.log")
    cap.open()
    cap.write(T0, b"")
    cap.close()
    cap.close()  # 두 번 닫아도 안전
    cap.write(T0, b"\x01")  # 닫힌 뒤에는 조용히 무시
    assert (tmp_path / "raw.log").read_bytes() == b""


def test_creates_missing_folder_and_roundtrips(tmp_path):
    path = tmp_path / "새 폴더" / "raw.log"
    cap = RawCapture(path)
    cap.open()
    chunks = [FRAME[:5], FRAME[5:], bytes(range(256))]
    for i, chunk in enumerate(chunks):
        cap.write(T0.replace(second=i), chunk)
    cap.close()
    back = read_raw_log(path)
    assert [data for _t, data in back] == chunks
    assert back[0][0] == datetime(2026, 12, 15, 13, 5, 0, 123000)
    assert b"".join(data for _t, data in back) == b"".join(chunks)


# ------------------------------------------------- 수신 루프에서의 원본 바이트


def test_every_byte_is_captured_even_when_parsing_fails(tmp_path):
    """해석 여부와 관계없이, 받은 바이트가 받은 순서와 묶음 그대로 남아야 한다."""
    broken = bytearray(FRAME)
    broken[5] = ord("x")
    script = [b"\xff\xfe garbage", FRAME[:7], FRAME[7:], bytes(broken), b"\x02\x34\x31", b"\x00\x00"]
    cap = RawCapture(tmp_path / "raw.log")
    cap.open()
    _source, events, errors = run(script, RawTap(cap))
    cap.close()

    back = read_raw_log(cap.path)
    assert [data for _t, data in back] == script
    assert errors == []
    # 같은 바이트에서 해석 결과도 정상적으로 나온다
    assert sum(isinstance(e, Reading) for e in events) == 1
    assert sum(isinstance(e, BadFrame) for e in events) >= 1
    assert sum(isinstance(e, Noise) for e in events) >= 1


def test_capture_uses_the_same_timestamp_as_the_events(tmp_path):
    cap = RawCapture(tmp_path / "raw.log")
    cap.open()
    stop = threading.Event()
    stamped = []
    run_reader(
        ScriptSource([FRAME], stop),
        stamped.extend,
        lambda state, msg: None,
        stop,
        now=lambda: T0,
        raw=RawTap(cap),
    )
    cap.close()
    assert stamped[0].time == T0
    assert (tmp_path / "raw.log").read_text().startswith("2026-12-15 13:05:22.123\t02 34 31")


def test_same_file_continues_across_reconnect(tmp_path):
    cap = RawCapture(tmp_path / "raw.log")
    cap.open()
    source, events, _errors = run([FRAME, OSError("케이블 빠짐"), FRAME, FRAME], RawTap(cap))
    cap.close()
    assert source.opens == 2  # 한 번 끊겼다가 다시 열렸다
    assert [data for _t, data in read_raw_log(cap.path)] == [FRAME, FRAME, FRAME]
    assert sum(isinstance(e, Reading) for e in events) == 3


class FailingSink:
    def __init__(self, fail_from):
        self.calls = 0
        self.fail_from = fail_from

    def write(self, when, data):
        self.calls += 1
        if self.calls >= self.fail_from:
            raise OSError("디스크가 가득 참")


def test_write_error_turns_capture_off_but_reception_continues():
    sink = FailingSink(fail_from=2)
    tap = RawTap(sink)
    _source, events, errors = run([FRAME] * 5, tap)
    assert sum(isinstance(e, Reading) for e in events) == 5  # 수신은 끊기지 않는다
    assert len(errors) == 1 and "디스크" in str(errors[0])  # 오류는 한 번만 알린다
    assert sink.calls == 2  # 실패한 뒤에는 더 쓰지 않는다
    assert not tap.active


def test_no_capture_when_tap_is_empty_or_missing():
    tap = RawTap()
    _source, events, errors = run([FRAME, FRAME], tap)
    assert len(events) == 2 and errors == []
    _source, events, errors = run([FRAME], None)
    assert len(events) == 1


def test_sink_can_be_swapped_while_running(tmp_path):
    """화면의 체크박스로 수신 도중에 캡처를 켜고 끌 수 있어야 한다."""
    tap = RawTap()
    cap = RawCapture(tmp_path / "raw.log")
    cap.open()
    stop = threading.Event()

    class Source(ScriptSource):
        def read(self):
            n = len(self.script)
            if n == 3:
                tap.set(cap)  # 두 번째 묶음부터 캡처
            if n == 1:
                tap.set(None)  # 마지막 묶음은 캡처하지 않음
            return super().read()

    run_reader(
        Source([b"\x01", b"\x02", b"\x03", b"\x04"], stop),
        lambda batch: None,
        lambda state, msg: None,
        stop,
        raw=tap,
    )
    cap.close()
    assert [data for _t, data in read_raw_log(cap.path)] == [b"\x02", b"\x03"]


def test_file_size_seen_in_folder_listing_grows_while_open(tmp_path):
    """탐색기(폴더 목록)에서 봐도 기록 중인 파일의 크기가 늘어나 보여야 한다.

    Windows는 flush만 해서는 폴더 목록의 크기를 갱신하지 않아, 열려 있는 동안
    0바이트로 보인다. 쓸 때마다 fsync까지 해야 한다.
    """
    import os

    cap = RawCapture(tmp_path / "raw.log")
    cap.open()
    cap.write(T0, FRAME)
    listed = {entry.name: entry.stat().st_size for entry in os.scandir(tmp_path)}
    cap.close()
    assert listed["raw.log"] > 0
