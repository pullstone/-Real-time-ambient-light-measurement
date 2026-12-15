"""CSV 기록기 테스트."""

import csv
from datetime import datetime, timedelta

import pytest

from luxmon.recorder import (
    HEADER,
    CsvRecorder,
    PointRecorder,
    points_path,
    unique_path,
    unique_record_path,
)
from luxmon.validity import LuxSample, PointResult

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


def test_mark_row_is_written_immediately_with_its_own_time(tmp_path):
    """지점을 누른 시각에 메모만 있는 행을 바로 쓴다. 조도 행을 기다리지 않는다."""
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.write_mark(T0.replace(microsecond=250_000), "수신 없는 지점")
    assert read_rows(rec.path)[1:] == [["2026-12-14 13:05:00", "250", "", "", "수신 없는 지점", ""]]
    rec.write_mark(T0.replace(microsecond=7_000), "둘째")
    rec.close()
    rows = read_rows(rec.path)
    assert len(rows) == 3  # 닫을 때 행이 더 생기지 않는다
    assert rows[2] == ["2026-12-14 13:05:00", "7", "", "", "둘째", ""]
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


def test_mark_never_touches_the_next_reading(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.write_reading(T0, "100", "LUX", "")
    rec.write_mark(T0 + timedelta(milliseconds=300), "3층 복도 입구")
    rec.write_reading(T0 + timedelta(seconds=1), "101", "LUX", "")
    rec.write_reading(T0 + timedelta(seconds=2), "102", "LUX", "")
    rec.close()
    rows = read_rows(rec.path)[1:]
    assert [(r[2], r[4]) for r in rows] == [("100", ""), ("", "3층 복도 입구"), ("101", ""), ("102", "")]


def test_several_marks_are_separate_rows(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.write_mark(T0, "가")
    rec.write_mark(T0, "나")
    rec.write_reading(T0 + timedelta(seconds=1), "5", "LUX", "")
    rec.close()
    assert [r[4] for r in read_rows(rec.path)[1:]] == ["가", "나", ""]


def test_row_kinds_are_counted_separately(tmp_path):
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.write_reading(T0, "5", "LUX", "")
    rec.write_reading(T0, "6", "LUX", "")
    rec.write_reading(T0, "0.5", "Ft-cd", "")
    rec.write_mark(T0, "가")
    rec.close()
    assert (rec.lux_rows, rec.other_rows, rec.mark_rows, rec.rows) == (2, 1, 1, 4)


def test_memo_with_comma_quote_and_newline_roundtrips(tmp_path):
    memo = '창가, "A"구역\n둘째 줄'
    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.write_mark(T0, memo)
    rec.write_reading(T0, "1", "code 99", "")
    rec.close()
    rows = read_rows(rec.path)
    assert rows[1][4] == memo
    assert rows[2][3] == "code 99"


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


# ------------------------------------------------------------- v1.2: 지점 CSV


def ok_point(text="500"):
    sample = LuxSample(
        mono=1.0, time=datetime(2026, 12, 15, 14, 20, 31, 102_000), value=float(text),
        text=text, unit="LUX", decimals=0, raw=b"",
    )
    return PointResult(sample, "정상", 0.4)


PRESSED = datetime(2026, 12, 15, 14, 20, 31, 520_000)


def test_point_file_format(tmp_path):
    """수정 지시서의 예시와 같은 행이 나와야 한다."""
    rec = PointRecorder(tmp_path / "p.csv")
    rec.open()
    rec.write_point("A", PRESSED, ok_point())
    # 닫기 전에 이미 디스크에 있어야 한다
    assert rec.path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert read_rows(rec.path) == [
        ["지점명", "누른 시각", "표본 수신 시각", "조도값", "단위", "상태"],
        ["A", "2026-12-15 14:20:31.520", "2026-12-15 14:20:31.102", "500", "LUX", "정상"],
    ]
    rec.write_point("B", PRESSED, PointResult(None, "값 없음: 표본 경과 3.2초", 3.2))
    rec.close()
    assert read_rows(rec.path)[2] == ["B", "2026-12-15 14:20:31.520", "", "", "", "값 없음: 표본 경과 3.2초"]
    assert rec.rows == 2


def test_record_and_point_paths_are_a_pair(tmp_path):
    first = unique_record_path(tmp_path, T0)
    assert first.name == "lux_20261214_130500.csv"
    assert points_path(first).name == "lux_20261214_130500_points.csv"
    # 지점 파일만 남아 있어도 같은 이름을 다시 쓰지 않는다
    points_path(first).write_text("keep")
    second = unique_record_path(tmp_path, T0)
    assert second.name == "lux_20261214_130500_2.csv"
    assert points_path(second).name == "lux_20261214_130500_2_points.csv"
    assert unique_record_path(tmp_path, T0, prefix="sim_").name == "sim_lux_20261214_130500.csv"


def test_failed_row_leaves_nothing_behind_and_next_row_is_intact(tmp_path, monkeypatch):
    """디스크 쓰기에 실패했다고 알린 행은 파일에 남지 않고, 다음 행과 붙지도 않는다."""
    rec = PointRecorder(tmp_path / "p.csv")
    rec.open()
    rec.write_point("A", PRESSED, ok_point())
    before = rec.path.read_bytes()

    def fail(_f):
        raise OSError("디스크가 가득 참")

    with monkeypatch.context() as m:
        m.setattr(rec, "_sync", fail)
        with pytest.raises(OSError):
            rec.write_point("실패", PRESSED, ok_point("1"))
    assert rec.path.read_bytes() == before and rec.rows == 1
    rec.write_point("B", PRESSED, ok_point("120"))
    rec.close()
    assert [r[0] for r in read_rows(rec.path)[1:]] == ["A", "B"]


def test_file_is_removed_when_header_cannot_be_written(tmp_path, monkeypatch):
    rec = PointRecorder(tmp_path / "p.csv")

    def fail(_f):
        raise OSError("디스크가 가득 참")

    with monkeypatch.context() as m:
        m.setattr(rec, "_sync", fail)
        with pytest.raises(OSError):
            rec.open()
    assert not rec.is_open and not rec.path.exists()
    rec.open()  # 다시 시도할 수 있다
    rec.close()
    assert len(read_rows(rec.path)) == 1
