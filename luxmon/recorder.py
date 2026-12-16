"""CSV 기록기. GUI에 의존하지 않는다.

기록 하나는 파일 두 개로 이루어진다.

- 연속 CSV (lux_날짜_시각.csv): 들어온 값을 모두 적는다. 지점을 누르면 그 시각에
  메모만 있는 행을 한 줄 남긴다.
- 지점 CSV (lux_날짜_시각_points.csv): 지점 측정의 기준 결과. 지점을 누른 순간에
  확정한 값이 한 번에 한 행씩 들어간다.

두 파일 모두

- UTF-8 BOM으로 저장해 Excel에서 한글이 깨지지 않는다.
- 한 줄을 쓸 때마다 디스크까지 밀어 넣으므로(fsync) 프로그램이 비정상 종료돼도
  그때까지의 데이터가 파일에 남는다.
- 한 줄을 쓰다 실패하면 쓰던 조각을 지운다. "실패"로 알린 행이 나중에 파일에
  나타나거나 다음 행과 붙어 버리지 않는다.

GPS를 쓰는 경우(gps=True) 두 파일 모두 원래 열 뒤에 GPS 열 7개가 더 붙는다.
쓰지 않으면 열 구성은 GPS 기능이 없던 때와 같다.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import datetime
from pathlib import Path

from .gps import GPS_HEADER, GpsFix, gps_columns
from .rawlog import format_stamp
from .validity import PointResult, is_lux_unit_name

HEADER = ["시각", "밀리초", "조도값", "단위", "지점 메모", "원본 프레임"]
POINT_HEADER = ["지점명", "누른 시각", "표본 수신 시각", "조도값", "단위", "상태"]
POINT_SUFFIX = "_points"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_BOM = b"\xef\xbb\xbf"


def default_filename(now: datetime, stem: str = "lux", suffix: str = ".csv", prefix: str = "") -> str:
    return f"{prefix}{stem}_{now:%Y%m%d_%H%M%S}{suffix}"


def unique_path(
    folder: str | Path,
    now: datetime,
    stem: str = "lux",
    suffix: str = ".csv",
    prefix: str = "",
) -> Path:
    """폴더 안에서 겹치지 않는 파일 경로를 만든다 (예: lux_20261215_130500.csv)."""
    return _first_free(Path(folder) / default_filename(now, stem, suffix, prefix), lambda p: [p])


def points_path(path: str | Path) -> Path:
    """연속 CSV의 경로에서 짝이 되는 지점 CSV의 경로를 만든다."""
    path = Path(path)
    return path.with_name(f"{path.stem}{POINT_SUFFIX}{path.suffix}")


def unique_record_path(folder: str | Path, now: datetime, prefix: str = "") -> Path:
    """연속 CSV와 지점 CSV가 둘 다 겹치지 않는 연속 CSV 경로를 만든다."""
    base = Path(folder) / default_filename(now, prefix=prefix)
    return _first_free(base, lambda p: [p, points_path(p)])


def _first_free(base: Path, group) -> Path:
    path, n = base, 2
    while any(p.exists() for p in group(path)):
        path = base.with_name(f"{base.stem}_{n}{base.suffix}")
        n += 1
    return path


def time_columns(when: datetime) -> list[str]:
    """"시각"과 "밀리초" 두 열의 값.

    "시각"은 Excel이 날짜로 인식하도록 초 단위로 두고, 초 아래는 "밀리초"(0~999)에 적는다.
    """
    return [when.strftime(TIME_FORMAT), str(when.microsecond // 1000)]


class _CsvFile:
    """한 줄씩 확실하게 쓰는 CSV 파일."""

    def __init__(self, path: str | Path, header: list[str]) -> None:
        self.path = Path(path)
        self._header = header
        self._file: io.FileIO | None = None
        self._size = 0  # 온전히 쓴 데까지의 길이

    @property
    def is_open(self) -> bool:
        return self._file is not None

    def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self.path, "xb", buffering=0)
        self._size = 0
        try:
            self._append(_BOM + _encode(self._header))
        except OSError:
            # 머리글도 못 쓴 빈 파일을 남기지 않는다.
            self.close()
            try:
                self.path.unlink()
            except OSError:
                pass
            raise

    def close(self) -> None:
        f, self._file = self._file, None
        if f is not None:
            f.close()

    def _write_row(self, row: list[str]) -> None:
        self._append(_encode(row))

    def _append(self, data: bytes) -> None:
        f = self._file
        if f is None:
            raise OSError("기록 파일이 열려 있지 않음")
        try:
            view = memoryview(data)
            while view:
                view = view[f.write(view):]
            self._sync(f)
        except OSError:
            try:
                f.truncate(self._size)
                f.seek(self._size)
            except OSError:
                pass
            raise
        self._size += len(data)

    def _sync(self, f: io.FileIO) -> None:
        os.fsync(f.fileno())


def _encode(row: list[str]) -> bytes:
    text = io.StringIO(newline="")
    csv.writer(text).writerow(row)
    return text.getvalue().encode("utf-8", "replace")


class CsvRecorder(_CsvFile):
    """연속 CSV: 들어온 값과 지점 메모를 시간 순으로 적는다."""

    def __init__(self, path: str | Path, gps: bool = False) -> None:
        super().__init__(path, HEADER + GPS_HEADER if gps else HEADER)
        self.gps = gps
        self.lux_rows = 0  # 조도(LUX) 행의 수
        self.other_rows = 0  # LUX가 아닌 단위로 들어온 행의 수
        self.mark_rows = 0  # 지점 메모 행의 수

    @property
    def rows(self) -> int:
        """머리글을 뺀 전체 행의 수."""
        return self.lux_rows + self.other_rows + self.mark_rows

    def write_reading(self, when: datetime, value_text: str, unit: str, raw_hex: str,
                      fix: GpsFix | None = None) -> None:
        """측정값 행 하나를 즉시 파일에 쓴다. fix는 이 값을 받은 순간의 GPS 값."""
        self._write_row([*time_columns(when), value_text, unit, "", raw_hex, *self._gps(fix)])
        if is_lux_unit_name(unit):
            self.lux_rows += 1
        else:
            self.other_rows += 1

    def write_mark(self, when: datetime, memo: str) -> None:
        """지점을 누른 시각에 메모만 있는 행을 즉시 쓴다 (조도값·단위·원본 프레임은 빈칸)."""
        self._write_row([*time_columns(when), "", "", memo, "", *self._gps(None)])
        self.mark_rows += 1

    def _gps(self, fix: GpsFix | None) -> list[str]:
        return gps_columns(fix) if self.gps else []


class PointRecorder(_CsvFile):
    """지점 CSV: 지점을 누른 순간에 확정한 값을 한 번에 한 행씩 적는다."""

    def __init__(self, path: str | Path, gps: bool = False) -> None:
        super().__init__(path, POINT_HEADER + GPS_HEADER if gps else POINT_HEADER)
        self.gps = gps
        self.rows = 0

    def write_point(self, name: str, pressed: datetime, result: PointResult,
                    fix: GpsFix | None = None) -> None:
        """fix는 확정한 조도 표본을 받은 순간의 GPS 값 (연속 CSV의 같은 행과 같은 값)."""
        s = result.sample
        self._write_row([
            name,
            format_stamp(pressed),
            format_stamp(s.time) if s else "",
            s.text if s else "",
            s.unit if s else "",
            result.status,
            *(gps_columns(fix) if self.gps else []),
        ])
        self.rows += 1
