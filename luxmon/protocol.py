"""Lutron 16자리 RS232 프레임 파서.

GUI, 시리얼 포트, 시계에 의존하지 않는 순수 모듈이다.

프레임 구조 (D15가 먼저 도착, 모두 ASCII):

    D15      시작 0x02 (STX)
    D14      '4' 고정 (다른 값이어도 해석하고 Reading.warnings에 남긴다)
    D13      '1' = 상단 표시값(조도), '2' = 하단 표시값(온도)
    D12~D11  단위 코드 2자리
    D10      극성. '0' = 양수, '1' = 음수
    D9       소수점 자릿수. '0' = 없음, '1'~'3'
    D8~D1    표시값 8자리 (D8이 최상위)
    D0       종료 0x0D (CR)

단위 코드의 근거: LX-1148SD 매뉴얼 11절 확인, 실물 미검증.
모르는 코드는 버리지 않고 "code NN"으로 표시한다.
"""

from __future__ import annotations

from dataclasses import dataclass

STX = 0x02
CR = 0x0D
FRAME_LEN = 16

CHANNEL_MAIN = "1"  # 상단 표시값: 조도
CHANNEL_SUB = "2"  # 하단 표시값: 온도

UNIT_CODES: dict[str, str] = {
    "15": "LUX",
    "16": "Ft-cd",
    "01": "°C",
    "02": "°F",
}

MAX_DECIMALS = 3

EXPECTED_D14 = "4"

# 상단 표시값(D13='1')에 이 단위가 실려 오면 조도계가 조도 모드가 아닌 것이다.
TEMPERATURE_UNIT_CODES = frozenset({"01", "02"})


class FrameError(ValueError):
    """프레임을 해석할 수 없을 때 발생한다. 메시지는 화면 표시용 한국어."""


@dataclass(frozen=True)
class Reading:
    """정상 해석된 프레임 하나."""

    channel: str  # D13
    unit_code: str  # D12~D11
    unit: str  # "LUX", "Ft-cd", "°C", "°F" 또는 "code NN"
    value: float
    decimals: int  # D9
    text: str  # 계측기 표시와 같은 자릿수의 문자열 (예: "345.6", "-12.30")
    raw: bytes  # 원본 16바이트
    d14: str = EXPECTED_D14  # 문서상 '4' 고정. 다른 값이어도 해석은 하고 warnings에 남긴다.
    warnings: tuple[str, ...] = ()  # 해석은 했지만 문서와 다른 점

    @property
    def is_main(self) -> bool:
        return self.channel == CHANNEL_MAIN

    @property
    def is_sub(self) -> bool:
        return self.channel == CHANNEL_SUB

    @property
    def unit_known(self) -> bool:
        return self.unit_code in UNIT_CODES

    @property
    def is_temperature_unit(self) -> bool:
        return self.unit_code in TEMPERATURE_UNIT_CODES


@dataclass(frozen=True)
class BadFrame:
    """STX로 시작했지만 해석에 실패한 바이트 묶음."""

    raw: bytes
    reason: str


@dataclass(frozen=True)
class Noise:
    """프레임에 속하지 않아 버린 바이트."""

    raw: bytes


Event = Reading | BadFrame | Noise


def unit_name(code: str) -> str:
    """단위 코드를 이름으로 바꾼다. 모르는 코드는 "code NN"."""
    return UNIT_CODES.get(code, f"code {code}")


def format_value(digits: int, decimals: int, negative: bool) -> str:
    """정수 표시값과 소수 자릿수로 표시 문자열을 만든다 (부동소수 오차 없음)."""
    s = str(digits)
    if decimals > 0:
        s = s.rjust(decimals + 1, "0")
        s = f"{s[:-decimals]}.{s[-decimals:]}"
    if negative and digits != 0:
        s = "-" + s
    return s


def parse_frame(raw: bytes) -> Reading:
    """16바이트 프레임 하나를 해석한다. 실패하면 FrameError."""
    raw = bytes(raw)
    if len(raw) != FRAME_LEN:
        raise FrameError(f"길이 오류: {len(raw)}바이트 (16바이트여야 함)")
    if raw[0] != STX:
        raise FrameError(f"시작 바이트 오류: 0x{raw[0]:02X} (0x02여야 함)")
    if raw[-1] != CR:
        raise FrameError(f"종료 바이트 오류: 0x{raw[-1]:02X} (0x0D여야 함)")

    # D14는 문서상 '4' 고정이지만 실물로 검증되지 않았다. 다른 값이어도
    # 나머지 자리가 올바르면 버리지 않고 해석하며, 경고만 남긴다.
    d14 = chr(raw[1])
    warnings: list[str] = []
    if d14 != EXPECTED_D14:
        warnings.append(f"D14가 '4'가 아님: {d14!r} (0x{raw[1]:02X})")

    try:
        body = raw[2:-1].decode("ascii")
    except UnicodeDecodeError:
        raise FrameError("본문에 ASCII가 아닌 바이트가 있음") from None

    channel, unit_code, polarity, dp = body[0], body[1:3], body[3], body[4]
    value_field = body[5:13]

    if not _is_digit(channel):
        raise FrameError(f"D13(표시 구분) 오류: {channel!r}")
    if not _is_digits(unit_code):
        raise FrameError(f"D12~D11(단위 코드) 오류: {unit_code!r}")
    if polarity not in "01":
        raise FrameError(f"D10(극성) 오류: {polarity!r} ('0' 또는 '1'이어야 함)")
    if not _is_digit(dp) or int(dp) > MAX_DECIMALS:
        raise FrameError(f"D9(소수점 자릿수) 오류: {dp!r} ('0'~'3'이어야 함)")

    digits_text = _value_digits(value_field)

    digits = int(digits_text)
    decimals = int(dp)
    negative = polarity == "1"
    value = digits / (10**decimals)
    if negative:
        value = -value

    return Reading(
        channel=channel,
        unit_code=unit_code,
        unit=unit_name(unit_code),
        value=value,
        decimals=decimals,
        text=format_value(digits, decimals, negative),
        raw=raw,
        d14=d14,
        warnings=tuple(warnings),
    )


