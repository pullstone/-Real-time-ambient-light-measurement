"""GPS 해석, 유효성 판정, 조도값과의 결합 테스트 (화면 없이)."""

import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from pyubx2 import UBXMessage

from luxmon.gps import (
    GPS_HEADER,
    KST,
    UTC,
    GpsBad,
    GpsDecoder,
    GpsFix,
    GpsJunk,
    GpsMessage,
    GpsState,
    GpsTracker,
    build_nmea,
    gps_columns,
    quality_name,
)

PC_NOW = datetime(2026, 12, 16, 5, 20, 32, tzinfo=UTC)

# 37°30.1234567' = 37 + 30.1234567/60 = 37.50205761…
GGA = build_nmea("GNGGA,052031.00,3730.1234567,N,12702.7654321,E,4,18,0.62,45.3,M,18.5,M,1.0,0000")
RMC = build_nmea("GNRMC,052031.00,A,3730.1234567,N,12702.7654321,E,0.5,,161226,,,R,V")
GGA_NOFIX = build_nmea("GNGGA,052031.00,,,,,0,03,99.99,,,,,,")


def decoder():
    return GpsDecoder(now_utc=lambda: PC_NOW)


def fixes(events):
    return [e for e in events if isinstance(e, GpsFix)]


def one_fix(*sentences):
    return fixes(decoder().feed(b"".join(sentences)))[-1]


def gga(lat="3730.1234567,N", lon="12702.7654321,E", quality=1, t="052031.00", talker="GN"):
    return build_nmea(f"{talker}GGA,{t},{lat},{lon},{quality},09,1.10,45.3,M,18.5,M,,")


def rmc(status="A", t="052031.00", day="161226"):
    return build_nmea(f"GNRMC,{t},{status},3730.1234567,N,12702.7654321,E,0.5,,{day},,,A,V")


def pvt(**kw):
    values = dict(year=2026, month=12, day=16, hour=5, min=20, second=31, validDate=1, validTime=1,
                  fixType=3, gnssFixOk=1, numSV=18, lon=127.0460905, lat=37.5020576,
                  height=63800, hMSL=45300, pDOP=1.2)
    values.update(kw)
    return UBXMessage("NAV", "NAV-PVT", 0, **values).serialize()


# ------------------------------------------------------------------- NMEA 해석


def test_gga_fields():
    f = one_fix(RMC, GGA)
    assert f.source == "NMEA" and f.quality == 4 and f.has_position
    assert f.lat == pytest.approx(37 + 30.1234567 / 60, abs=1e-9)
    assert f.lon == pytest.approx(127 + 2.7654321 / 60, abs=1e-9)
    assert (f.alt, f.sats, f.hdop) == (45.3, 18, 0.62)
    assert f.utc == datetime(2026, 12, 16, 5, 20, 31, tzinfo=UTC) and not f.date_from_pc


def test_kst_is_nine_hours_ahead_and_rolls_the_date():
    f = one_fix(rmc(t="180000.00"), gga(t="180000.00"))
    assert f.utc == datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
    assert (f.kst.day, f.kst.hour, f.kst.tzinfo) == (17, 3, KST)


@pytest.mark.parametrize(
    "lat, lon, expected",
    [
        ("3730.0000,N", "12700.0000,E", (37.5, 127.0)),
        ("0000.6000,N", "00000.6000,E", (0.01, 0.01)),
        ("3330.5000,S", "07030.2500,W", (-(33 + 30.5 / 60), -(70 + 30.25 / 60))),
        ("3730.0000,S", "12700.0000,E", (-37.5, 127.0)),
        ("8959.9999,N", "17959.9999,W", (89 + 59.9999 / 60, -(179 + 59.9999 / 60))),
    ],
)
def test_degrees_minutes_to_degrees_and_sign(lat, lon, expected):
    f = one_fix(gga(lat, lon))
    assert (f.lat, f.lon) == (pytest.approx(expected[0], abs=1e-9), pytest.approx(expected[1], abs=1e-9))


