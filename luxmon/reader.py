"""수신 루프와 자동 재연결.

run_reader()는 Qt 없이 동작하는 순수 Python 루프이고, ReaderThread는 그것을
별도 스레드에서 돌리며 결과를 Qt 시그널로 화면에 전달한다.
"""

from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Callable

from .protocol import Event, FrameAssembler

RETRY_DELAY = 2.0

# 표본 나이와 수신 간격을 재는 단조 시계. 수신 스레드와 화면이 반드시 같은 시계를 써야 한다.
# time.monotonic()은 Windows의 Python 3.12에서 눈금이 약 16ms로 거칠어, 간격 측정용으로는
# 같은 단조 시계이면서 더 촘촘한 perf_counter를 쓴다.
mono_clock = time.perf_counter


class LinkState(str, Enum):
    CONNECTING = "connecting"  # 포트를 여는 중
    CONNECTED = "connected"  # 포트가 열림
    RETRYING = "retrying"  # 끊겨서 다시 시도하는 중
    FAILED = "failed"  # 오류로 종료 (자동 재연결 꺼짐)
    STOPPED = "stopped"  # 사용자가 해제함


@dataclass(frozen=True)
class Stamped:
    """PC 수신 시각이 붙은 이벤트."""

    time: datetime  # 실제 시각: 파일과 화면 표시용
    event: Event
    mono: float = 0.0  # 단조 시계 값(초): 표본 나이와 수신 간격 계산용. 수신 스레드가 찍는다


class RawTap:
    """원본 바이트를 내보낼 곳. 수신 중에도 화면 쪽에서 바꿔 끼울 수 있다.

    sink는 write(when, data) 메서드를 가진 객체(RawCapture)다. 쓰기에 실패하면
    sink를 떼어 내 캡처만 끄고, 수신은 계속하게 한다.
    """

    def __init__(self, sink=None) -> None:
        self._sink = sink

    @property
    def active(self) -> bool:
        return self._sink is not None

    def set(self, sink) -> None:
        self._sink = sink

    def write(self, when: datetime, data: bytes) -> Exception | None:
        """sink에 쓴다. 실패하면 sink를 떼고 그 예외를 돌려준다 (던지지 않는다)."""
        sink = self._sink
        if sink is None:
            return None
        try:
            sink.write(when, data)
        except Exception as exc:
            self._sink = None
            return exc
        return None


def run_reader(
    source,
    on_events: Callable[[list[Stamped]], None],
    on_state: Callable[[LinkState, str], None],
    stop: threading.Event,
    *,
    auto_reconnect: bool = True,
    retry_delay: float = RETRY_DELAY,
    now: Callable[[], datetime] = datetime.now,
    mono: Callable[[], float] = mono_clock,
    raw: RawTap | None = None,
    on_raw_error: Callable[[Exception], None] | None = None,
    assembler=None,
) -> None:
    """stop이 설정될 때까지 source에서 읽어 프레임 이벤트를 전달한다.

    포트를 열지 못하거나 읽는 도중 오류가 나면(케이블이 빠진 경우 등)
    retry_delay초마다 다시 열기를 시도한다.

    raw가 주어지면 받은 바이트를 해석하기 전에 그대로 내보낸다. 재연결해도
    같은 raw에 이어 쓴다. 내보내기에 실패하면 on_raw_error를 한 번 부르고
    수신은 계속한다.

    실제 시각(now)과 단조 시계(mono)는 바이트를 읽은 직후에 한 번씩 찍는다. 한 번에
    읽혀 함께 완성된 프레임들은 두 값이 모두 같다.

    assembler는 바이트를 이벤트로 바꾸는 객체(feed, reset)다. 주지 않으면 조도계
    프레임을 조립하고, GPS를 읽을 때는 gps.GpsDecoder를 준다.
    """
    if assembler is None:
        assembler = FrameAssembler()

    while not stop.is_set():
        on_state(LinkState.CONNECTING, source.name)
        try:
            source.open()
        except Exception as exc:
            source.close()
            message = f"포트를 열 수 없음: {exc}"
        else:
            on_state(LinkState.CONNECTED, source.name)
            assembler.reset()
            try:
                while not stop.is_set():
                    data = source.read()
                    if not data:
                        continue
                    stamp, tick = now(), mono()
                    if raw is not None:
                        # 해석 여부와 무관하게, 해석기에 넣기 전의 바이트를 그대로 남긴다.
                        error = raw.write(stamp, data)
                        if error is not None and on_raw_error is not None:
                            on_raw_error(error)
                    events = assembler.feed(data)
                    if events:
                        on_events([Stamped(stamp, e, tick) for e in events])
                message = ""
            except Exception as exc:
                message = f"연결이 끊김: {exc}"
            finally:
                source.close()

        if stop.is_set():
            break
        if not auto_reconnect:
            on_state(LinkState.FAILED, message)
            return
        on_state(LinkState.RETRYING, message)
        if stop.wait(retry_delay):
            break

    on_state(LinkState.STOPPED, "")


try:  # Qt가 없는 환경에서도 run_reader를 테스트할 수 있게 한다.
    from PySide6.QtCore import QThread, Signal
except ImportError:  # pragma: no cover
    QThread = None  # type: ignore[assignment]

if QThread is not None:

    class ReaderThread(QThread):
        """run_reader를 별도 스레드에서 실행한다. 화면은 시그널만 받는다."""

        events_ready = Signal(object)  # list[Stamped]
        state_changed = Signal(str, str)  # LinkState 값, 설명
        raw_failed = Signal(str)  # 원본 바이트 쓰기 오류 (캡처만 꺼진다)

        def __init__(self, source, auto_reconnect: bool = True,
                     retry_delay: float = RETRY_DELAY, parent=None,
                     mono: Callable[[], float] = mono_clock, assembler=None) -> None:
            super().__init__(parent)
            self._assembler = assembler
            self._source = source
            self._auto_reconnect = auto_reconnect
            self._retry_delay = retry_delay
            self._mono = mono
            self._stop_event = threading.Event()
            self._raw_tap = RawTap()

        def set_raw_sink(self, sink) -> None:
            """원본 바이트를 받을 곳을 정한다. None이면 캡처하지 않는다. 수신 중에도 바꿀 수 있다."""
            self._raw_tap.set(sink)

        @property
        def source_name(self) -> str:
            return self._source.name

        def run(self) -> None:
            try:
                run_reader(
                    self._source,
                    self.events_ready.emit,
                    lambda state, msg: self.state_changed.emit(state.value, msg),
                    self._stop_event,
                    auto_reconnect=self._auto_reconnect,
                    retry_delay=self._retry_delay,
                    mono=self._mono,
                    raw=self._raw_tap,
                    on_raw_error=lambda exc: self.raw_failed.emit(str(exc)),
                    assembler=self._assembler,
                )
            except Exception:
                self.state_changed.emit(
                    LinkState.FAILED.value,
                    "수신 스레드 내부 오류:\n" + traceback.format_exc(),
                )

        def request_stop(self) -> None:
            self._stop_event.set()

        def set_lines(self, dtr: bool, rts: bool) -> None:
            """연결된 상태에서 DTR/RTS를 바꾼다. 실패하면 예외."""
            self._source.set_lines(dtr, rts)
