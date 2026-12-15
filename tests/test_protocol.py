"""프레임 파서 단위 테스트."""

import pytest

from luxmon.protocol import (
    BadFrame,
    FrameAssembler,
    FrameError,
    Noise,
    Reading,
    build_frame,
    format_value,
    hex_dump,
    parse_frame,
    unit_name,
)

# 작업 지시서의 예: 0x02 + "4115010000" + "3456" + 0x0D → 345.6 LUX
EXAMPLE = b"\x02" + b"4115010000" + b"3456" + b"\x0d"


def readings(events):
    return [e for e in events if isinstance(e, Reading)]


def bad(events):
    return [e for e in events if isinstance(e, BadFrame)]


def noise(events):
    return [e for e in events if isinstance(e, Noise)]


# ---------------------------------------------------------------- 정상 프레임


def test_example_frame():
    assert len(EXAMPLE) == 16
    r = parse_frame(EXAMPLE)
    assert r.channel == "1"
    assert r.is_main and not r.is_sub
    assert r.unit_code == "15"
    assert r.unit == "LUX"
    assert r.unit_known
    assert r.decimals == 1
    assert r.value == pytest.approx(345.6)
    assert r.text == "345.6"
    assert r.raw == EXAMPLE


@pytest.mark.parametrize(
    "code, name",
    [("15", "LUX"), ("16", "Ft-cd"), ("01", "°C"), ("02", "°F")],
)
def test_known_unit_codes(code, name):
    r = parse_frame(build_frame("1", code, 1234))
    assert r.unit == name
    assert r.unit_known


def test_temperature_channel():
    r = parse_frame(build_frame("2", "01", 235, decimals=1))
    assert r.is_sub and not r.is_main
    assert r.unit == "°C"
    assert r.text == "23.5"


def test_assembler_single_frame():
    asm = FrameAssembler()
    events = asm.feed(EXAMPLE)
    assert len(events) == 1
    assert events[0].text == "345.6"
    assert (asm.good_frames, asm.bad_frames, asm.noise_bytes) == (1, 0, 0)
    assert asm.pending == b""


def test_assembler_several_frames_in_one_chunk():
    asm = FrameAssembler()
    data = build_frame("1", "15", 100) + build_frame("2", "01", 251, 1) + build_frame("1", "15", 101)
    events = asm.feed(data)
    assert [e.text for e in readings(events)] == ["100", "25.1", "101"]
    assert asm.good_frames == 3


# ------------------------------------------------- 프레임이 쪼개져 도착한 경우


@pytest.mark.parametrize("split", range(1, 16))
def test_frame_split_in_two(split):
    asm = FrameAssembler()
    first = asm.feed(EXAMPLE[:split])
    assert first == []
    assert asm.pending == EXAMPLE[:split]
    second = asm.feed(EXAMPLE[split:])
    assert len(second) == 1
    assert second[0].text == "345.6"
    assert asm.bad_frames == 0 and asm.noise_bytes == 0


def test_frame_arriving_byte_by_byte():
    asm = FrameAssembler()
    out = []
    for b in EXAMPLE * 3:
        out += asm.feed(bytes([b]))
    assert [e.text for e in readings(out)] == ["345.6"] * 3
    assert asm.bad_frames == 0


def test_split_across_frame_boundary():
    asm = FrameAssembler()
    data = EXAMPLE + build_frame("1", "15", 9999)
    out = asm.feed(data[:20]) + asm.feed(data[20:])
    assert [e.text for e in readings(out)] == ["345.6", "9999"]


def test_empty_feed():
    asm = FrameAssembler()
    assert asm.feed(b"") == []


# --------------------------------------------------- 잡음 바이트가 섞인 경우


def test_noise_before_frame():
    asm = FrameAssembler()
    events = asm.feed(b"\xff\x00garbage" + EXAMPLE)
    assert [e.text for e in readings(events)] == ["345.6"]
    assert noise(events)[0].raw == b"\xff\x00garbage"
    assert asm.noise_bytes == 9
    assert asm.bad_frames == 0


def test_noise_after_frame():
    asm = FrameAssembler()
    events = asm.feed(EXAMPLE + b"\x0a\xfe\x7f")
    assert [e.text for e in readings(events)] == ["345.6"]
    assert asm.noise_bytes == 3
    assert asm.pending == b""


def test_noise_between_frames():
    asm = FrameAssembler()
    events = asm.feed(b"\x00" + EXAMPLE + b"\r\n??" + EXAMPLE + b"\xaa")
    assert [e.text for e in readings(events)] == ["345.6", "345.6"]
    assert asm.noise_bytes == 1 + 4 + 1
    assert asm.bad_frames == 0


def test_only_noise():
    asm = FrameAssembler()
    events = asm.feed(b"\xff" * 40)
    assert readings(events) == []
    assert asm.noise_bytes == 40
    assert asm.pending == b""