def test_columns_keep_at_least_seven_decimals():
    row = gps_columns(one_fix(RMC, GGA))
    assert row == ["37.50205761", "127.04609054", "45.300", "4", "18", "0.62", "2026-12-16 05:20:31.000"]
    assert len(row) == len(GPS_HEADER)


@pytest.mark.parametrize("talker", ["GN", "GP", "GL", "GA", "GB", "GQ", "BD", "ZZ"])
def test_any_talker_is_accepted(talker):
    assert one_fix(gga(talker=talker)).has_position


@pytest.mark.parametrize(
    "quality, usable, name",
    [(0, False, "위치 없음"), (1, True, "일반"), (2, True, "DGPS"), (4, True, "RTK 고정"),
     (5, True, "RTK 부동"), (6, False, None), (8, False, None)],
)
def test_quality_values(quality, usable, name):
    f = one_fix(gga(quality=quality))
    assert f.quality == quality and f.has_position is usable
    assert (f.lat is not None) is usable
    if name:
        assert quality_name(quality) == name


def test_no_fix_sentence():
    f = one_fix(GGA_NOFIX)
    assert f.quality == 0 and not f.has_position and f.lat is None and f.sats == 3
    assert gps_columns(f) == ["", "", "", "0", "3", "99.99", "2026-12-16 05:20:31.000"]


@pytest.mark.parametrize("lat, lon", [("0000.0000,N", "00000.0000,E"), (",", ",")])
def test_zero_or_empty_coordinates_are_not_a_position(lat, lon):
    f = one_fix(gga(lat, lon, quality=1))
    assert not f.has_position and gps_columns(f)[:3] == ["", "", ""]


def test_bad_checksum_is_dropped_and_counted_only():
    broken = GGA.replace(b",18,", b",19,")
    events = decoder().feed(broken + GGA[:-5] + b"\r\n" + GGA)  # 틀린 것, 체크섬이 없는 것, 정상
    assert [type(e) for e in events] == [GpsBad, GpsBad, GpsMessage, GpsFix]
    assert events[-1].sats == 18


def test_unparsable_fields_are_a_failure_not_a_crash():
    wrong = ["9930.0000,N", "abc,N", "3760.0000,N", "-730.0000,N", "3730.0000,X", ",N"]
    events = decoder().feed(b"".join(gga(lat=w) for w in wrong) + GGA)
    assert [type(e) for e in events] == [GpsBad] * len(wrong) + [GpsMessage, GpsFix]


def test_lowercase_checksum_and_other_sentences():
    text = build_nmea("GNVTG,,T,,M,0.004,N,0.007,K,D")
    events = decoder().feed(text[:-4] + text[-4:].lower() + build_nmea("PUBX,00,1"))
    assert [(type(e), e.kind) for e in events] == [(GpsMessage, "VTG"), (GpsMessage, "PUBX")]


# ------------------------------------------------------------- RMC: 날짜와 유효 여부


def test_date_comes_from_rmc_before_or_after_gga():
    after = fixes(decoder().feed(GGA + RMC))
    assert [f.date_from_pc for f in after] == [True, False]  # RMC가 오면 다시 내보낸다
    assert after[-1].utc.date() == PC_NOW.date() and after[-1].lat == after[0].lat
    old = one_fix(rmc(day="010226"), GGA)
    assert old.utc == datetime(2026, 2, 1, 5, 20, 31, tzinfo=UTC)  # PC 날짜가 아니라 RMC 날짜


def test_midnight_between_rmc_and_gga():
    """23:59:59의 RMC 다음에 00:00:00의 GGA가 먼저 오면 다음 날이다."""
    f = one_fix(rmc(t="235959.00"), gga(t="000000.00"))
    assert f.utc == datetime(2026, 12, 17, 0, 0, tzinfo=UTC)


def test_rmc_void_invalidates_the_position_of_the_same_time():
    assert not one_fix(rmc("V"), GGA).has_position
    assert not one_fix(GGA, rmc("V")).has_position
    assert one_fix(rmc("V", t="052030.00"), GGA).has_position  # 다른 시각의 RMC는 관계없다


# -------------------------------------------------------------------- UBX NAV-PVT


