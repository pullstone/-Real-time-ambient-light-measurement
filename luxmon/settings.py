"""설정 저장과 복원 (INI 파일).

기본 위치: %APPDATA%\\LuxMonitor\\LX1148SD-Monitor.ini
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, QSettings, QStandardPaths

from .sources import GPS_BAUDRATE
from .validity import BASE_INTERVAL_DEFAULT, clamp_base_interval

ORGANIZATION = "LuxMonitor"
APPLICATION = "LX1148SD-Monitor"


def default_save_dir() -> str:
    docs = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
    base = Path(docs) if docs else Path.home()
    return str(base / "LuxMonitor")


class AppSettings:
    def __init__(self, path: str | None = None) -> None:
        if path:
            self._s = QSettings(str(path), QSettings.Format.IniFormat)
        else:
            self._s = QSettings(
                QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORGANIZATION, APPLICATION
            )

    @property
    def file_name(self) -> str:
        return self._s.fileName()

    def sync(self) -> None:
        self._s.sync()

    # 마지막으로 쓴 포트
    @property
    def port(self) -> str:
        return str(self._s.value("serial/port", "") or "")

    @port.setter
    def port(self, value: str) -> None:
        self._s.setValue("serial/port", value)

    @property
    def dtr(self) -> bool:
        return self._bool("serial/dtr", True)

    @dtr.setter
    def dtr(self, value: bool) -> None:
        self._s.setValue("serial/dtr", bool(value))

    @property
    def rts(self) -> bool:
        # v1.1부터 새로 설치했을 때의 기본값은 DTR 켬 / RTS 끔이다.
        # 이미 저장된 값이 있으면 그 값을 그대로 쓴다.
        return self._bool("serial/rts", False)

    @rts.setter
    def rts(self, value: bool) -> None:
        self._s.setValue("serial/rts", bool(value))

    @property
    def auto_reconnect(self) -> bool:
        return self._bool("serial/auto_reconnect", True)

    @auto_reconnect.setter
    def auto_reconnect(self, value: bool) -> None:
        self._s.setValue("serial/auto_reconnect", bool(value))

    # 기준 간격 T(초). 지점 유효 한계(3T)와 갱신 경고(5T)의 기준이다.
    @property
    def base_interval(self) -> float:
        return clamp_base_interval(self._s.value("timing/base_interval", BASE_INTERVAL_DEFAULT))

    @base_interval.setter
    def base_interval(self, value: float) -> None:
        self._s.setValue("timing/base_interval", clamp_base_interval(value))

    # GPS 수신기의 포트. 빈 문자열이면 GPS를 쓰지 않는다.
    @property
    def gps_port(self) -> str:
        return str(self._s.value("gps/port", "") or "")

    @gps_port.setter
    def gps_port(self, value: str) -> None:
        self._s.setValue("gps/port", value)

    @property
    def gps_baudrate(self) -> int:
        try:
            value = int(self._s.value("gps/baudrate", GPS_BAUDRATE))
        except (TypeError, ValueError):
            return GPS_BAUDRATE
        return value if value > 0 else GPS_BAUDRATE

    @gps_baudrate.setter
    def gps_baudrate(self, value: int) -> None:
        self._s.setValue("gps/baudrate", int(value))

    @property
    def save_dir(self) -> str:
        return str(self._s.value("record/save_dir", "") or "") or default_save_dir()

    @save_dir.setter
    def save_dir(self, value: str) -> None:
        self._s.setValue("record/save_dir", value)

    # 연결되면 자동으로 기록 시작
    @property
    def auto_record(self) -> bool:
        return self._bool("record/auto_start", True)

    @auto_record.setter
    def auto_record(self, value: bool) -> None:
        self._s.setValue("record/auto_start", bool(value))

    # 포트에서 받은 원본 바이트를 파일로 저장
    @property
    def raw_capture(self) -> bool:
        return self._bool("diag/raw_capture", True)

    @raw_capture.setter
    def raw_capture(self, value: bool) -> None:
        self._s.setValue("diag/raw_capture", bool(value))

    @property
    def sd_dir(self) -> str:
        return str(self._s.value("sd/last_dir", "") or "")

    @sd_dir.setter
    def sd_dir(self, value: str) -> None:
        self._s.setValue("sd/last_dir", value)

    @property
    def range_key(self) -> str:
        return str(self._s.value("view/range", "5m") or "5m")

    @range_key.setter
    def range_key(self, value: str) -> None:
        self._s.setValue("view/range", value)

    @property
    def geometry(self) -> QByteArray | None:
        value = self._s.value("view/geometry")
        return value if isinstance(value, QByteArray) and not value.isEmpty() else None

    @geometry.setter
    def geometry(self, value: QByteArray) -> None:
        self._s.setValue("view/geometry", value)

    def _bool(self, key: str, default: bool) -> bool:
        value = self._s.value(key, default)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
