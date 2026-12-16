"""위치 기록 모듈 테스트: 시각으로 위치 찾기, 좌표 변환, 기록 CSV 읽기, SD 기록에 위치 붙이기."""

import csv
from datetime import datetime, timedelta

import numpy as np
import pytest

from luxmon.gps import UTC, GpsFix
from luxmon.recorder import CsvRecorder
from luxmon.track import (
    SD_GPS_HEADER,
    Positions,
    RecordFormatError,
    load_record_csv,
    match_positions,
    save_sd_with_positions,
    to_local_xy,
)

T0 = datetime(2026, 12, 16, 14, 0, 0)


def fix(lat=37.5, quality=4, utc=None, lon=127.0):
    has = quality != 0
    return GpsFix("NMEA", quality, lat if has else None, lon if has else None, 10.0 if has else None, 12, 0.8, utc)


def positions(*items):
    p = Positions()
    for t, f in items:
        p.append(t, f)
    return p


def test_nearest_position_within_two_seconds():
    p = positions((10.0, fix(1.0)), (11.0, fix(2.0)), (20.0, fix(3.0)))
    got = match_positions(np.array([9.0, 10.4, 10.6, 12.9, 13.0, 18.1, 50.0]), [p])
    assert [m and m[0].lat for m in got] == [1.0, 1.0, 2.0, 2.0, None, 3.0, None]  # 정확히 2초면 붙이지 않는다
    assert got[0][1] == pytest.approx(1.0) and got[3][1] == pytest.approx(-1.9)


def test_positions_from_several_sources_and_none():
    a, b = positions((10.0, fix(1.0))), positions((5.0, fix(2.0)))
    assert [m[0].lat for m in match_positions(np.array([5.0, 10.0]), [a, b])] == [2.0, 1.0]
    assert match_positions(np.array([1.0, 2.0]), [Positions()]) == [None, None]
    assert match_positions(np.array([]), [a]) == []


def test_positions_skip_no_fix_and_merge_the_same_epoch():
    utc = datetime(2026, 12, 16, 5, 0, tzinfo=UTC)
    p = positions((1.0, fix(quality=0)), (2.0, fix(1.0, utc=utc)), (2.1, fix(1.5, utc=utc)),
                  (3.0, fix(2.0, utc=utc + timedelta(seconds=1))))
    assert [(t, f.lat) for t, f in p.items()] == [(2.0, 1.5), (3.0, 2.0)]


def test_local_xy_matches_known_lengths():
    """위도 45도에서 1도의 길이(WGS84): 남북 111.132 km, 동서 78.847 km."""
    x, y = to_local_xy([45.0005, 45.0], [0.0, 0.001], (45.0, 0.0))
    assert y[0] == pytest.approx(111_132 * 0.0005, rel=1e-4) and x[0] == 0
    assert x[1] == pytest.approx(78_847 * 0.001, rel=1e-4) and y[1] == 0
    assert to_local_xy([44.0], [-1.0], (45.0, 0.0))[0][0] < 0  # 서쪽은 음수


def record(tmp_path, gps=True):
    rec = CsvRecorder(tmp_path / "lux.csv", gps=gps)
    rec.open()
    at = lambda s: T0 + timedelta(seconds=s, milliseconds=250)  # noqa: E731
    rec.write_reading(at(0), "500", "LUX", "", fix(-33.12345678, lon=-70.5))
    rec.write_reading(at(1), "510", "LUX", "", fix(quality=0))
    rec.write_reading(at(2), "520", "LUX", "", None)
    rec.write_reading(at(3), "9.9", "Ft-cd", "", fix())
    rec.write_mark(at(3), "A")
    rec.close()
    return rec.path


def test_record_csv_roundtrip(tmp_path):
    got = load_record_csv(record(tmp_path))
    assert (got.track.lat, got.track.lon, got.track.lux) == ([-33.12345678], [-70.5], [500.0])
    assert got.track.t[0] == T0.timestamp() + 0.25 and got.track.quality == [4]
    assert got.track.without_position == 2 and got.skipped == 0 and len(got.positions) == 1


def test_broken_rows_are_counted_and_the_rest_is_kept(tmp_path):
    path = record(tmp_path)
    text = path.read_text(encoding="utf-8-sig") + "어제,0,5,LUX,,,,,,,,,\n2026-12-16 14:00:09,0,5,LUX\n"
    path.write_bytes(text.encode("cp949"))  # Excel에서 다른 인코딩으로 다시 저장한 경우
    got = load_record_csv(path)
    assert len(got.track) == 1 and got.skipped == 2


def test_files_without_positions_are_refused(tmp_path):
    with pytest.raises(RecordFormatError, match="위치 열이 없는"):
        load_record_csv(record(tmp_path, gps=False))
    other = tmp_path / "x.csv"
    other.write_text("a,b\n1,2\n")
    with pytest.raises(RecordFormatError, match="연속 CSV가 아닙니다"):
        load_record_csv(other)
    other.write_text("")
    with pytest.raises(RecordFormatError):
        load_record_csv(other)


def test_save_sd_with_positions(tmp_path):
    t = T0.timestamp()
    path = tmp_path / "sd_gps.csv"
    utc = datetime(2026, 12, 16, 5, 0, 30, tzinfo=UTC)
    save_sd_with_positions(path, [t, t + 1], 30.0, [500.0, 7.1], 1, [(fix(utc=utc), -0.4), None])
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == SD_GPS_HEADER
    assert rows[1] == ["2026-12-16 14:00:00", "2026-12-16 14:00:30", "500.0", "LUX", "37.50000000",
                       "127.00000000", "10.000", "4", "12", "0.80", "2026-12-16 05:00:30.000", "-0.400"]
    assert rows[2] == ["2026-12-16 14:00:01", "2026-12-16 14:00:31", "7.1", "LUX"] + [""] * 8