def test_nav_pvt_fields():
    f = one_fix(pvt(carrSoln=2, diffSoln=1))
    assert (f.source, f.quality, f.sats, f.hdop) == ("UBX", 4, 18, None)
    assert f.lat == pytest.approx(37.5020576) and f.lon == pytest.approx(127.0460905)
    assert f.alt == pytest.approx(45.3)  # 타원체고(63.8)가 아니라 해수면 기준
    assert f.utc == datetime(2026, 12, 16, 5, 20, 31, tzinfo=UTC)
    assert gps_columns(f)[5] == ""  # HDOP가 없다. pDOP를 대신 쓰지 않는다


@pytest.mark.parametrize(
    "values, quality",
    [(dict(), 1), (dict(diffSoln=1), 2), (dict(diffSoln=1, carrSoln=1), 5), (dict(carrSoln=2), 4),
     (dict(gnssFixOk=0), 0), (dict(fixType=0), 0), (dict(fixType=5), 0), (dict(fixType=1), 0),
     (dict(invalidLlh=1), 0), (dict(lat=0, lon=0), 0)],
)
def test_nav_pvt_quality(values, quality):
    f = one_fix(pvt(**values))
    assert f.quality == quality and f.has_position is (quality > 0)


def dop(itow, hdop=0.71):
    return UBXMessage("NAV", "NAV-DOP", 0, iTOW=itow, pDOP=1.3, hDOP=hdop).serialize()


def test_hdop_comes_from_nav_dop_of_the_same_epoch():
    """실물 ZED-F9P의 USB 출력에는 NAV-PVT와 NAV-DOP이 함께 온다 (2026-12-16 확인)."""
    d = decoder()
    assert [f.hdop for f in fixes(d.feed(dop(1000) + pvt(iTOW=1000)))] == [pytest.approx(0.71)]
    got = fixes(d.feed(pvt(iTOW=2000, second=32) + dop(2000, 0.8)))  # NAV-DOP이 나중에 오는 경우
    assert [f.hdop for f in got] == [None, pytest.approx(0.8)] and got[0].utc == got[1].utc
    assert [f.hdop for f in fixes(d.feed(dop(2000, 0.9) + pvt(iTOW=3000, second=33)))] == [None]  # 다른 시각
    d.reset()
    assert fixes(d.feed(dop(3000))) == []  # 끊기기 전의 NAV-PVT와 짝짓지 않는다


def test_late_nav_dop_does_not_override_nmea():
    assert [f.source for f in fixes(decoder().feed(GGA + pvt(iTOW=1000) + dop(1000)))] == ["NMEA"]


def test_ubx_messages_are_named():
    d = decoder()
    names = [e.text.split()[1] for e in d.feed(dop(1) + UBXMessage("NAV", "NAV-EOE", 0, iTOW=1).serialize())]
    assert names == ["NAV-DOP", "NAV-EOE"]


def test_nav_pvt_time_with_negative_nano_and_invalid_time():
    f = one_fix(pvt(nano=-250_000_000))
    assert f.utc == datetime(2026, 12, 16, 5, 20, 30, 750_000, tzinfo=UTC)
    assert one_fix(pvt(validTime=0)).utc is None


def test_nmea_wins_when_both_formats_arrive_and_ubx_takes_over_when_it_stops():
    d = decoder()
    assert [f.source for f in fixes(d.feed(GGA + pvt()))] == ["NMEA"]
    assert fixes(d.feed(pvt(second=33))) == []
    assert [f.source for f in fixes(d.feed(pvt(second=40)))] == ["UBX"]


def test_broken_ubx_is_counted_and_following_data_survives():
    raw = bytearray(pvt())
    raw[30] ^= 0xFF
    events = decoder().feed(bytes(raw) + GGA)
    assert isinstance(events[0], GpsBad)
    assert len(fixes(events)) == 1
    # 길이 값이 깨져 뒤쪽 문장까지 삼킨 것처럼 보여도 뒤쪽 문장은 잃지 않는다
    events = decoder().feed(b"\xb5\x62\x01\x07\x10\x00" + GGA + GGA)
    assert len(fixes(events)) == 2


# ---------------------------------------------------------------- 조각난 수신


