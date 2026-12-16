"""GPS 수신기(u-blox ZED-F9P 계열)의 출력 해석과 조도값에 위치를 붙이는 규칙.

GUI, 시리얼 포트에 의존하지 않는 순수 모듈이다.

받아들이는 형식은 두 가지이며, 무엇이 들어오는지는 바이트를 보고 스스로 구분한다.

    NMEA 문장    $xxGGA (위치·품질), $xxRMC (날짜·유효 여부). 머리 글자 xx는 가리지 않는다.
    UBX 바이너리  NAV-PVT (위치·품질·시각), NAV-DOP (HDOP)

둘 다 들어오면 NMEA를 쓴다. 체크섬 확인과 필드 해석은 pynmeagps / pyubx2에 맡기고,
이 모듈은 조각나서 도착하는 바이트에서 문장을 잘라 내는 일과 값의 유효성 판정을 한다.
수신기로는 아무것도 보내지 않는다.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Callable

from pynmeagps import NMEAReader
from pynmeagps.nmeahelpers import calc_checksum
from pyubx2 import UBX_MSGIDS, UBXReader

UTC = timezone.utc
KST = timezone(timedelta(hours=9), "KST")

FIX_LIMIT = 2.0  # 조도값에 붙일 수 있는 위치의 나이 한계(초). 정확히 2초면 이미 오래된 값이다.
NO_DATA_LIMIT = 5.0  # 이만큼 수신이 없으면 "GPS 수신 없음"
_EDGE = 1e-6  # 부동소수 오차로 경계가 흔들리지 않게 하는 여유
NMEA_PRIORITY = 5.0  # GGA가 들어온 뒤 이 시간(GPS 시각 기준) 동안은 NAV-PVT를 쓰지 않는다

QUALITY_NONE = 0
QUALITY_NAMES: dict[int, str] = {
    0: "위치 없음",
    1: "일반",
    2: "DGPS",
    4: "RTK 고정",
    5: "RTK 부동",
}
# 위치로 인정하는 품질 값. 3(PPS), 6(추정), 7(수동), 8(모의) 등 나머지는 위치로 쓰지 않는다.
USABLE_QUALITIES = frozenset({1, 2, 4, 5})

GPS_HEADER = ["위도", "경도", "고도", "GPS 품질", "위성 수", "HDOP", "GPS 시각(UTC)"]


def quality_name(quality: int) -> str:
    return QUALITY_NAMES.get(quality, f"품질 {quality} (위치로 쓰지 않음)")


# ------------------------------------------------------------------ 해석 결과


@dataclass(frozen=True)
class GpsFix:
    """한 시점의 GPS 상태. 위치가 없을 때도 만들어지며, 그때 lat/lon/alt는 None이다."""

    source: str  # "NMEA" 또는 "UBX"
    quality: int
    lat: float | None
    lon: float | None
    alt: float | None  # 평균 해수면 기준 고도(m)
    sats: int | None
    hdop: float | None  # UBX에서는 NAV-DOP이 함께 와야 안다 (NAV-PVT의 pDOP은 다른 값이라 대신 쓰지 않는다)
    utc: datetime | None  # 시간대가 붙은 UTC
    date_from_pc: bool = False  # RMC가 없어 날짜를 PC 시계에서 가져왔다

    @property
    def has_position(self) -> bool:
        return self.quality in USABLE_QUALITIES and self.lat is not None and self.lon is not None

    @property
    def kst(self) -> datetime | None:
        """같은 시각의 한국 시간(UTC+9)."""
        return self.utc.astimezone(KST) if self.utc is not None else None


@dataclass(frozen=True)
class GpsMessage:
    """체크섬이 맞는 문장 하나. 화면의 원본 표시와 수신 여부 판정에 쓴다."""

    raw: bytes
    text: str
    kind: str  # "GGA", "RMC", "GSV", "NAV-PVT" …


@dataclass(frozen=True)
class GpsBad:
    """체크섬이 틀렸거나 해석할 수 없어 버린 문장."""

    raw: bytes
    text: str
    reason: str


@dataclass(frozen=True)
class GpsJunk:
    """NMEA도 UBX도 아닌 바이트. 통신 속도가 틀리면 이것만 들어온다."""

    raw: bytes


GpsEvent = GpsFix | GpsMessage | GpsBad | GpsJunk


# ---------------------------------------------------------------- 문장 잘라 내기

UBX_SYNC = b"\xb5\x62"
# 도분 표기: 위도 ddmm.mmmm, 경도 dddmm.mmmm (분은 00~59). 라이브러리는 형식이 어긋난 값도
# 조용히 빈 칸이나 엉뚱한 값으로 바꾸므로 먼저 확인한다.
_LAT_RE = re.compile(r"^\d\d[0-5]\d\.\d+$")
_LON_RE = re.compile(r"^\d\d\d[0-5]\d\.\d+$")
MAX_NMEA = 256  # 규격은 82자지만 고정밀 출력은 더 길 수 있다
MAX_UBX = 4096  # 이보다 긴 길이 값은 우연히 나온 가짜 시작 표시로 본다


class GpsDecoder:
    """바이트 스트림 → GPS 이벤트. reader.run_reader()의 조립기 자리에 끼워 쓴다."""

    def __init__(self, now_utc: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._now_utc = now_utc
        self._buf = bytearray()
        self._gga: GpsFix | None = None
        self._gga_time: time | None = None
        self._rmc: tuple[datetime | None, time | None, bool] | None = None  # (UTC, 시각, 유효)
        # UBX의 HDOP은 NAV-DOP에 따로 온다. iTOW(주간 시각, ms)가 같은 NAV-PVT와 짝짓는다.
        self._dop: tuple[int, float] | None = None
        self._pvt: tuple[int, GpsFix] | None = None  # 아직 HDOP을 받지 못한 마지막 값

    def reset(self) -> None:
        """재연결할 때 부른다. 끊기기 전의 조각과 값은 쓰지 않는다."""
        self._buf.clear()
        self._gga = self._gga_time = None
        self._rmc = self._dop = self._pvt = None

    def feed(self, data: bytes) -> list[GpsEvent]:
        out: list[GpsEvent] = []
        buf = self._buf
        buf += data
        junk = bytearray()

        def skip(n: int) -> None:
            junk.extend(buf[:n])
            del buf[:n]

        def flush() -> None:
            if junk:
                out.append(GpsJunk(bytes(junk)))
                junk.clear()

        while buf:
            start = _next_start(buf)
            if start:
                skip(start)
                continue
            if buf[0] == 0x24:  # '$'
                end = _nmea_end(buf)
                if end == 0:
                    break  # 나머지가 도착하기를 기다린다
                if end < 0:
                    skip(-end)
                    continue
                flush()
                sentence = bytes(buf[:end])
                del buf[:end]
                self._on_nmea(sentence, out)
            else:  # UBX
                if len(buf) < 6:
                    break
                size = 8 + int.from_bytes(buf[4:6], "little")
                if size > MAX_UBX:
                    skip(2)
                    continue
                if len(buf) < size:
                    break
                frame = bytes(buf[:size])
                if _ubx_checksum(frame[2:-2]) != frame[-2:]:
                    # 길이 값부터 믿을 수 없다. 시작 표시만 버리고 안쪽에서 다시 찾는다.
                    flush()
                    out.append(GpsBad(frame, _ubx_text(frame), "체크섬 오류"))
                    del buf[:2]
                    continue
                flush()
                del buf[:size]
                self._on_ubx(frame, out)
        flush()
        return out

    # ------------------------------------------------------------------ NMEA

    def _on_nmea(self, raw: bytes, out: list[GpsEvent]) -> None:
        text = raw.decode("latin-1").strip()
        body, star, given = text[1:].partition("*")
        if not star or given.upper() != calc_checksum(body).upper():
            out.append(GpsBad(raw, text, "체크섬 오류" if star else "체크섬 없음"))
            return
        address = body.partition(",")[0]
        # 표준 문장은 두 글자 머리(GN, GP, GL …) + 세 글자 종류. $PUBX 같은 전용 문장은 보기만 한다.
        kind = address[2:] if len(address) == 5 and not address.startswith("P") else address
        fix: GpsFix | None = None
        if kind in ("GGA", "RMC"):
            try:
                # 머리 글자는 라이브러리가 모르는 것일 수도 있으므로 GN으로 바꿔 해석한다.
                normal = f"GN{body[2:]}"
                message = NMEAReader.parse(
                    f"${normal}*{calc_checksum(normal)}\r\n".encode("latin-1")
                )
                if kind == "GGA":
                    _check_coordinates(body.split(","))
                fix = self._on_gga(message) if kind == "GGA" else self._on_rmc(message)
            except Exception as exc:  # 라이브러리는 잘못된 필드에 여러 종류의 예외를 던진다
                out.append(GpsBad(raw, text, f"해석 실패: {exc}"))
                return
        out.append(GpsMessage(raw, text, kind))
        if fix is not None:
            out.append(fix)

    def _on_gga(self, m) -> GpsFix:
        when = _or_none(m.time)
        quality = int(m.quality) if m.quality != "" else QUALITY_NONE
        utc, from_pc = self._full_time(when)
        fix = _make_fix(
            "NMEA", quality, _or_none(m.lat), _or_none(m.lon), _or_none(m.alt),
            _or_none(m.numSV), _or_none(m.HDOP), utc, from_pc,
        )
        self._gga, self._gga_time = fix, when
        rmc = self._rmc
        if rmc is not None and rmc[1] == when and not rmc[2]:
            return _without_position(fix)  # 같은 시각의 RMC가 무효(V)라고 했다
        return fix

    def _on_rmc(self, m) -> GpsFix | None:
        when = _or_none(m.time)
        day: date | None = _or_none(m.date)
        full = datetime.combine(day, when, UTC) if day is not None and when is not None else None
        valid = m.status == "A"
        if full is None and self._rmc is not None:
            full = self._rmc[0]  # 날짜 칸이 빈 문장은 앞서 받은 날짜를 지우지 않는다
        self._rmc = (full, when, valid)
        # RMC가 같은 시각의 GGA보다 늦게 왔으면, 날짜와 유효 여부를 반영해 다시 내보낸다.
        if self._gga is None or when is None or when != self._gga_time:
            return None
        utc, from_pc = self._full_time(when)
        self._gga = replace(self._gga, utc=utc, date_from_pc=from_pc)
        return self._gga if valid else _without_position(self._gga)

    def _full_time(self, when: time | None) -> tuple[datetime | None, bool]:
        """GGA의 시각(날짜 없음)에 날짜를 붙인다. 자정을 넘는 순간에도 가까운 쪽 날짜를 고른다."""
        if when is None:
            return None, False
        known = self._rmc[0] if self._rmc is not None else None
        near = known if known is not None else self._now_utc()
        full = datetime.combine(near.date(), when, UTC)
        half = timedelta(hours=12)
        if full - near > half:
            full -= timedelta(days=1)
        elif near - full > half:
            full += timedelta(days=1)
        return full, known is None

    # ------------------------------------------------------------------- UBX

    def _on_ubx(self, raw: bytes, out: list[GpsEvent]) -> None:
        text = _ubx_text(raw)
        kind = _ubx_name(raw)
        out.append(GpsMessage(raw, text, kind))
        if kind not in ("NAV-PVT", "NAV-DOP") or len(raw) <= 8:  # 길이 0은 요청 메시지다
            return
        try:
            m = UBXReader.parse(raw)
            if kind == "NAV-DOP":
                self._dop = (m.iTOW, m.hDOP)
                # 같은 시각의 NAV-PVT가 먼저 왔으면 HDOP을 채워 다시 내보낸다.
                if self._pvt is not None and self._pvt[0] == m.iTOW:
                    out.append(replace(self._pvt[1], hdop=m.hDOP))
                    self._pvt = None
                return
            fix = _fix_from_pvt(m)
        except Exception as exc:
            out[-1] = GpsBad(raw, text, f"해석 실패: {exc}")
            return
        self._pvt = None
        has_dop = self._dop is not None and self._dop[0] == m.iTOW
        if has_dop:
            fix = replace(fix, hdop=self._dop[1])
        gga = self._gga
        if gga is not None:
            # NMEA가 함께 들어오고 있으면 NMEA를 쓴다. 멈춘 지 오래면 UBX로 넘어간다.
            if fix.utc is None:
                return
            if gga.utc is not None and abs((fix.utc - gga.utc).total_seconds()) < NMEA_PRIORITY:
                return
        if not has_dop:
            self._pvt = (m.iTOW, fix)
        out.append(fix)


def _next_start(buf: bytearray) -> int:
    """다음 문장이 시작할 수 있는 자리. 없으면 버퍼 길이."""
    dollar = buf.find(b"$")
    ubx = buf.find(UBX_SYNC)
    if ubx < 0 and buf[-1] == UBX_SYNC[0]:
        ubx = len(buf) - 1  # 시작 표시 두 바이트가 나뉘어 도착하는 중일 수 있다
    found = [i for i in (dollar, ubx) if i >= 0]
    return min(found) if found else len(buf)


def _nmea_end(buf: bytearray) -> int:
    """'$'로 시작하는 버퍼에서 문장의 길이. 아직 모자라면 0, 문장이 아니면 -(버릴 길이)."""
    for i in range(1, min(len(buf), MAX_NMEA)):
        c = buf[i]
        if c == 0x0A:
            return i + 1
        if c == 0x24:  # 줄이 끝나기 전에 새 문장이 시작됐다
            return -i
        if not (0x20 <= c <= 0x7E or c == 0x0D):
            return -i
    return 0 if len(buf) < MAX_NMEA else -1


def _check_coordinates(fields: list[str]) -> None:
    lat, ns, lon, ew = fields[2:6]
    if not lat and not lon:
        return  # 위치 없음
    if not _LAT_RE.match(lat) or ns not in ("N", "S") or not _LON_RE.match(lon) or ew not in ("E", "W"):
        raise ValueError(f"좌표 형식 오류: {lat},{ns},{lon},{ew}")


def _ubx_checksum(body: bytes) -> bytes:
    a = b = 0
    for value in body:
        a = (a + value) & 0xFF
        b = (b + a) & 0xFF
    return bytes((a, b))


def _ubx_name(raw: bytes) -> str:
    return UBX_MSGIDS.get(raw[2:4]) or f"{raw[2]:02X}-{raw[3]:02X}"


def _ubx_text(raw: bytes) -> str:
    shown = " ".join(f"{b:02X}" for b in raw[:40]) + (" …" if len(raw) > 40 else "")
    return f"UBX {_ubx_name(raw)} ({len(raw)}바이트)  {shown}"


def _or_none(value):
    """pynmeagps는 빈 칸을 빈 문자열로 돌려준다."""
    return None if value == "" else value


def _make_fix(source, quality, lat, lon, alt, sats, hdop, utc, from_pc=False) -> GpsFix:
    if lat is not None and lon is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"위도·경도 범위 오류: {lat}, {lon}")
    fix = GpsFix(
        source=source, quality=quality,
        lat=None if lat is None else float(lat), lon=None if lon is None else float(lon),
        alt=None if alt is None else float(alt), sats=None if sats is None else int(sats),
        hdop=None if hdop is None else float(hdop), utc=utc, date_from_pc=from_pc,
    )
    if quality in USABLE_QUALITIES and (lat is None or lon is None or (lat == 0 and lon == 0)):
        return _without_position(fix)  # 좌표가 비었거나 0, 0이면 위치로 보지 않는다
    if not fix.has_position:
        return replace(fix, lat=None, lon=None, alt=None)
    return fix


def _without_position(fix: GpsFix) -> GpsFix:
    return replace(fix, quality=QUALITY_NONE, lat=None, lon=None, alt=None)


def _fix_from_pvt(m) -> GpsFix:
    utc = None
    if m.validDate and m.validTime:
        # nano는 음수일 수 있고 초는 60(윤초)일 수 있으므로 더해서 만든다.
        utc = datetime(m.year, m.month, m.day, m.hour, m.min, tzinfo=UTC) + timedelta(
            seconds=m.second, microseconds=round(m.nano / 1000)
        )
    if not m.gnssFixOk or m.fixType not in (2, 3, 4) or m.invalidLlh:
        quality = QUALITY_NONE
    elif m.carrSoln == 2:
        quality = 4
    elif m.carrSoln == 1:
        quality = 5
    elif m.diffSoln:
        quality = 2
    else:
        quality = 1
    return _make_fix("UBX", quality, m.lat, m.lon, m.hMSL / 1000, m.numSV, None, utc)


# ------------------------------------------------------- 유효성 판정과 조도값 결합


class GpsState(Enum):
    """화면에 보일 GPS 상태."""

    OFF = "연결 안 됨"
    WAITING = "수신 대기"  # 연결했지만 아직 아무것도 오지 않음 (5초 전)
    NO_DATA = "GPS 수신 없음"
    NO_POSITION_MESSAGE = "위치 문장 없음"  # 문장은 오는데 GGA도 NAV-PVT도 없다
    NO_FIX = "위치 없음"
    FIX = "위치 수신 중"


@dataclass(frozen=True)
class TimedFix:
    mono: float  # 받은 순간의 단조 시계
    time: datetime  # 받은 순간의 PC 시각
    fix: GpsFix


class GpsTracker:
    """수신한 GPS 값의 나이를 재고, 어떤 시점의 조도값에 어떤 위치를 붙일지 정한다.

    시각은 모두 단조 시계(초)이며 조도계 수신 스레드와 같은 시계여야 한다.
    """

    def __init__(self) -> None:
        self._active = False
        self._since: float | None = None  # 연결한 시각 또는 마지막 수신 시각
        self._got_message = False
        self._history: deque[TimedFix] = deque(maxlen=400)
        self._diffs: deque[float] = deque(maxlen=15)
        self._diff_utc: datetime | None = None

    # ---------------------------------------------------------------- 입력

    def start(self, mono: float) -> None:
        """사용자가 GPS 연결을 시작했다."""
        self.stop()
        self._active = True
        self._since = mono

    def stop(self) -> None:
        self._active = False
        self._since = None
        self.on_link_lost()

    def on_link_lost(self) -> None:
        """연결이 끊겼다. 끊기기 전의 위치는 다시 쓰지 않는다."""
        self._got_message = False
        self._history.clear()
        self._diffs.clear()
        self._diff_utc = None

    def on_message(self, mono: float) -> None:
        """체크섬이 맞는 문장을 하나 받았다 (종류는 가리지 않는다)."""
        self._got_message = True
        self._since = mono

    def on_fix(self, fix: GpsFix, mono: float, when: datetime) -> None:
        self._history.append(TimedFix(mono, when, fix))
        # 같은 시각의 문장이 여럿이면 처음 도착한 것만 시계 비교에 쓴다 (뒤의 것은 전송 시간만큼 늦다).
        if fix.has_position and fix.utc is not None and fix.utc != self._diff_utc:
            self._diff_utc = fix.utc
            self._diffs.append((when.astimezone(UTC) - fix.utc).total_seconds())

    # ---------------------------------------------------------------- 판정

    def latest_at(self, mono: float) -> GpsFix | None:
        """mono 시점에 가장 최근이던 GPS 값. 2초 이상 지났거나 없으면 None.

        위치 없음 상태의 값도 돌려준다 (품질·위성 수를 기록하기 위해). 그때 lat/lon은 None이다.
        """
        for item in reversed(self._history):
            if item.mono <= mono:
                return item.fix if mono - item.mono < FIX_LIMIT - _EDGE else None
        return None

    def idle_seconds(self, mono: float) -> float:
        return max(0.0, mono - self._since) if self._since is not None else 0.0

    def state(self, mono: float) -> GpsState:
        if not self._active:
            return GpsState.OFF
        if self.idle_seconds(mono) >= NO_DATA_LIMIT - _EDGE:
            return GpsState.NO_DATA
        if not self._got_message:
            return GpsState.WAITING
        last = self._history[-1] if self._history else None
        if last is None or mono - last.mono >= NO_DATA_LIMIT - _EDGE:
            return GpsState.NO_POSITION_MESSAGE
        return GpsState.FIX if last.fix.has_position else GpsState.NO_FIX

    @property
    def last(self) -> TimedFix | None:
        """마지막으로 받은 값 (나이를 따지지 않는다. 화면의 시각·형식 표시용)."""
        return self._history[-1] if self._history else None

    @property
    def pc_minus_gps(self) -> float | None:
        """PC 시계 − GPS 시각 (초). 최근 값들의 중앙값이며 수신기의 계산·전송 지연이 들어 있다."""
        if not self._diffs:
            return None
        ordered = sorted(self._diffs)
        return ordered[len(ordered) // 2]


def gps_columns(fix: GpsFix | None) -> list[str]:
    """CSV에 붙일 GPS 열 7개.

    값이 없거나 오래됐으면(None) 모두 빈칸. 위치 없음 상태면 위도·경도·고도만 빈칸으로 두고
    품질·위성 수·HDOP·시각은 남긴다. 0, 0을 적는 일은 없다.
    """
    if fix is None:
        return [""] * len(GPS_HEADER)
    here = fix.has_position
    return [
        f"{fix.lat:.8f}" if here else "",
        f"{fix.lon:.8f}" if here else "",
        f"{fix.alt:.3f}" if here and fix.alt is not None else "",
        str(fix.quality),
        "" if fix.sats is None else str(fix.sats),
        "" if fix.hdop is None else f"{fix.hdop:.2f}",
        "" if fix.utc is None else format_utc(fix.utc),
    ]


def format_utc(when: datetime) -> str:
    return f"{when:%Y-%m-%d %H:%M:%S}.{when.microsecond // 1000:03d}"


def build_nmea(body: str) -> bytes:
    """본문에 '$'와 체크섬을 붙인다 (시뮬레이터와 테스트용)."""
    return f"${body}*{calc_checksum(body)}\r\n".encode("ascii")