def build_frame(
    channel: str,
    unit_code: str,
    digits: int,
    decimals: int = 0,
    negative: bool = False,
    d14: str = EXPECTED_D14,
) -> bytes:
    """프레임을 만든다 (시뮬레이터와 테스트용)."""
    if not 0 <= digits <= 99_999_999:
        raise ValueError("표시값은 0~99999999 범위여야 함")
    if len(channel) != 1 or len(unit_code) != 2:
        raise ValueError("channel은 1자리, unit_code는 2자리여야 함")
    if len(d14) != 1:
        raise ValueError("d14는 1자리여야 함")
    body = f"{d14}{channel}{unit_code}{1 if negative else 0}{decimals}{digits:08d}"
    return bytes([STX]) + body.encode("latin-1") + bytes([CR])


class FrameAssembler:
    """바이트 스트림에서 프레임을 잘라 낸다.

    프레임이 여러 번에 나뉘어 도착하거나 앞뒤에 잡음 바이트가 섞여도
    STX를 기준으로 다시 동기를 맞춘다.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self.good_frames = 0
        self.bad_frames = 0
        self.noise_bytes = 0

    @property
    def pending(self) -> bytes:
        """아직 프레임이 완성되지 않아 보관 중인 바이트."""
        return bytes(self._buf)

    def reset(self) -> None:
        """버퍼를 비운다 (재연결 시 사용). 누적 카운터는 유지한다."""
        self._buf.clear()

    def feed(self, data: bytes) -> list[Event]:
        """새로 받은 바이트를 넣고, 그 결과 확정된 이벤트 목록을 돌려준다."""
        events: list[Event] = []
        buf = self._buf
        buf += data

        while buf:
            start = buf.find(STX)
            if start < 0:
                self._noise(events, bytes(buf))
                buf.clear()
                break
            if start > 0:
                self._noise(events, bytes(buf[:start]))
                del buf[:start]

            # 프레임 도중에 새 STX가 나오면 앞 프레임은 잘린 것으로 본다.
            restart = buf.find(STX, 1, FRAME_LEN)
            if restart > 0:
                self._bad(events, bytes(buf[:restart]), "프레임이 중간에 끊김 (다음 시작 바이트가 먼저 도착)")
                del buf[:restart]
                continue

            if len(buf) < FRAME_LEN:
                break  # 나머지가 도착하기를 기다린다

            # 여기까지 오면 이 16바이트 안에는 다른 STX가 없다. 해석에 실패해도
            # 다시 동기를 맞출 지점이 없으므로 16바이트를 통째로 소비한다.
            candidate = bytes(buf[:FRAME_LEN])
            del buf[:FRAME_LEN]
            try:
                reading = parse_frame(candidate)
            except FrameError as exc:
                self._bad(events, candidate, str(exc))
            else:
                self.good_frames += 1
                events.append(reading)

        return events

    def _noise(self, events: list[Event], raw: bytes) -> None:
        if raw:
            self.noise_bytes += len(raw)
            events.append(Noise(raw))

    def _bad(self, events: list[Event], raw: bytes, reason: str) -> None:
        self.bad_frames += 1
        events.append(BadFrame(raw, reason))


def hex_dump(raw: bytes) -> str:
    """바이트열을 "02 34 31 ..." 형태의 16진수 문자열로 바꾼다."""
    return " ".join(f"{b:02X}" for b in raw)


def _value_digits(field: str) -> str:
    """D8~D1에서 숫자 부분만 돌려준다. 앞쪽을 채운 공백만 허용하고, 나머지는 FrameError.

    허용: "00000152", "     152". 숫자 0("00000000", "       0")도 유효한 값이다.
    오류: 전부 공백, 중간 공백("00001 34"), 끝 공백, 숫자가 아닌 문자.
    빈자리를 0으로 바꿔 읽으면 없는 값이 측정값처럼 기록되므로 그렇게 하지 않는다.
    """
    digits = field.lstrip(" ")
    if not digits:
        raise FrameError("D8~D1(표시값) 오류: 값이 비어 있음 (전부 공백)")
    if not _is_digits(digits):
        why = "숫자 뒤나 사이에 공백이 있음" if _is_digits(digits.replace(" ", "")) else "숫자가 아닌 문자"
        raise FrameError(f"D8~D1(표시값) 오류: {why} {field!r}")
    return digits


def _is_digit(ch: str) -> bool:
    return len(ch) == 1 and "0" <= ch <= "9"


def _is_digits(text: str) -> bool:
    return bool(text) and all("0" <= c <= "9" for c in text)
