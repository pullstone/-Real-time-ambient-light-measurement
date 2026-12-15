"""SD 카드 기록 파일 파서 테스트."""

from datetime import datetime

import pytest

import numpy as np

from luxmon.sdcard import (
    decimals_needed,
    interpret_value,
    load_sd_file,
    parse_sd_bytes,
    parse_value,
)


def make_file(rows, header=True, eol=b"\r"):
    lines = []
    if header:
        lines.append(b"Place\tDate\tTime\tValue\tUnit")
    lines += rows
    return eol.join(lines) + eol


def test_value_with_embedded_nul():
    # 작업 지시서의 예: "00007" + 0x00 + "1" → 71
    assert parse_value("00007\x001") == 71


@pytest.mark.parametrize(
    "text, expected",
    [("000071", 71), ("0", 0), ("  00123 ", 123), ("\x0000045", 45), ("12.5", 12.5)],
)
def test_parse_value(text, expected):
    assert parse_value(text) == expected


@pytest.mark.parametrize("text", ["", "\x00", "abc", "--"])
def test_parse_value_rejects_garbage(text):
    with pytest.raises(ValueError):
        parse_value(text)


def test_cr_separated_file_with_nul_in_value():
    data = make_file(
        [
            b"1\t2026/12/14\t13:05:01\t00007\x001\tLUX",
            b"2\t2026/12/14\t13:05:02\t00012\x003\tLUX",
            b"3\t2026/12/14\t13:05:03\t00000\x000\tLUX",
        ]
    )
    assert b"\n" not in data  # 줄 구분은 CR만
    log = parse_sd_bytes(data)
    assert log.skipped == []
    assert [r.value for r in log.records] == [71, 123, 0]
    assert [r.place for r in log.records] == ["1", "2", "3"]
    assert log.records[0].time == datetime(2026, 12, 14, 13, 5, 1)
    assert len(log.lux_records) == 3 and log.excluded_rows == 0
    assert log.start == datetime(2026, 12, 14, 13, 5, 1)
    assert log.end == datetime(2026, 12, 14, 13, 5, 3)


@pytest.mark.parametrize("eol", [b"\r", b"\r\n", b"\n"])
def test_any_line_ending(eol):
    data = make_file([b"1\t2026/01/02\t03:04:05\t00010\x000\tLUX"], eol=eol)
    log = parse_sd_bytes(data)
    assert len(log.records) == 1
    assert log.records[0].value == 100


def test_file_without_header():
    data = make_file([b"1\t2026/01/02\t03:04:05\t000500\tFt-cd"], header=False)
    log = parse_sd_bytes(data)
    assert len(log.records) == 1
    assert log.records[0].unit == "Ft-cd"
    assert log.skipped == []
    assert log.lux_records == [] and log.excluded_units == {"Ft-cd": 1}


def test_bad_rows_are_skipped_and_reported():
    data = make_file(
        [
            b"1\t2026/12/14\t13:05:01\t000071\tLUX",
            b"broken line",
            b"2\t2026/13/40\t13:05:02\t000071\tLUX",  # 없는 날짜
            b"3\t2026/12/14\t13:05:03\tabc\tLUX",  # 숫자가 아닌 값
            b"4\t2026/12/14\t13:05:04\t000080\tLUX",
        ]
    )
    log = parse_sd_bytes(data)
    assert [r.value for r in log.records] == [71, 80]
    assert len(log.skipped) == 3
    assert log.skipped[0].startswith("3행")


def test_empty_file():
    log = parse_sd_bytes(b"")
    assert log.records == []
    assert log.start is None and log.end is None and log.lux_records == []


def test_blank_lines_and_spaces_are_tolerated():
    data = b"\r\rPlace\tDate\tTime\tValue\tUnit\r\r 7 \t 2026/12/14 \t 09:00:00 \t 00033\x003 \t LUX \r\r"
    log = parse_sd_bytes(data)
    assert len(log.records) == 1
    r = log.records[0]
    assert (r.place, r.value, r.unit) == ("7", 333, "LUX")


def test_load_sd_file(tmp_path):
    path = tmp_path / "LXC01001.XLS"
    path.write_bytes(make_file([b"1\t2026/12/14\t13:05:01\t00007\x001\tLUX"]))
    log = load_sd_file(path)
    assert log.records[0].value == 71


# ------------------------------------------------ v1.1: SD 값 해석 확인 (항목 7)


