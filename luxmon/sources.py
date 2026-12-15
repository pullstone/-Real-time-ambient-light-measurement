"""바이트 입력원: 실제 시리얼 포트와 시뮬레이터, 그리고 COM 포트 검색.

입력원은 다음 네 가지 메서드를 가진다.

    open()            포트를 연다. 실패하면 예외.
    read() -> bytes   최대 0.2초쯤 기다렸다가 받은 바이트를 돌려준다 (없으면 b"").
    close()           포트를 닫는다. 여러 번 불러도 안전하다.
    set_lines(dtr, rts)  제어선 상태를 바꾼다.
"""

from __future__ import annotations

import math
import random
import re
import time
from collections import deque
from dataclasses import dataclass

from .protocol import build_frame

FTDI_VID = 0x0403

BAUDRATE = 9600
READ_TIMEOUT = 0.2


# ------------------------------------------------------------------ 포트 검색


@dataclass(frozen=True)
class PortInfo:
    device: str  # "COM5"
    description: str
    vid: int | None = None
    pid: int | None = None

    @property
    def is_ftdi(self) -> bool:
        return self.vid == FTDI_VID

    @property
    def label(self) -> str:
        """포트 목록에 보여 줄 문구. FTDI 장치는 앞에 ★ 표시를 붙인다."""
        text = self.device
        desc = self.description.strip()
        if desc and desc.lower() != "n/a" and desc != self.device:
            text += f" — {desc}"
        if self.vid is not None and self.pid is not None:
            text += f" [{self.vid:04X}:{self.pid:04X}]"
        if self.is_ftdi:
            text = f"★ FTDI  {text}"
        return text


def sort_ports(ports: list[PortInfo]) -> list[PortInfo]:
    """FTDI 장치를 앞에, 그 안에서는 COM 번호 순으로 정렬한다."""

    def key(p: PortInfo):
        m = re.search(r"(\d+)$", p.device)
        return (0 if p.is_ftdi else 1, int(m.group(1)) if m else 10**9, p.device)

    return sorted(ports, key=key)


def list_ports() -> list[PortInfo]:
    """PC에 있는 COM 포트 목록."""
    from serial.tools import list_ports as lp

    found = [
        PortInfo(device=p.device, description=p.description or "", vid=p.vid, pid=p.pid)
        for p in lp.comports()
    ]
    return sort_ports(found)


# ---------------------------------------------------------------- 시리얼 포트


class SerialSource:
    """실제 COM 포트. 9600 bps, 8N1, 흐름 제어 없음."""

    def __init__(self, port: str, dtr: bool = True, rts: bool = False) -> None:
        self.port = port
        self.name = port
        self._dtr = dtr
        self._rts = rts
        self._ser = None

    def open(self) -> None:
        import serial

        ser = serial.Serial()
        ser.port = self.port
        ser.baudrate = BAUDRATE
        ser.bytesize = serial.EIGHTBITS
        ser.parity = serial.PARITY_NONE
        ser.stopbits = serial.STOPBITS_ONE
        ser.timeout = READ_TIMEOUT
        ser.xonxoff = False
        ser.rtscts = False
        ser.dsrdtr = False
        # 케이블이 DTR/RTS를 전원처럼 쓸 수 있으므로 포트를 열기 전에 상태를 정해 둔다.
        ser.dtr = self._dtr
        ser.rts = self._rts
        ser.open()
        self._ser = ser

    def read(self) -> bytes:
        ser = self._ser
        if ser is None:
            raise OSError("포트가 열려 있지 않음")
        waiting = ser.in_waiting
        return ser.read(waiting if waiting > 0 else 1)

    def set_lines(self, dtr: bool, rts: bool) -> None:
        self._dtr = dtr
        self._rts = rts
        ser = self._ser
        if ser is not None and ser.is_open:
            ser.dtr = dtr
            ser.rts = rts

    def close(self) -> None:
        ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass


# ------------------------------------------------------------------ 시뮬레이터


class SimSource:
    """장비 없이 실행하기 위한 가상 조도계.

    실제 계측기처럼 interval초마다 조도 프레임을 보내고, 몇 번에 한 번씩
    온도 프레임도 보낸다. 조도 프레임은 일부러 두 조각으로 나눠 보내
    프레임 조립 과정을 함께 시험한다.

    noise=True면 잡음 바이트, 깨진 프레임, 모르는 단위 코드도 가끔 섞는다.
    """

    name = "시뮬레이터"

    def __init__(
        self,
        interval: float = 1.0,
        noise: bool = False,
        seed: int | None = None,
        temp_every: int = 5,
    ) -> None:
        self.interval = max(0.01, float(interval))
        self.noise = noise
        self.temp_every = temp_every
        self._rng = random.Random(seed)
        self._queue: deque[tuple[float, bytes]] = deque()
        self._next_cycle = 0.0
        self._cycle = 0
        self._walk = 0.0
        self._opened = False

    def open(self) -> None:
        self._queue.clear()
        self._next_cycle = time.monotonic()
        self._opened = True

    def set_lines(self, dtr: bool, rts: bool) -> None:
        pass

    def close(self) -> None:
        self._opened = False
        self._queue.clear()

    def read(self) -> bytes:
        if not self._opened:
            raise OSError("시뮬레이터가 열려 있지 않음")
        now = time.monotonic()
        if not self._queue:
            self._schedule_cycle(max(self._next_cycle, now - self.interval))
        due, chunk = self._queue[0]
        if due <= now:
            self._queue.popleft()
            return chunk
        time.sleep(min(READ_TIMEOUT / 2, due - now))
        return b""

    # 한 주기 분량의 바이트 조각을 예약한다.
    def _schedule_cycle(self, at: float) -> None:
        self._cycle += 1
        self._next_cycle = at + self.interval
        gap = min(0.02, self.interval / 10)
        rng = self._rng

        if self.noise and rng.random() < 0.15:
            stray = bytes(rng.randrange(256) for _ in range(rng.randint(1, 4)))
            self._queue.append((at, stray.replace(b"\x02", b"\x03")))

        frame = self.next_lux_frame()
        if self.noise:
            roll = rng.random()
            if roll < 0.05:  # 깨진 프레임
                broken = bytearray(frame)
                broken[rng.randint(7, 14)] = ord("?")
                frame = bytes(broken)
            elif roll < 0.07:  # 모르는 단위 코드
                frame = frame[:3] + b"99" + frame[5:]

        split = rng.randint(1, len(frame) - 1)
        self._queue.append((at, frame[:split]))
        self._queue.append((at + gap, frame[split:]))

        if self.temp_every > 0 and self._cycle % self.temp_every == 0:
            self._queue.append((at + 2 * gap, self.next_temp_frame()))

    def next_lux_frame(self) -> bytes:
        """느린 변동 + 불규칙 변동이 섞인 조도값 프레임.

        실물의 LUX는 소수점이 없으므로 정수로 만든다. 값의 모양을 흉내 낸 것일 뿐,
        실물의 분해능이나 출력 주기를 입증하는 자료가 아니다.
        """
        rng = self._rng
        self._walk = max(-150.0, min(150.0, self._walk + rng.gauss(0, 6)))
        lux = 420 + 180 * math.sin(self._cycle / 25) + self._walk + rng.gauss(0, 2)
        lux = max(0.0, lux)
        return build_frame("1", "15", int(round(lux)))

    def next_temp_frame(self) -> bytes:
        temp = 23.5 + 0.8 * math.sin(self._cycle / 90) + self._rng.gauss(0, 0.05)
        return build_frame("2", "01", int(round(abs(temp) * 10)), decimals=1, negative=temp < 0)
