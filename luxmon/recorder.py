"""CSV 기록기. GUI에 의존하지 않는다.

- UTF-8 BOM으로 저장해 Excel에서 한글이 깨지지 않는다.
- 한 줄을 쓸 때마다 flush + fsync 하므로 프로그램이 비정상 종료돼도
  그때까지의 데이터가 파일에 남는다.
- "시각" 열은 Excel이 날짜로 인식하도록 초 단위로 두고, 초 아래는 바로 뒤의
  "밀리초" 열(0~999)에 따로 적는다.
- 지점 메모는 바로 다음에 들어오는 조도 행에 붙인다. 일정 시간 안에
  조도 행이 없으면 메모만 있는 행으로 따로 남긴다.
"""

from __future__ import annotations

import csv
import os
from datetime import datetime, timedelta
from pathlib import Path

HEADER = ["시각", "밀리초", "조도값", "단위", "지점 메모", "원본 프레임"]
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
MEMO_SEPARATOR = " / "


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
    folder = Path(folder)
    base = folder / default_filename(now, stem, suffix, prefix)
    path = base
    n = 2
    while path.exists():
        path = base.with_name(f"{base.stem}_{n}{base.suffix}")
        n += 1
    return path


def time_columns(when: datetime) -> list[str]:
    """"시각"과 "밀리초" 두 열의 값."""
    return [when.strftime(TIME_FORMAT), str(when.microsecond // 1000)]


class CsvRecorder:
    def __init__(self, path: str | Path, memo_wait: float = 2.0) -> None:
        self.path = Path(path)
        self.rows = 0
        self._memo_wait = timedelta(seconds=memo_wait)
        self._pending: list[tuple[datetime, str]] = []
        self._file = None
        self._writer = None

    @property
    def is_open(self) -> bool:
        return self._file is not None

    def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # utf-8-sig: 파일 맨 앞에 BOM을 쓴다. newline="": csv 모듈이 줄바꿈을 직접 관리한다.
        self._file = open(self.path, "x", encoding="utf-8-sig", newline="")
        self._writer = csv.writer(self._file)
        self._write(HEADER, count=False)

    def add_mark(self, when: datetime, memo: str) -> None:
        """지점 메모를 예약한다. 다음 조도 행에 붙는다."""
        self._pending.append((when, memo))

    def write_reading(self, when: datetime, value_text: str, unit: str, raw_hex: str) -> None:
        """조도 행 하나를 즉시 파일에 쓴다. 예약된 지점 메모가 있으면 함께 쓴다."""
        memo = MEMO_SEPARATOR.join(m for _, m in self._pending)
        self._pending.clear()
        self._write([*time_columns(when), value_text, unit, memo, raw_hex])

    def flush_stale_marks(self, now: datetime) -> int:
        """조도 행을 기다리다 시간이 지난 메모를 메모만 있는 행으로 쓴다."""
        stale = [(t, m) for t, m in self._pending if now - t >= self._memo_wait]
        if not stale:
            return 0
        self._pending = [(t, m) for t, m in self._pending if now - t < self._memo_wait]
        for when, memo in stale:
            self._write_memo_only(when, memo)
        return len(stale)

    def close(self) -> None:
        if self._file is None:
            return
        try:
            for when, memo in self._pending:
                self._write_memo_only(when, memo)
            self._pending.clear()
        finally:
            f, self._file, self._writer = self._file, None, None
            f.close()

    def _write_memo_only(self, when: datetime, memo: str) -> None:
        self._write([*time_columns(when), "", "", memo, ""])

    def _write(self, row: list[str], count: bool = True) -> None:
        if self._file is None or self._writer is None:
            raise OSError("기록 파일이 열려 있지 않음")
        self._writer.writerow(row)
        self._file.flush()
        os.fsync(self._file.fileno())
        if count:
            self.rows += 1
