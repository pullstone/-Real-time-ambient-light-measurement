"""포트에서 받은 원본 바이트를 그대로 파일에 남긴다.

프레임 형식이 문서와 달라 해석에 실패하더라도, 이 파일만 있으면 나중에
무엇이 들어왔는지 정확히 알 수 있다. GUI에 의존하지 않는다.

한 줄 형식 (탭 구분):

    2026-12-15 13:05:22.123<TAB>02 34 31 31 35 30 31 30 30 30 30 33 34 35 36 0D

- 앞: PC가 그 바이트 묶음을 읽은 시각 (밀리초까지)
- 뒤: 읽은 바이트를 순서대로 적은 16진수

한 줄이 프레임 하나와 일치하지는 않는다. 포트에서 한 번에 읽힌 만큼이 한 줄이다.
"""

from __future__ import annotations

import os
import threading
from datetime import datetime
from pathlib import Path

from .protocol import hex_dump

STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


def format_stamp(when: datetime) -> str:
    return f"{when.strftime(STAMP_FORMAT)}.{when.microsecond // 1000:03d}"


class RawCapture:
    """원본 바이트 기록 파일. write()는 수신 스레드에서, open/close는 화면 스레드에서 부른다."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.bytes_written = 0
        self._file = None
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        return self._file is not None

    def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self.path, "x", encoding="ascii", newline="\n")

    def write(self, when: datetime, data: bytes) -> None:
        """받은 바이트를 한 줄로 쓰고 바로 flush + fsync 한다. 닫힌 뒤에는 아무것도 하지 않는다."""
        if not data:
            return
        line = f"{format_stamp(when)}\t{hex_dump(data)}\n"
        with self._lock:
            if self._file is None:
                return
            self._file.write(line)
            self._file.flush()
            # flush만으로는 Windows 탐색기에 파일 크기가 0으로 보이고, PC가 갑자기
            # 꺼지면 잃을 수 있다. CSV 기록과 같이 디스크까지 내보낸다.
            os.fsync(self._file.fileno())
            self.bytes_written += len(data)

    def close(self) -> None:
        with self._lock:
            f, self._file = self._file, None
        if f is not None:
            f.close()


def read_raw_log(path: str | Path) -> list[tuple[datetime, bytes]]:
    """원본 바이트 기록 파일을 다시 읽는다 (나중에 파서를 고쳐 재해석할 때 쓴다)."""
    chunks: list[tuple[datetime, bytes]] = []
    for line in Path(path).read_text(encoding="ascii").splitlines():
        if not line.strip():
            continue
        stamp, _, hex_part = line.partition("\t")
        when = datetime.strptime(stamp[:19], STAMP_FORMAT).replace(
            microsecond=int(stamp[20:23] or 0) * 1000
        )
        chunks.append((when, bytes.fromhex(hex_part)))
    return chunks