def test_truncated_frame_then_good_frame_recovers():
    """케이블 접촉 불량 등으로 프레임 앞부분만 온 뒤 다음 프레임이 온 경우."""
    asm = FrameAssembler()
    events = asm.feed(EXAMPLE[:7] + EXAMPLE)
    assert [e.text for e in readings(events)] == ["345.6"]
    assert len(bad(events)) == 1
    assert bad(events)[0].raw == EXAMPLE[:7]
    assert asm.bad_frames == 1


def test_stray_stx_in_noise_does_not_swallow_next_frame():
    asm = FrameAssembler()
    events = asm.feed(b"\x02\x99\x98" + EXAMPLE + EXAMPLE)
    assert [e.text for e in readings(events)] == ["345.6", "345.6"]
    assert asm.bad_frames == 1


def test_wrong_terminator_resyncs():
    asm = FrameAssembler()
    broken = EXAMPLE[:-1] + b"\x0a"
    events = asm.feed(broken + EXAMPLE)
    assert [e.text for e in readings(events)] == ["345.6"]
    assert len(bad(events)) == 1
    assert "종료" in bad(events)[0].reason


def test_corrupted_digit_is_counted_not_crashing():
    asm = FrameAssembler()
    broken = bytearray(EXAMPLE)
    broken[10] = ord("?")
    events = asm.feed(bytes(broken) + EXAMPLE)
    assert [e.text for e in readings(events)] == ["345.6"]
    assert asm.bad_frames == 1
    assert bad(events)[0].raw == bytes(broken)


def test_reset_drops_partial_frame():
    asm = FrameAssembler()
    asm.feed(EXAMPLE[:5])
    asm.reset()
    events = asm.feed(EXAMPLE)
    assert [e.text for e in readings(events)] == ["345.6"]
    assert asm.bad_frames == 0


# ------------------------------------------------------------ 모르는 단위 코드


@pytest.mark.parametrize("code", ["99", "00", "17", "03"])
def test_unknown_unit_code_is_kept(code):
    asm = FrameAssembler()
    events = asm.feed(build_frame("1", code, 777))
    assert len(events) == 1
    r = events[0]
    assert isinstance(r, Reading)
    assert r.unit == f"code {code}"
    assert not r.unit_known
    assert r.value == 777
    assert asm.bad_frames == 0


def test_unit_name():
    assert unit_name("15") == "LUX"
    assert unit_name("42") == "code 42"


def test_unknown_channel_is_kept():
    r = parse_frame(build_frame("3", "15", 5))
    assert not r.is_main and not r.is_sub
    assert r.value == 5


# ------------------------------------------------------------------- 음수


def test_negative_value():
    r = parse_frame(build_frame("2", "01", 125, decimals=1, negative=True))
    assert r.value == pytest.approx(-12.5)
    assert r.text == "-12.5"


def test_negative_integer():
    r = parse_frame(build_frame("1", "15", 42, negative=True))
    assert r.value == -42
    assert r.text == "-42"


def test_negative_zero_has_no_sign():
    r = parse_frame(build_frame("2", "01", 0, decimals=1, negative=True))
    assert r.value == 0
    assert r.text == "0.0"


# ----------------------------------------------------------- 소수점 0~3자리


@pytest.mark.parametrize(
    "decimals, value, text",
    [
        (0, 3456.0, "3456"),
        (1, 345.6, "345.6"),
        (2, 34.56, "34.56"),
        (3, 3.456, "3.456"),
    ],
)
def test_decimal_places(decimals, value, text):
    r = parse_frame(build_frame("1", "15", 3456, decimals=decimals))
    assert r.decimals == decimals
    assert r.value == pytest.approx(value)
    assert r.text == text


@pytest.mark.parametrize(
    "digits, decimals, text",
    [(5, 0, "5"), (5, 1, "0.5"), (5, 2, "0.05"), (5, 3, "0.005"), (0, 3, "0.000")],
)
def test_small_values_keep_leading_zero(digits, decimals, text):
    assert parse_frame(build_frame("1", "15", digits, decimals=decimals)).text == text
    assert format_value(digits, decimals, False) == text


def test_full_eight_digits():
    r = parse_frame(build_frame("1", "15", 12345678, decimals=2))
    assert r.text == "123456.78"
    assert r.value == pytest.approx(123456.78)


def test_space_padded_value_field():
    raw = b"\x02" + b"411500" + b"    3456" + b"\x0d"
    r = parse_frame(raw)
    assert r.value == 3456


# -------------------------------------------------------------- 잘못된 프레임


def test_parse_rejects_wrong_length():
    with pytest.raises(FrameError):
        parse_frame(EXAMPLE[:-1])
    with pytest.raises(FrameError):
        parse_frame(EXAMPLE + b"\x0d")


def test_parse_rejects_missing_stx():
    with pytest.raises(FrameError):
        parse_frame(b"\x03" + EXAMPLE[1:])