def test_any_split_gives_the_same_result():
    stream = b"\x00\xff" + RMC + GGA + pvt(second=50) + b"\xb5" + GGA_NOFIX + pvt(second=59)
    expected = fixes(decoder().feed(stream))
    assert len(expected) >= 3
    rng = random.Random(1)
    for _ in range(50):
        d, got, i = decoder(), [], 0
        while i < len(stream):
            n = rng.randint(1, 60)
            got += fixes(d.feed(stream[i:i + n]))
            i += n
        assert got == expected


def test_joining_in_the_middle_is_junk_not_failure():
    events = decoder().feed(GGA[10:] + RMC + GGA)
    assert isinstance(events[0], GpsJunk) and not any(isinstance(e, GpsBad) for e in events)
    assert len(fixes(events)) == 1


def test_wrong_baud_rate_gives_only_junk_and_never_stalls():
    d, rng = decoder(), random.Random(2)
    for _ in range(300):
        events = d.feed(bytes(rng.randrange(128, 256) for _ in range(40)))
        assert not any(isinstance(e, (GpsFix, GpsMessage)) for e in events)
    # 길이 값이 우연히 큰 가짜 시작 표시가 남아 있어도 결국 정상으로 돌아온다
    assert any(fixes(d.feed(GGA)) for _ in range(80))


def test_reset_forgets_everything():
    d = decoder()
    d.feed(rmc(day="010226") + GGA[:20])
    d.reset()
    f = fixes(d.feed(GGA))
    assert len(f) == 1 and f[0].date_from_pc


# ------------------------------------------------------------ 나이 판정과 결합


def make_fix(**kw):
    values = dict(source="NMEA", quality=1, lat=37.5, lon=127.0, alt=10.0, sats=9, hdop=1.1,
                  utc=PC_NOW)
    values.update(kw)
    return GpsFix(**values)


NOFIX = make_fix(quality=0, lat=None, lon=None, alt=None)
WHEN = PC_NOW.astimezone()


def tracker(*items):
    t = GpsTracker()
    t.start(0.0)
    for mono, fix in items:
        t.on_message(mono)
        t.on_fix(fix, mono, WHEN)
    return t


def test_latest_value_is_attached():
    a, b, c = (make_fix(lat=v) for v in (1.0, 2.0, 3.0))
    t = tracker((10.0, a), (11.0, b), (12.0, c))
    assert t.latest_at(12.5) is c
    assert t.latest_at(11.9) is b  # 조도 프레임보다 나중에 온 위치는 붙이지 않는다
    assert t.latest_at(9.9) is None


def test_two_seconds_old_is_too_old():
    t = tracker((10.0, make_fix()))
    assert t.latest_at(11.999) is not None
    assert t.latest_at(12.0) is None
    assert gps_columns(t.latest_at(12.0)) == [""] * 7


def test_no_fix_after_a_good_fix_leaves_the_position_blank():
    t = tracker((10.0, make_fix()), (11.0, NOFIX))
    row = gps_columns(t.latest_at(11.2))
    assert row[:3] == ["", "", ""] and row[3] == "0"


def test_no_gps_at_all():
    assert GpsTracker().latest_at(5.0) is None
    assert gps_columns(None) == [""] * 7


def test_link_loss_forgets_the_position():
    t = tracker((10.0, make_fix()))
    t.on_link_lost()
    assert t.latest_at(10.1) is None


def test_states():
    t = GpsTracker()
    assert t.state(0.0) is GpsState.OFF
    t.start(0.0)
    assert t.state(4.9) is GpsState.WAITING
    assert t.state(5.0) is GpsState.NO_DATA
    t.on_message(6.0)
    assert t.state(6.1) is GpsState.NO_POSITION_MESSAGE
    t.on_fix(NOFIX, 6.0, WHEN)
    assert t.state(6.1) is GpsState.NO_FIX
    t.on_fix(make_fix(), 7.0, WHEN)
    t.on_message(7.0)
    assert t.state(7.1) is GpsState.FIX
    assert t.state(11.99) is GpsState.FIX and t.state(12.0) is GpsState.NO_DATA
    t.on_link_lost()  # 끊겨도 마지막 수신부터 센다
    assert t.state(12.5) is GpsState.NO_DATA and t.idle_seconds(12.5) == 5.5
    t.stop()
    assert t.state(13.0) is GpsState.OFF


