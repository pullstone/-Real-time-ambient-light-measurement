"""프레임 분류와 표본 유효성 규칙.

"어떤 프레임이 유효한 조도(LUX)인가", "지점을 눌렀을 때 그 값을 써도 되는가",
"지금 어떤 경고를 보여야 하는가"를 정한다. 화면(Qt)이나 시리얼 포트에 의존하지 않는
순수 모듈이므로, 화면이 없는 장치에서도 같은 규칙을 그대로 쓸 수 있다.

시각은 모두 호출하는 쪽이 넘겨 준다.

- mono: 단조 시계 값(초). 표본의 나이와 경고 판정에 쓴다. 프레임의 mono는 수신
  스레드가 그 프레임을 다 받은 시점에 찍은 값이어야 한다. 화면에 늦게 도착했다고
  해서 새 값으로 취급하면 안 되기 때문이다.
- when: 실제 시각(datetime). 파일에 적는 용도로만 보관한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from .protocol import CHANNEL_MAIN, CHANNEL_SUB, TEMPERATURE_UNIT_CODES, Reading

# ------------------------------------------------------------------ 프레임 분류

LUX_UNIT_CODE = "15"
LUX_UNIT_NAME = "LUX"


class FrameKind(str, Enum):
    LUX = "lux"  # 유효 LUX: 상단(D13='1') + 단위 코드 15
    UPPER_TEMP = "upper_temp"  # 상단 온도: 상단 + 코드 01·02 (조도 모드 아님)
    UPPER_OTHER = "upper_other"  # 상단 타 단위: 상단 + 그 밖의 코드 (Ft-cd 16, 미확인 코드)
    LOWER_TEMP = "lower_temp"  # 하단 온도: 하단(D13='2') + 코드 01·02
    LOWER_OTHER = "lower_other"  # 하단 기타: 하단 + 그 밖의 코드
    OTHER_CHANNEL = "other_channel"  # 기타 채널: D13이 '1'도 '2'도 아님


def classify(reading: Reading) -> FrameKind:
    """정상 해석된 프레임 하나를 분류한다."""
    if reading.channel == CHANNEL_MAIN:
        if reading.unit_code == LUX_UNIT_CODE:
            return FrameKind.LUX
        if reading.unit_code in TEMPERATURE_UNIT_CODES:
            return FrameKind.UPPER_TEMP
        return FrameKind.UPPER_OTHER
    if reading.channel == CHANNEL_SUB:
        if reading.unit_code in TEMPERATURE_UNIT_CODES:
            return FrameKind.LOWER_TEMP
        return FrameKind.LOWER_OTHER
    return FrameKind.OTHER_CHANNEL


def is_lux_unit_name(text: str) -> bool:
    """파일에 적힌 단위 이름이 LUX인지 (대소문자·앞뒤 공백 무시). SD 파일의 행 판정에 쓴다."""
    return text.strip().upper() == LUX_UNIT_NAME


# ------------------------------------------------------------- 기준 간격과 배수

BASE_INTERVAL_DEFAULT = 1.0  # T (초)
BASE_INTERVAL_MIN = 0.2
BASE_INTERVAL_MAX = 60.0

POINT_LIMIT_FACTOR = 3  # 표본 나이가 3T 이상이면 지점에 쓸 수 없다
STALE_FACTOR = 5  # 5T 이상 갱신이 없으면 경고한다

# "정확히 3T(5T)"가 부동소수 오차로 경계 안쪽에 떨어지지 않게 하는 여유(초).
_EDGE = 1e-6


def clamp_base_interval(value: float) -> float:
    """기준 간격 T를 허용 범위(0.2~60초)로 맞춘다. 숫자가 아니면 기본값."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return BASE_INTERVAL_DEFAULT
    if value != value:  # NaN
        return BASE_INTERVAL_DEFAULT
    return min(BASE_INTERVAL_MAX, max(BASE_INTERVAL_MIN, value))


# ------------------------------------------------------------------ 표본과 판정


@dataclass(frozen=True)
class LuxSample:
    """유효 LUX 표본 하나."""

    mono: float  # 수신 스레드가 찍은 단조 시계 값
    time: datetime  # 수신한 실제 시각
    value: float
    text: str  # 계측기 표시와 같은 자릿수의 문자열
    unit: str  # 항상 "LUX"
    decimals: int
    raw: bytes


