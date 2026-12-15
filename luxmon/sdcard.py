"""조도계 SD 카드 기록 파일(LXC01001.XLS 등) 파서.

확장자는 XLS지만 실제로는 탭 구분 텍스트이고 줄 구분은 CR(0x0D)이다.
열: Place, Date(yyyy/mm/dd), Time, Value, Unit

Value 값 중간에는 NUL(0x00) 문자가 섞여 있다 (예: "00007" + NUL + "1").
이 NUL의 의미는 실물 화면과 대조해 확인되지 않았으므로 두 가지로 읽을 수 있게 한다.

    기본 해석            NUL을 지운다        → 71
    NUL을 소수점으로     NUL을 '.'으로 본다  → 7.1

소수점이 쉼표인 값("00007,1")도 숫자로 읽는다. 실제 파일에 쉼표가 나오는지는 확인되지 않았다.

단위는 행마다 확인한다. 곡선·통계에는 LUX 행만 쓰고, 나머지 행은 제외 수로 센다.

GUI에 의존하지 않는 순수 모듈이다.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from pathlib import Path

import numpy as np

from .validity import is_lux_unit_name

_DATE_RE = re.compile(r"^(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})$")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{1,2}):(\d{1,2})$")
_NUMBER_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)$")
_LINE_RE = re.compile(rb"\r\n|\r|\n")

NUL = "\x00"


def interpret_value(raw: bytes | str, nul_as_decimal: bool = False) -> float:
    """Value 열을 숫자로 바꾼다. 실패하면 ValueError.

    nul_as_decimal=False: NUL을 지운다.            "00007\\x001" → 71
    nul_as_decimal=True:  첫 NUL을 소수점으로 본다. "00007\\x001" → 7.1
    쉼표는 어느 쪽이든 소수점으로 읽는다.          "00007,1"    → 7.1
    값에 이미 소수점이나 쉼표가 있으면 NUL은 소수점으로 보지 않고 지운다.
    """
    text = raw.decode("latin-1") if isinstance(raw, (bytes, bytearray)) else raw
    text = text.strip(" \t\r\n")
    if nul_as_decimal and NUL in text and "." not in text and "," not in text:
        text = text.replace(NUL, ".", 1)
    text = text.replace(NUL, "").replace(",", ".").strip()
    if not text:
        raise ValueError("값이 비어 있음")
    if not _NUMBER_RE.match(text):
        raise ValueError(f"숫자가 아닌 값: {text!r}")
    return float(text)


# 예전 이름. 기본 해석(NUL 제거)과 같다.
parse_value = interpret_value


@dataclass(frozen=True)
class SdRecord:
    place: str
    time: datetime
    value: float  # 기본 해석 (NUL 제거)
    unit: str
    raw_value: bytes = b""  # 파일에 있던 Value 열 그대로 (NUL 포함)

    @property
    def nul_position(self) -> int | None:
        """Value 안에서 NUL이 있는 자리 (1부터 셈). 없으면 None."""
        index = self.raw_value.strip(b" ").find(b"\x00")
        return index + 1 if index >= 0 else None

    def value_as(self, nul_as_decimal: bool) -> float:
        """고른 해석 방식으로 읽은 값."""
        if not nul_as_decimal or not self.raw_value:
            return self.value
        try:
            return interpret_value(self.raw_value, nul_as_decimal=True)
        except ValueError:
            return self.value


@dataclass
class SdLog:
    records: list[SdRecord] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # 해석하지 못한 줄에 대한 설명

    @cached_property
    def lux_records(self) -> list[SdRecord]:
        """단위가 LUX인 행만. 곡선·통계·비교에는 이것만 쓴다."""
        return [r for r in self.records if is_lux_unit_name(r.unit)]

    @cached_property
    def excluded_units(self) -> dict[str, int]:
        """LUX가 아니어서 제외한 행: {단위 이름: 행의 수}. 단위 칸이 비어 있으면 ""."""
        return dict(Counter(r.unit for r in self.records if not is_lux_unit_name(r.unit)))

    @property
    def excluded_rows(self) -> int:
        return sum(self.excluded_units.values())

    @property
    def start(self) -> datetime | None:
        """LUX 행의 첫 시각."""
        return min((r.time for r in self.lux_records), default=None)

    @property
    def end(self) -> datetime | None:
        """LUX 행의 마지막 시각."""
        return max((r.time for r in self.lux_records), default=None)

    @property
    def nul_rows(self) -> int:
        """Value에 NUL이 들어 있던 행의 수."""
        return sum(1 for r in self.records if r.nul_position is not None)

    @property
    def nul_positions(self) -> dict[int, int]:
        """{NUL이 있던 자리(1부터): 그런 행의 수}. 자리 순으로 정렬."""
        counts = Counter(r.nul_position for r in self.records if r.nul_position is not None)
        return dict(sorted(counts.items()))

    def arrays(self, nul_as_decimal: bool = False) -> tuple[np.ndarray, np.ndarray]:
        """LUX 행만 시각 순으로 정렬한 (epoch 초 배열, 값 배열).

        파일을 불러올 때 한 번만 부르고 결과를 보관해 쓴다.
        """
        rows = self.lux_records
        if not rows:
            return np.empty(0), np.empty(0)
        times = np.fromiter((r.time.timestamp() for r in rows), dtype=np.float64, count=len(rows))
        values = np.fromiter((r.value_as(nul_as_decimal) for r in rows), dtype=np.float64,
                             count=len(rows))
        order = np.argsort(times, kind="stable")
        return times[order], values[order]


def decimals_needed(values: np.ndarray, limit: int = 3) -> int:
    """값들을 정확히 표시하는 데 필요한 소수 자릿수 (0~limit)."""
    values = np.asarray(values, dtype=np.float64)
    for d in range(limit + 1):
        scaled = values * 10**d
        if np.allclose(scaled, np.round(scaled), atol=1e-6):
            return d
    return limit


def parse_sd_bytes(data: bytes) -> SdLog:
    """SD 카드 기록 파일의 내용을 해석한다."""
    log = SdLog()

    for number, raw_line in enumerate(_LINE_RE.split(data), start=1):
        if not raw_line.replace(b"\x00", b"").strip():
            continue
        fields = raw_line.split(b"\t")
        if len(fields) < 5:
            log.skipped.append(f"{number}행: 열이 {len(fields)}개 (5개여야 함)")
            continue
        # Value 열만 원본 그대로 두고, 나머지 열의 NUL은 의미가 없으므로 지운다.
        place, date_s, time_s, unit = (_clean(fields[i]) for i in (0, 1, 2, 4))
        raw_value = fields[3]

        date_m = _DATE_RE.match(date_s)
        time_m = _TIME_RE.match(time_s)
        if not date_m or not time_m:
            # 첫 줄의 머리글(Place, Date, ...)은 조용히 넘어간다.
            if not log.records and date_s.lower() == "date":
                continue
            log.skipped.append(f"{number}행: 날짜/시각 해석 실패 ({date_s!r} {time_s!r})")
            continue
        try:
            when = datetime(
                int(date_m[1]), int(date_m[2]), int(date_m[3]),
                int(time_m[1]), int(time_m[2]), int(time_m[3]),
            )
            value = interpret_value(raw_value)
        except ValueError as exc:
            log.skipped.append(f"{number}행: {exc}")
            continue

        log.records.append(
            SdRecord(place=place, time=when, value=value, unit=unit, raw_value=raw_value)
        )

    return log


def load_sd_file(path: str | Path) -> SdLog:
    """SD 카드 기록 파일을 읽어 해석한다."""
    return parse_sd_bytes(Path(path).read_bytes())


def _clean(field_bytes: bytes) -> str:
    return field_bytes.replace(b"\x00", b"").decode("latin-1").strip()
