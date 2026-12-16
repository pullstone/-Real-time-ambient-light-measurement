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
from datetime import datetime, timedelta

from .gps import UTC, build_nmea
from .protocol import build_frame

FTDI_VID = 0x0403
UBLOX_VID = 0x1546

BAUDRATE = 9600
GPS_BAUDRATE = 38400  # 포어스텍 FST-UEF9P의 RS-232 기본 속도. USB로 연결하면 어떤 값이든 상관없다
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
    def is_ublox(self) -> bool:
        """u-blox 수신기가 USB로 직접 연결된 포트."""
        return self.vid == UBLOX_VID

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
        elif self.is_ublox:
            text = f"◆ u-blox GPS  {text}"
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


def _is_busy(exc: Exception) -> bool:
    """포트를 여는 중의 오류가 '액세스 거부'인지. pyserial은 원래 예외를 문구로만 남긴다."""
    return "PermissionError(13" in str(exc)


class SerialSource:
    """실제 COM 포트. 8N1, 흐름 제어 없음. 속도는 조도계가 9600 bps, GPS는 설정값."""

    def __init__(self, port: str, dtr: bool = True, rts: bool = False,
                 baudrate: int = BAUDRATE) -> None:
        self.port = port
        self.name = port
        self.baudrate = baudrate
        self._dtr = dtr
        self._rts = rts
        self._ser = None

    def open(self) -> None:
        import serial

        ser = serial.Serial()
        ser.port = self.port
        ser.baudrate = self.baudrate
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
        try:
            ser.open()
        except serial.SerialException as exc:
            if _is_busy(exc):
                raise OSError(f"다른 프로그램이 포트를 사용 중 ({self.port})") from exc
            raise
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


class SimGpsSource:
    """장비 없이 실행하기 위한 가상 GPS 수신기.

    걷는 속도(초속 1.2 m)로 구역을 지그재그로 훑으며 1초마다 NMEA 문장을 보낸다.
    처음 몇 초는 위치 없음이고, 이어 일반 → DGPS → RTK 부동 → RTK 고정으로 좋아진다.
    좌표·품질·시각은 모두 지어낸 것이며 실물의 출력이나 정확도를 보여 주지 않는다.

    noise=True면 체크섬이 틀린 문장과 잠깐씩 위치를 잃는 구간도 섞는다.
    """

    name = "가상 GPS"
    SPEED = 1.2  # m/s
    WIDTH, STEP = 40.0, 8.0  # 한 줄의 길이와 줄 사이 간격 (m)
    ORIGIN = (37.5200000, 126.9400000)
    _STAGES = [(3, 0), (6, 1), (9, 2), (14, 5)]  # (이 초 전까지, 품질). 그 뒤로는 4

    def __init__(self, interval: float = 1.0, noise: bool = False, seed: int | None = None) -> None:
        self.interval = max(0.05, float(interval))
        self.noise = noise
        self._rng = random.Random(seed)
        self._opened = False
        self._start = self._next = 0.0

    def open(self) -> None:
        self._start = self._next = time.monotonic()
        self._opened = True

    def set_lines(self, dtr: bool, rts: bool) -> None:
        pass

    def close(self) -> None:
        self._opened = False

    def read(self) -> bytes:
        if not self._opened:
            raise OSError("가상 GPS가 열려 있지 않음")
        now = time.monotonic()
        if now < self._next:
            time.sleep(min(READ_TIMEOUT / 2, self._next - now))
            return b""
        elapsed = self._next - self._start
        self._next = max(self._next + self.interval, now)
        return self.sentences(elapsed, datetime.now(UTC))

    def position(self, elapsed: float) -> tuple[float, float]:
        """출발한 뒤 elapsed초가 지났을 때의 (위도, 경도)."""
        lap = self.WIDTH + self.STEP
        distance = elapsed * self.SPEED
        row, along = divmod(distance, lap)
        x = min(along, self.WIDTH)
        if int(row) % 2:
            x = self.WIDTH - x
        y = row * self.STEP + max(0.0, along - self.WIDTH)
        lat0, lon0 = self.ORIGIN
        return lat0 + y / 111_000, lon0 + x / (111_320 * math.cos(math.radians(lat0)))

    def quality(self, elapsed: float) -> int:
        if self.noise and elapsed % 60 > 52:
            return 0
        return next((q for until, q in self._STAGES if elapsed < until), 4)

    def sentences(self, elapsed: float, utc: datetime) -> bytes:
        """한 주기 분량: RMC, GGA, GSA. 순서와 종류는 u-blox의 기본 출력을 본떴다."""
        rng = self._rng
        utc = utc - timedelta(microseconds=utc.microsecond % 10_000)
        clock, day = f"{utc:%H%M%S}.{utc.microsecond // 10_000:02d}", f"{utc:%d%m%y}"
        q = self.quality(elapsed)
        if q == 0:
            parts = [f"GNRMC,{clock},V,,,,,,,{day},,,N,V", f"GNGGA,{clock},,,,,0,00,99.99,,,,,,"]
        else:
            # 품질이 나쁠수록 좌표를 더 흔든다 (m).
            spread = {1: 1.0, 2: 0.4, 5: 0.1, 4: 0.01}[q]
            lat, lon = self.position(elapsed)
            lat += rng.gauss(0, spread) / 111_000
            lon += rng.gauss(0, spread) / 88_000
            where = f"{_to_dm(lat, 2, 'NS')},{_to_dm(lon, 3, 'EW')}"
            sats, hdop = {1: (9, 1.4), 2: (14, 0.9), 5: (18, 0.7), 4: (21, 0.6)}[q]
            knots = self.SPEED / 0.514444
            mode = {1: "A", 2: "D", 5: "F", 4: "R"}[q]
            alt = 12.0 + rng.gauss(0, spread)
            parts = [
                f"GNRMC,{clock},A,{where},{knots:.3f},,{day},,,{mode},V",
                f"GNGGA,{clock},{where},{q},{sats:02d},{hdop:.2f},{alt:.3f},M,18.500,M,,",
            ]
        parts.append("GNGSA,A,3,,,,,,,,,,,,,1.20,0.60,1.04,1")
        data = b"".join(build_nmea(p) for p in parts)
        if self.noise and rng.random() < 0.1:
            data = data.replace(b"GGA,", b"GGA,9", 1)  # 체크섬이 맞지 않게 된다
        return data


def _to_dm(degrees: float, width: int, letters: str) -> str:
    """십진수 도 → NMEA 도분 표기 ("3731.2000000,N")."""
    units = round(abs(degrees) * 60 * 10**7)  # 1e-7분 단위 정수로 계산해 60.0000000분이 나오지 않게 한다
    whole, rest = divmod(units, 60 * 10**7)
    minutes, fraction = divmod(rest, 10**7)
    return f"{whole:0{width}d}{minutes:02d}.{fraction:07d},{letters[0] if degrees >= 0 else letters[1]}"