def test_clock_difference():
    t = GpsTracker()
    t.start(0.0)
    assert t.pc_minus_gps is None
    for i, delay in enumerate((0.30, 0.31, 3.0)):  # 하나가 튀어도 중앙값은 흔들리지 않는다
        utc = PC_NOW + timedelta(seconds=i)
        t.on_fix(make_fix(utc=utc), float(i), (utc + timedelta(seconds=delay)).astimezone())
        # 같은 시각의 둘째 문장은 무시한다
        t.on_fix(make_fix(utc=utc), i + 0.5, (utc + timedelta(seconds=9)).astimezone())
    assert t.pc_minus_gps == pytest.approx(0.31)
    # 시간대가 없는 PC 시각(datetime.now())도 이 PC의 시간대로 본다
    t.start(0.0)
    t.on_fix(make_fix(utc=datetime.now(timezone.utc)), 0.0, datetime.now())
    assert abs(t.pc_minus_gps) < 1


def test_module_does_not_need_qt():
    code = "import sys, luxmon.gps; print(any(m.startswith('PySide6') for m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


# -------------------------------------------------- 가상 GPS, 포트 표시, 수신 루프, CSV


def test_simulated_route_walks_and_parses_cleanly():
    from luxmon.sources import SimGpsSource

    src, d = SimGpsSource(seed=1), decoder()
    start, got = datetime(2026, 12, 16, 23, 59, 30, 120_000, tzinfo=UTC), []
    for i in range(120):
        events = d.feed(src.sentences(float(i), start + timedelta(seconds=i)))
        assert not any(isinstance(e, (GpsBad, GpsJunk)) for e in events)
        f = fixes(events)[-1]
        assert f.utc == start + timedelta(seconds=i) and not f.date_from_pc  # 자정을 넘어도 맞다
        got.append(f)
    assert [got[i].quality for i in (0, 3, 6, 9, 14)] == [0, 1, 2, 5, 4]
    assert got[0].lat is None
    for a, b in zip(got[20:], got[21:]):
        east = (b.lon - a.lon) * 88_000
        north = (b.lat - a.lat) * 111_000
        # 모서리에서는 대각선으로 질러 가므로 조금 짧을 수 있다
        assert 0.7 < (east**2 + north**2) ** 0.5 < 1.35


def test_simulated_noise_has_failures_and_lost_fixes():
    from luxmon.sources import SimGpsSource

    src, d, bad, lost = SimGpsSource(noise=True, seed=3), decoder(), 0, 0
    for i in range(120):
        events = d.feed(src.sentences(float(i), PC_NOW + timedelta(seconds=i)))
        bad += sum(isinstance(e, GpsBad) for e in events)
        lost += i > 10 and any(not f.has_position for f in fixes(events))
    assert bad > 3 and lost > 5


def test_dm_rounding_never_gives_sixty_minutes():
    from luxmon.sources import _to_dm

    assert _to_dm(37.99999999999, 2, "NS") == "3800.0000000,N"
    assert _to_dm(-0.5, 3, "EW") == "00030.0000000,W"


def test_ublox_port_label_and_order():
    from luxmon.sources import PortInfo, sort_ports

    gps = PortInfo("COM4", "u-blox GNSS receiver", 0x1546, 0x01A9)
    ftdi = PortInfo("COM9", "USB Serial Port", 0x0403, 0x6001)
    assert gps.is_ublox and not gps.is_ftdi and gps.label.startswith("◆ u-blox GPS  COM4")
    assert not ftdi.is_ublox and sort_ports([gps, ftdi])[0] is ftdi  # 조도계 쪽 순서는 그대로


