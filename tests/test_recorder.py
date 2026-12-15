"""CSV 기록기 테스트."""

import csv
from datetime import datetime, timedelta

import pytest

from luxmon.recorder import HEADER, CsvRecorder, unique_path

T0 = datetime(2026, 12, 14, 13, 5, 0)


def read_rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def test_file_starts_with_utf8_bom(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.close()
    raw = (tmp_path / "a.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert raw.count(b"\xef\xbb\xbf") == 1


def test_header_columns(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.close()
    assert read_rows(rec.path) == [["시각", "밀리초", "조도값", "단위", "지점 메모", "원본 프레임"]]
    assert HEADER == ["시각", "밀리초", "조도값", "단위", "지점 메모", "원본 프레임"]
    assert rec.rows == 0


@pytest.mark.parametrize(
    "microsecond, expected", [(0, "0"), (999, "0"), (1000, "1"), (123456, "123"), (999999, "999")]
)
def test_millisecond_column(tmp_path, microsecond, expected):
    """"시각"은 초 단위 그대로, 초 아래는 바로 뒤 "밀리초" 열에 0~999 정수로."""
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.write_reading(T0.replace(microsecond=microsecond), "1", "LUX", "")
    rec.close()
    row = read_rows(rec.path)[1]
    assert row[0] == "2026-12-14 13:05:00"
    assert row[1] == expected
    assert 0 <= int(row[1]) <= 999


def test_memo_only_row_has_millisecond_column(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv", memo_wait=2.0)
    rec.open()
    rec.add_mark(T0.replace(microsecond=250_000), "수신 없는 지점")
    rec.add_mark(T0.replace(microsecond=7_000), "닫을 때 남은 지점")
    assert rec.flush_stale_marks(T0 + timedelta(seconds=5)) == 2
    rec.add_mark(T0.replace(microsecond=42_000), "마지막")
    rec.close()
    rows = read_rows(rec.path)
    assert rows[1] == ["2026-12-14 13:05:00", "250", "", "", "수신 없는 지점", ""]
    assert rows[2] == ["2026-12-14 13:05:00", "7", "", "", "닫을 때 남은 지점", ""]
    assert rows[3] == ["2026-12-14 13:05:00", "42", "", "", "마지막", ""]
    assert all(len(r) == len(HEADER) for r in rows)


def test_rows_are_on_disk_before_close(tmp_path):
    """비정상 종료를 가정: close()를 부르지 않아도 그때까지의 행이 파일에 있어야 한다."""
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.write_reading(T0, "345.6", "LUX", "02 34 0D")
    rows = read_rows(rec.path)  # 아직 열려 있는 상태에서 다른 핸들로 읽는다
    assert rows[1] == ["2026-12-14 13:05:00", "0", "345.6", "LUX", "", "02 34 0D"]
    rec.write_reading(T0 + timedelta(seconds=1), "346.0", "LUX", "02 35 0D")
    assert len(read_rows(rec.path)) == 3
    assert rec.rows == 2
    rec.close()


def test_mark_is_attached_to_next_reading(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.write_reading(T0, "100", "LUX", "")
    rec.add_mark(T0 + timedelta(milliseconds=300), "3층 복도 입구")
    rec.write_reading(T0 + timedelta(seconds=1), "101", "LUX", "")
    rec.write_reading(T0 + timedelta(seconds=2), "102", "LUX", "")
    rec.close()
    rows = read_rows(rec.path)
    assert [r[4] for r in rows[1:]] == ["", "3층 복도 입구", ""]


def test_several_marks_before_one_reading(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.add_mark(T0, "가")
    rec.add_mark(T0, "나")
    rec.write_reading(T0 + timedelta(seconds=1), "5", "LUX", "")
    rec.close()
    assert read_rows(rec.path)[1][4] == "가 / 나"


def test_stale_mark_gets_its_own_row(tmp_path):
    """수신이 끊긴 동안 누른 지점 기록도 잃지 않는다."""
    rec = CsvRecorder(tmp_path / "a.csv", memo_wait=2.0)
    rec.open()
    rec.add_mark(T0, "수신 없는 지점")
    assert rec.flush_stale_marks(T0 + timedelta(seconds=1)) == 0
    assert rec.flush_stale_marks(T0 + timedelta(seconds=2)) == 1
    assert read_rows(rec.path)[1] == ["2026-12-14 13:05:00", "0", "", "", "수신 없는 지점", ""]
    rec.write_reading(T0 + timedelta(seconds=3), "7", "LUX", "")
    rec.close()
    rows = read_rows(rec.path)
    assert len(rows) == 3
    assert rows[2][4] == ""


def test_pending_mark_is_written_on_close(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.add_mark(T0, "마지막 지점")
    rec.close()
    assert read_rows(rec.path)[1][4] == "마지막 지점"


def test_memo_with_comma_quote_and_newline_roundtrips(tmp_path):
    memo = '창가, "A"구역\n둘째 줄'
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.add_mark(T0, memo)
    rec.write_reading(T0, "1", "code 99", "")
    rec.close()
    row = read_rows(rec.path)[1]
    assert row[4] == memo
    assert row[3] == "code 99"


def test_creates_missing_folder(tmp_path):
    rec = CsvRecorder(tmp_path / "새 폴더" / "하위" / "a.csv")
    rec.open()
    rec.close()
    assert rec.path.exists()


def test_does_not_overwrite_existing_file(tmp_path):
    (tmp_path / "a.csv").write_text("keep")
    rec = CsvRecorder(tmp_path / "a.csv")
    with pytest.raises(FileExistsError):
        rec.open()
    assert (tmp_path / "a.csv").read_text() == "keep"


def test_unique_path(tmp_path):
    first = unique_path(tmp_path, T0)
    assert first.name == "lux_20261214_130500.csv"
    first.write_text("x")
    second = unique_path(tmp_path, T0)
    assert second.name == "lux_20261214_130500_2.csv"


def test_write_after_close_raises_oserror(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.close()
    rec.close()  # 두 번 닫아도 안전
    with pytest.raises(OSError):
        rec.write_reading(T0, "1", "LUX", "")


def test_unique_path_for_other_file_kinds(tmp_path):
    """원본 바이트 로그(raw_*.log)와 시뮬레이터 파일(sim_*)도 같은 규칙으로 이름을 정한다."""
    raw = unique_path(tmp_path, T0, stem="raw", suffix=".log")
    assert raw.name == "raw_20261214_130500.log"
    raw.write_text("x")
    assert unique_path(tmp_path, T0, stem="raw", suffix=".log").name == "raw_20261214_130500_2.log"
    assert unique_path(tmp_path, T0, prefix="sim_").name == "sim_lux_20261214_130500.csv"
