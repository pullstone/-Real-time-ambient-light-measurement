"""위치 기록 다루기: 시각으로 위치 찾기, 좌표 평면 변환, 기록 CSV 읽기, SD 기록에 위치 붙이기.

GUI에 의존하지 않는 순수 모듈이다. 시각은 모두 PC 시계 기준 epoch 초다.
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np

from .gps import GPS_HEADER, UTC, GpsFix, gps_columns
from .validity import is_lux_unit_name

MATCH_LIMIT = 2.0  # SD 기록의 시각과 위치의 시각이 이만큼(초) 이상 벌어지면 붙이지 않는다
_EDGE = 1e-6
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
SD_GPS_HEADER = ["SD 시각", "보정한 시각", "조도값", "단위", *GPS_HEADER, "시각 차이(초)"]


class Positions:
    """(시각, GPS 값) 목록. 위치가 있는 값만 담는다."""

    def __init__(self) -> None:
        self._t: list[float] = []
        self._fixes: list[GpsFix] = []

    def __len__(self) -> int:
        return len(self._t)

    def append(self, t: float, fix: GpsFix) -> None:
        if not fix.has_position:
            return
        if self._fixes and fix.utc is not None and self._fixes[-1].utc == fix.utc:
            self._fixes[-1] = fix  # 같은 시각의 GGA를 RMC가 보충한 것. 받은 시각은 처음 것을 쓴다
            return
        self._t.append(t)
        self._fixes.append(fix)

    def items(self) -> Iterable[tuple[float, GpsFix]]:
        return zip(self._t, self._fixes)


def match_positions(
    times: np.ndarray, sources: Iterable[Positions], limit: float = MATCH_LIMIT
) -> list[tuple[GpsFix, float] | None]:
    """각 시각에 가장 가까운 위치와 (위치 시각 − 그 시각)을 찾는다. limit 이상 떨어졌으면 None."""
    pairs = sorted((item for s in sources for item in s.items()), key=lambda p: p[0])
    times = np.asarray(times, dtype=np.float64)
    if not pairs:
        return [None] * len(times)
    known = np.fromiter((p[0] for p in pairs), dtype=np.float64, count=len(pairs))
    right = np.clip(np.searchsorted(known, times), 0, len(known) - 1)
    left = np.maximum(right - 1, 0)
    best = np.where(np.abs(known[left] - times) <= np.abs(known[right] - times), left, right)
    gaps = known[best] - times
    return [
        (pairs[i][1], float(gap)) if abs(gap) < limit - _EDGE else None
        for i, gap in zip(best.tolist(), gaps.tolist())
    ]


# ------------------------------------------------------------------ 좌표 평면


def to_local_xy(lat, lon, origin: tuple[float, float]) -> tuple[np.ndarray, np.ndarray]:
    """위도·경도를 origin 기준의 (동쪽 m, 북쪽 m)로 바꾼다.

    WGS84 타원체의 곡률 반지름을 쓴 평면 근사다. 걸어서 잰 구역(수 km 이내)을 보는 용도이며
    측량용 투영법이 아니다.
    """
    a, e2 = 6_378_137.0, 6.694379990141e-3
    lat0, lon0 = math.radians(origin[0]), math.radians(origin[1])
    w = math.sqrt(1 - e2 * math.sin(lat0) ** 2)
    north = (np.radians(np.asarray(lat, dtype=np.float64)) - lat0) * a * (1 - e2) / w**3
    east = (np.radians(np.asarray(lon, dtype=np.float64)) - lon0) * a / w * math.cos(lat0)
    return east, north


@dataclass
class LuxTrack:
    """위치가 붙은 조도값들. 경로 보기의 점 하나가 원소 하나다."""

    t: list[float] = field(default_factory=list)
    lat: list[float] = field(default_factory=list)
    lon: list[float] = field(default_factory=list)
    lux: list[float] = field(default_factory=list)
    quality: list[int] = field(default_factory=list)
    without_position: int = 0  # 위치가 없어 점으로 찍지 못한 조도값의 수

    def __len__(self) -> int:
        return len(self.t)

    def add(self, t: float, lux: float, fix: GpsFix | None) -> bool:
        if fix is None or not fix.has_position:
            self.without_position += 1
            return False
        self.t.append(t)
        self.lat.append(fix.lat)
        self.lon.append(fix.lon)
        self.lux.append(lux)
        self.quality.append(fix.quality)
        return True


# ------------------------------------------------------------ 기록 CSV 불러오기


class RecordFormatError(ValueError):
    """위치가 든 기록 파일이 아닐 때. 메시지는 화면 표시용 한국어."""


@dataclass
class RecordFile:
    track: LuxTrack
    positions: Positions
    skipped: int = 0  # 해석하지 못한 행


def load_record_csv(path: str | Path) -> RecordFile:
    """이 프로그램이 만든 연속 CSV(GPS 열 포함)를 읽는다. LUX 행만 쓴다."""
    data = Path(path).read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp949", "replace")  # Excel에서 다시 저장한 파일
    rows = csv.reader(io.StringIO(text, newline=""))
    header = next(rows, [])
    needed = ["시각", "밀리초", "조도값", "단위", *GPS_HEADER]
    missing = [name for name in needed if name not in header]
    if missing:
        if "위도" in missing and "조도값" in header:
            raise RecordFormatError("위치 열이 없는 파일입니다. GPS를 켜고 기록한 연속 CSV(lux_날짜_시각.csv)를 고르세요.")
        raise RecordFormatError("이 프로그램이 만든 연속 CSV가 아닙니다. 없는 열: " + ", ".join(missing))
    at = {name: header.index(name) for name in needed}

    result = RecordFile(LuxTrack(), Positions())
    for row in rows:
        if not row:
            continue
        try:
            value, unit = row[at["조도값"]], row[at["단위"]]
            if not value or not is_lux_unit_name(unit):
                continue  # 지점 메모 행과 LUX가 아닌 행
            when = datetime.strptime(row[at["시각"]], TIME_FORMAT).timestamp()
            when += int(row[at["밀리초"]] or 0) / 1000
            fix = _fix_from_row([row[at[name]] for name in GPS_HEADER])
            lux = float(value)
        except (ValueError, IndexError):
            result.skipped += 1
            continue
        result.track.add(when, lux, fix)
        if fix is not None:
            result.positions.append(when, fix)
    return result


def _fix_from_row(cells: Sequence[str]) -> GpsFix | None:
    lat, lon, alt, quality, sats, hdop, utc = cells
    if not quality:
        return None
    return GpsFix(
        source="CSV", quality=int(quality),
        lat=float(lat) if lat else None, lon=float(lon) if lon else None,
        alt=float(alt) if alt else None, sats=int(sats) if sats else None,
        hdop=float(hdop) if hdop else None,
        utc=datetime.strptime(utc, TIME_FORMAT + ".%f").replace(tzinfo=UTC) if utc else None,
    )


# ------------------------------------------------------------- SD 기록 + 위치


def save_sd_with_positions(
    path: str | Path,
    sd_times: Sequence[float],
    offset: float,
    values: Sequence[float],
    decimals: int,
    matches: Sequence[tuple[GpsFix, float] | None],
) -> None:
    """SD 기록(LUX 행)에 위치를 붙여 CSV로 저장한다. 위치가 없는 행도 빈칸으로 남긴다."""
    text = io.StringIO(newline="")
    out = csv.writer(text)
    out.writerow(SD_GPS_HEADER)
    for t, value, match in zip(sd_times, values, matches):
        fix, gap = match if match is not None else (None, None)
        out.writerow([
            datetime.fromtimestamp(t).strftime(TIME_FORMAT),
            datetime.fromtimestamp(t + offset).strftime(TIME_FORMAT),
            f"{value:.{decimals}f}", "LUX", *gps_columns(fix),
            "" if gap is None else f"{gap:.3f}",
        ])
    Path(path).write_bytes(text.getvalue().encode("utf-8-sig"))