def test_busy_port_message(monkeypatch):
    import serial

    from luxmon.sources import SerialSource

    seen = {}

    class Fake:
        def __init__(self):
            self.error = None

        def open(self):
            seen["baud"] = self.baudrate
            raise serial.SerialException(seen["text"])

    monkeypatch.setattr(serial, "Serial", Fake)
    seen["text"] = "could not open port 'COM8': PermissionError(13, '액세스가 거부되었습니다.', None, 5)"
    with pytest.raises(OSError, match="다른 프로그램이 포트를 사용 중"):
        SerialSource("COM8", baudrate=38400).open()
    assert seen["baud"] == 38400
    seen["text"] = "could not open port 'COM8': FileNotFoundError(2, '지정된 파일을 찾을 수 없습니다.', None, 2)"
    with pytest.raises(serial.SerialException, match="FileNotFoundError"):
        SerialSource("COM8").open()
    assert seen["baud"] == 9600  # 조도계 쪽 기본 속도는 그대로


def test_reader_loop_reconnects_and_drops_the_torn_sentence():
    import threading

    from luxmon.reader import LinkState, run_reader

    stop = threading.Event()

    class Source:
        name = "GPS"
        opens = 0

        def open(self):
            self.opens += 1
            self.script = [GGA[:30], OSError("빠짐")] if self.opens == 1 else [GGA[30:] + RMC + GGA, None]

        def read(self):
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            if item is None:
                stop.set()
                return b""
            return item

        def close(self):
            pass

    got, states = [], []
    run_reader(Source(), got.extend, lambda s, _m: states.append(s), stop, retry_delay=0,
               mono=lambda: 7.0, assembler=decoder())
    assert states.count(LinkState.CONNECTED) == 2
    assert [type(s.event) for s in got] == [GpsJunk, GpsMessage, GpsMessage, GpsFix]
    assert {s.mono for s in got} == {7.0}


def read_csv(path):
    import csv

    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def test_csv_with_gps_columns(tmp_path):
    from luxmon.recorder import HEADER, CsvRecorder

    when = datetime(2026, 12, 16, 14, 20, 31, 102_000)
    t = tracker((10.0, make_fix(lat=-33.5, lon=-70.25)), (12.0, NOFIX))
    rec = CsvRecorder(tmp_path / "a.csv", gps=True)
    rec.open()
    for mono in (10.5, 12.5, 14.0):  # 최신값, 위치 없음, 2초 지난 값
        rec.write_reading(when, "500", "LUX", "02", t.latest_at(mono))
    rec.write_mark(when, "A")
    rec.close()
    rows = read_csv(rec.path)
    assert rows[0] == HEADER + ["위도", "경도", "고도", "GPS 품질", "위성 수", "HDOP", "GPS 시각(UTC)"]
    assert rows[1] == ["2026-12-16 14:20:31", "102", "500", "LUX", "", "02",
                       "-33.50000000", "-70.25000000", "10.000", "1", "9", "1.10", "2026-12-16 05:20:32.000"]
    assert rows[2][6:9] == ["", "", ""] and rows[2][9] == "0"
    assert rows[3][6:] == [""] * 7 and rows[3][2] == "500"
    assert rows[4][4] == "A" and rows[4][6:] == [""] * 7
    assert {len(r) for r in rows} == {13}


def test_csv_without_gps_is_unchanged(tmp_path):
    from luxmon.recorder import HEADER, CsvRecorder

    rec = CsvRecorder(tmp_path / "a.csv")
    rec.open()
    rec.write_reading(datetime(2026, 12, 16), "5", "LUX", "02", make_fix())
    rec.close()
    assert [len(r) for r in read_csv(rec.path)] == [6, 6] and len(HEADER) == 6


def test_point_csv_with_gps_columns(tmp_path):
    from luxmon.recorder import POINT_HEADER, PointRecorder
    from luxmon.validity import PointResult

    rec = PointRecorder(tmp_path / "p.csv", gps=True)
    rec.open()
    rec.write_point("A", datetime(2026, 12, 16), PointResult(None, "값 없음: 연결 안 됨", None), None)
    rec.write_point("B", datetime(2026, 12, 16), PointResult(None, "정상", 0.1), make_fix())
    rec.close()
    rows = read_csv(rec.path)
    assert rows[0] == POINT_HEADER + GPS_HEADER
    assert rows[1][6:] == [""] * 7 and rows[2][6] == "37.50000000"