# ------------------------------------------- v1.1: D14가 달라도 해석 (관대한 해석)


def test_normal_frame_has_no_warnings():
    r = parse_frame(EXAMPLE)
    assert r.d14 == "4"
    assert r.warnings == ()


@pytest.mark.parametrize("d14", [b"5", b"0", b"A", b" ", b"\xff", b"\x00"])
def test_wrong_d14_is_parsed_with_a_warning(d14):
    """D14가 '4'가 아니어도 나머지 자리가 올바르면 버리지 않는다."""
    raw = bytearray(EXAMPLE)
    raw[1:2] = d14
    r = parse_frame(bytes(raw))
    assert (r.value, r.unit, r.text, r.channel) == (345.6, "LUX", "345.6", "1")
    assert r.d14 == d14.decode("latin-1")
    assert len(r.warnings) == 1 and "D14" in r.warnings[0]
    assert r.raw == bytes(raw)


def test_wrong_d14_does_not_excuse_other_errors():
    raw = bytearray(EXAMPLE)
    raw[1] = ord("5")
    raw[5] = ord("2")  # 극성 자리 오류
    with pytest.raises(FrameError, match="D10"):
        parse_frame(bytes(raw))


def test_assembler_counts_wrong_d14_frames_as_good():
    asm = FrameAssembler()
    events = asm.feed(build_frame("1", "15", 3456, decimals=1, d14="7") * 3)
    assert [r.text for r in readings(events)] == ["345.6"] * 3
    assert bad(events) == [] and noise(events) == []
    assert asm.good_frames == 3 and asm.bad_frames == 0
    assert all(r.d14 == "7" and r.warnings for r in readings(events))


def test_build_frame_with_d14():
    raw = build_frame("1", "15", 1, d14="9")
    assert raw[1:2] == b"9" and len(raw) == 16
    with pytest.raises(ValueError):
        build_frame("1", "15", 1, d14="44")


@pytest.mark.parametrize(
    "code, expected", [("01", True), ("02", True), ("15", False), ("16", False), ("99", False)]
)
def test_temperature_unit_flag(code, expected):
    assert parse_frame(build_frame("1", code, 235, decimals=1)).is_temperature_unit is expected


def test_parse_rejects_bad_polarity():
    raw = bytearray(EXAMPLE)
    raw[5] = ord("2")
    with pytest.raises(FrameError, match="D10"):
        parse_frame(bytes(raw))


@pytest.mark.parametrize("dp", [b"4", b"9", b"x"])
def test_parse_rejects_bad_decimal_point(dp):
    raw = bytearray(EXAMPLE)
    raw[6:7] = dp
    with pytest.raises(FrameError, match="D9"):
        parse_frame(bytes(raw))


def test_parse_rejects_non_ascii():
    raw = bytearray(EXAMPLE)
    raw[9] = 0xFF
    with pytest.raises(FrameError):
        parse_frame(bytes(raw))


def value_frame(field: bytes) -> bytes:
    assert len(field) == 8
    return b"\x02" + b"411500" + field + b"\x0d"


@pytest.mark.parametrize(
    "field", [b"        ", b"00001 34", b"1 2 3 4 ", b"  1 2345", b"00015 00", b"0000152 ", b"152     "]
)
def test_parse_rejects_blank_inside_after_or_everywhere(field):
    """전부 공백, 중간 공백, 끝 공백은 오류다. 빈자리를 0으로 읽지 않는다."""
    with pytest.raises(FrameError, match="D8~D1"):
        parse_frame(value_frame(field))


@pytest.mark.parametrize("field", [b"   \x00    ", b"    -152", b"   15.2 ", b"\t\t\t\t\t152"])
def test_parse_rejects_other_characters_in_value(field):
    with pytest.raises(FrameError, match="D8~D1"):
        parse_frame(value_frame(field))


@pytest.mark.parametrize(
    "field, value, text",
    [(b"     152", 152, "152"), (b"00000152", 152, "152"), (b"00000000", 0, "0"), (b"       0", 0, "0")],
)
def test_leading_blanks_and_zero_are_valid(field, value, text):
    r = parse_frame(value_frame(field))
    assert (r.value, r.text) == (value, text)


# ------------------------------------------------------------------ 보조 함수


def test_build_frame_roundtrip():
    raw = build_frame("1", "16", 1050, decimals=2, negative=True)
    assert len(raw) == 16
    r = parse_frame(raw)
    assert (r.unit, r.text) == ("Ft-cd", "-10.50")


def test_build_frame_rejects_out_of_range():
    with pytest.raises(ValueError):
        build_frame("1", "15", 100_000_000)
    with pytest.raises(ValueError):
        build_frame("1", "5", 1)


def test_hex_dump():
    assert hex_dump(EXAMPLE) == "02 34 31 31 35 30 31 30 30 30 30 33 34 35 36 0D"
    assert hex_dump(b"") == ""