class Invalid(str, Enum):
    """유효 LUX 표본이 없는 까닭."""

    NEVER = "수신된 조도 없음"
    LINK_DOWN = "연결 안 됨"
    RECONNECTED = "재연결 후 조도 미수신"
    UPPER_TEMP = "조도 모드 아님"
    UPPER_OTHER = "LUX 아님"


class Alert(str, Enum):
    """표시 카드에 보일 경고. 한 번에 하나이며, 아래 순서가 우선순위다."""

    NO_DATA = "no_data"  # 1. 수신 없음: 어떤 프레임도 5T 이상 들어오지 않음
    WRONG_MODE = "wrong_mode"  # 2. 조도 모드 아님: 상단 온도 수신 중
    NOT_LUX = "not_lux"  # 3. LUX 아님 · 집계 제외: 상단 타 단위 수신 중
    LUX_STALE = "lux_stale"  # 4. 통신 중 · 조도 갱신 없음: 프레임은 오는데 유효 LUX가 5T 이상 없음
    NONE = "none"


STATUS_OK = "정상"
STATUS_NO_VALUE = "값 없음"


@dataclass(frozen=True)
class PointResult:
    """지점을 누른 순간의 판정. 한 번 만들어지면 바뀌지 않는다."""

    sample: LuxSample | None  # 쓸 수 있는 표본. 없으면 None
    status: str  # "정상" 또는 "값 없음: 사유"
    age: float | None = None  # 누른 시점의 표본 나이(초). 표본이 아예 없었으면 None

    @property
    def ok(self) -> bool:
        return self.sample is not None