def test_nul_as_decimal_point():
    # 같은 원본을 두 가지로 읽는다: 기본 71, NUL을 소수점으로 보면 7.1
    assert interpret_value(b"00007\x001") == 71
    assert interpret_value(b"00007\x001", nul_as_decimal=True) == pytest.approx(7.1)
    assert interpret_value("00012\x0034", nul_as_decimal=True) == pytest.approx(12.34)
    # NUL이 없으면 두 해석이 같다
    assert interpret_value(b"000071", nul_as_decimal=True) == 71
    # 이미 소수점이 있으면 NUL은 그냥 지운다
    assert interpret_value(b"0007.\x001", nul_as_decimal=True) == pytest.approx(7.1)


@pytest.mark.parametrize(
    "text, expected", [("00007,1", 7.1), ("12,5", 12.5), ("0,05", 0.05), (b"00007,1", 7.1)]
)
def test_comma_decimal_values(text, expected):
    assert interpret_value(text) == pytest.approx(expected)
    assert interpret_value(text, nul_as_decimal=True) == pytest.approx(expected)


@pytest.mark.parametrize("text", ["1,2,3", "1.2.3", "1e5", "nan", "inf", ","])
def test_interpret_value_rejects_non_numbers(text):
    with pytest.raises(ValueError):
        interpret_value(text)


def test_raw_value_and_nul_position_are_kept():
    data = make_file(
        [
            b"1\t2026/12/14\t13:05:01\t00007\x001\tLUX",
            b"2\t2026/12/14\t13:05:02\t0001\x0023\tLUX",
            b"3\t2026/12/14\t13:05:03\t000080\tLUX",
            b"4\t2026/12/14\t13:05:04\t00009\x005\tLUX",
        ]
    )
    log = parse_sd_bytes(data)
    assert [r.raw_value for r in log.records] == [
        b"00007\x001", b"0001\x0023", b"000080", b"00009\x005",
    ]
    assert [r.nul_position for r in log.records] == [6, 5, None, 6]
    assert log.nul_rows == 3
    assert log.nul_positions == {5: 1, 6: 2}
    assert [r.value for r in log.records] == [71, 123, 80, 95]  # 기본 해석은 그대로
    assert [r.value_as(True) for r in log.records] == pytest.approx([7.1, 1.23, 80, 9.5])


def test_file_with_comma_decimal_values():
    log = parse_sd_bytes(make_file([b"1\t2026/12/14\t13:05:01\t00007,1\tLUX"]))
    assert log.skipped == []
    assert log.records[0].value == pytest.approx(7.1)
    assert log.nul_rows == 0


def test_arrays_are_sorted_by_time_and_follow_the_interpretation():
    data = make_file(
        [
            b"1\t2026/12/14\t13:05:03\t00009\x005\tLUX",
            b"2\t2026/12/14\t13:05:01\t00007\x001\tLUX",
            b"3\t2026/12/14\t13:05:02\t00008\x000\tLUX",
        ]
    )
    log = parse_sd_bytes(data)
    t, v = log.arrays()
    assert list(np.diff(t)) == [1.0, 1.0]
    assert list(v) == [71, 80, 95]
    t2, v2 = log.arrays(nul_as_decimal=True)
    assert list(t2) == list(t)
    assert list(v2) == pytest.approx([7.1, 8.0, 9.5])
    assert parse_sd_bytes(b"").arrays()[0].size == 0


def test_decimals_needed():
    assert decimals_needed(np.array([71.0, 80.0])) == 0
    assert decimals_needed(np.array([7.1, 8.0])) == 1
    assert decimals_needed(np.array([1.23, 4.5])) == 2
    assert decimals_needed(np.array([0.12345])) == 3


# ------------------------------------------------------ v1.2: 행마다 단위 확인


def test_mixed_units_use_only_lux_rows():
    data = make_file(
        [
            b"1\t2026/12/14\t13:05:01\t000046\tFt-cd",  # 첫 행이 LUX가 아니어도 된다
            b"2\t2026/12/14\t13:05:03\t000500\tLUX",
            b"3\t2026/12/14\t13:05:02\t000120\tLux",  # 대소문자는 가리지 않는다
            b"4\t2026/12/14\t13:05:04\t000047\tFt-cd",
            b"5\t2026/12/14\t13:05:05\t000048\t",
        ]
    )
    log = parse_sd_bytes(data)
    assert len(log.records) == 5
    assert [r.value for r in log.lux_records] == [500, 120]
    assert log.excluded_rows == 3 and log.excluded_units == {"Ft-cd": 2, "": 1}
    assert list(log.arrays()[1]) == [120, 500]
    assert (log.start.second, log.end.second) == (2, 3)  # 구간도 LUX 행 기준


def test_file_without_any_lux_row():
    log = parse_sd_bytes(make_file([b"1\t2026/12/14\t13:05:01\t000046\tFt-cd"]))
    assert log.lux_records == [] and log.excluded_rows == 1
    assert log.arrays()[0].size == 0 and log.start is None