class SampleTracker:
    """마지막 정상 프레임과 마지막 유효 LUX를 따로 관리하고 판정을 내린다.

    쓰는 순서: 포트가 열리면 on_connected(), 정상 프레임마다 on_reading(),
    끊기거나 해제하면 on_link_lost(). 연결되지 않은 동안 들어온 프레임(해제 직전에
    받아 둔 것이 늦게 도착한 경우)은 분류만 하고 상태에는 반영하지 않는다.
    """

    def __init__(self, base_interval: float = BASE_INTERVAL_DEFAULT) -> None:
        self._t = clamp_base_interval(base_interval)
        self._connected = False
        self._was_connected = False
        self._link_since = 0.0
        self._last_frame_mono: float | None = None  # 마지막 정상 프레임(종류 무관)
        self._last_lux_mono: float | None = None  # 마지막 유효 LUX (무효화돼도 이 연결 동안 유지)
        self._sample: LuxSample | None = None  # 마지막 유효 LUX. 무효화되면 None
        self._invalid = Invalid.NEVER
        self._other_unit = ""  # 상단 타 단위일 때 그 단위 이름
        self._upper: FrameKind | None = None  # 가장 최근 상단 프레임의 종류
        self._upper_mono = 0.0  # 그 프레임을 받은 시점

    # ---- 기준 간격

    @property
    def base_interval(self) -> float:
        return self._t

    @base_interval.setter
    def base_interval(self, value: float) -> None:
        self._t = clamp_base_interval(value)

    @property
    def point_limit(self) -> float:
        """지점 유효 한계(초) = 3T."""
        return POINT_LIMIT_FACTOR * self._t

    @property
    def stale_limit(self) -> float:
        """갱신 경고 한계(초) = 5T."""
        return STALE_FACTOR * self._t

    # ---- 상태 읽기

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def sample(self) -> LuxSample | None:
        """마지막 유효 LUX (나이는 따지지 않는다). 무효화됐으면 None."""
        return self._sample

    @property
    def last_frame_mono(self) -> float | None:
        return self._last_frame_mono

    @property
    def upper_kind(self) -> FrameKind | None:
        return self._upper

    # ---- 연결 상태

    def on_connected(self, mono: float) -> None:
        """포트가 열렸다 (처음 연결이든 재연결이든). 이전 유효 LUX는 즉시 무효가 된다."""
        self._sample = None
        self._invalid = Invalid.RECONNECTED if self._was_connected else Invalid.NEVER
        self._connected = True
        self._was_connected = True
        self._link_since = mono
        self._last_frame_mono = None
        self._last_lux_mono = None
        self._upper = None
        self._other_unit = ""

    def on_link_lost(self) -> None:
        """연결이 끊겼거나 해제했다. 이전 유효 LUX는 즉시 무효가 된다."""
        self._sample = None
        self._invalid = Invalid.LINK_DOWN
        self._connected = False
        self._last_frame_mono = None
        self._last_lux_mono = None
        self._upper = None
        self._other_unit = ""

    # ---- 프레임

    def on_reading(self, reading: Reading, mono: float, when: datetime) -> FrameKind:
        """정상 프레임 하나를 반영하고 그 종류를 돌려준다.

        하단 프레임과 기타 채널 프레임은 "마지막 정상 프레임" 시각만 갱신하고
        유효 LUX에는 손대지 않는다. 상단 온도·타 단위 프레임은 경과 시간과
        관계없이 이전 유효 LUX를 즉시 무효화한다.
        """
        kind = classify(reading)
        if not self._connected:
            return kind
        self._last_frame_mono = mono
        if kind is FrameKind.LUX:
            self._sample = LuxSample(
                mono=mono,
                time=when,
                value=reading.value,
                text=reading.text,
                unit=LUX_UNIT_NAME,
                decimals=reading.decimals,
                raw=reading.raw,
            )
            self._last_lux_mono = mono
            self._other_unit = ""
        elif kind is FrameKind.UPPER_TEMP:
            self._sample = None
            self._invalid = Invalid.UPPER_TEMP
            self._other_unit = ""
        elif kind is FrameKind.UPPER_OTHER:
            self._sample = None
            self._invalid = Invalid.UPPER_OTHER
            self._other_unit = reading.unit
        else:
            return kind  # 하단·기타 채널: 상단 표시 상태는 그대로 둔다
        self._upper = kind
        self._upper_mono = mono
        return kind

    # ---- 판정

    def lux_age(self, mono: float) -> float | None:
        """마지막 유효 LUX의 나이(초). 유효 LUX가 없으면 None."""
        return None if self._sample is None else mono - self._sample.mono

    def point(self, mono: float) -> PointResult:
        """지금(mono) 지점을 누르면 쓸 값. 나이가 3T 이상이면 쓸 수 없다 (정확히 3T도 안 됨)."""
        sample = self._sample
        if sample is None:
            reason = self._invalid.value
            if self._invalid is Invalid.UPPER_OTHER and self._other_unit:
                reason = f"{reason} ({self._other_unit})"
            return PointResult(None, f"{STATUS_NO_VALUE}: {reason}")
        age = mono - sample.mono
        if age >= self.point_limit - _EDGE:
            return PointResult(None, f"{STATUS_NO_VALUE}: 표본 경과 {age:.1f}초", age)
        return PointResult(sample, STATUS_OK, age)

    def alert(self, mono: float) -> Alert:
        """지금 보일 경고 (우선순위 순으로 하나)."""
        if not self._connected:
            return Alert.NONE
        limit = self.stale_limit - _EDGE
        if self.idle_seconds(mono) >= limit:
            return Alert.NO_DATA
        # 상단 온도·타 단위 경고는 그 프레임이 "들어오고 있는" 동안만 보인다. 상단이 끊기고
        # 하단만 오면 5T 뒤에는 "조도 갱신 없음"으로 넘어간다.
        if mono - self._upper_mono < limit:
            if self._upper is FrameKind.UPPER_TEMP:
                return Alert.WRONG_MODE
            if self._upper is FrameKind.UPPER_OTHER:
                return Alert.NOT_LUX
        if self.lux_wait_seconds(mono) >= limit:
            return Alert.LUX_STALE
        return Alert.NONE

    def idle_seconds(self, mono: float) -> float:
        """마지막 정상 프레임(없으면 연결 시점) 뒤로 흐른 시간."""
        ref = self._last_frame_mono if self._last_frame_mono is not None else self._link_since
        return mono - ref

    def lux_wait_seconds(self, mono: float) -> float:
        """마지막 유효 LUX(이 연결에서 받은 적이 없으면 연결 시점) 뒤로 흐른 시간."""
        ref = self._last_lux_mono if self._last_lux_mono is not None else self._link_since
        return mono - ref
