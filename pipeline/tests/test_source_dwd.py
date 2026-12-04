"""Archivi ICON-EU simulati e campione GRIB2 nativo con bitmap ritagliata."""

from dataclasses import replace
from datetime import datetime, timezone
import gzip
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
import struct
from urllib.error import HTTPError, URLError
from uuid import UUID

import numpy as np
import pytest

from pipeline import source_dwd
from pipeline.encode import read_png
from pipeline.grib2 import Grid, UnstructuredGrid, decode
from pipeline.source_dwd import (
    DWDError, DWDSource, RunNotAvailable, build_precip_eu, forecast_url, north_south,
)


RUN = datetime(2026, 11, 2, tzinfo=timezone.utc)
NATIVE_GRID = UnstructuredGrid(6, 6, 0x01023E, 1, UUID("3628c150-7fbc-4e3b-8413-9890094d2c60"))


def synthetic_grib(values=(2, 5, 3, 6, 4, 1), *, number=8, grid=NATIVE_GRID):
    def section(number, length):
        result = bytearray(length)
        struct.pack_into(">I", result, 0, length)
        result[4] = number
        return result

    s3 = section(3, 35)
    struct.pack_into(">I", s3, 6, grid.point_count)
    struct.pack_into(">H", s3, 12, 101)
    s3[14] = grid.earth_shape
    s3[15:18] = grid.grid_number.to_bytes(3, "big")
    s3[18] = grid.grid_in_reference
    s3[19:35] = grid.uuid.bytes
    s4 = section(4, 34)
    s4[9:11] = bytes((1, number))
    s5 = section(5, 21)
    struct.pack_into(">I", s5, 5, len(values))
    s5[19] = 8
    s7 = section(7, 5 + len(values))
    s7[5:] = bytes(values)
    sections = bytes(s3 + s4 + s5 + s7)
    return b"GRIB\x00\x00\x00\x02" + struct.pack(">Q", 20 + len(sections)) + sections + b"7777"


def response(payload=b"", status=200):
    result = BytesIO(payload)
    result.status = status
    return result


def http_error(request, code, headers=None):
    return HTTPError(request.full_url, code, "simulato", headers or {}, None)


def synthetic_source(*, missing=None, payload=None, **options):
    calls = []
    payload = payload if payload is not None else synthetic_grib()

    def opener(request, timeout):
        calls.append((request.full_url, request.method, timeout))
        step = int(request.full_url.rsplit("/", 1)[1][2:5])
        if request.method == "HEAD":
            return response()
        if step == missing:
            raise http_error(request, 404)
        return response(payload)

    source = DWDSource(opener=opener, **options)
    source.latest_run = lambda: RUN
    return source, calls


@pytest.fixture
def tiny_index(monkeypatch):
    grid = Grid(3, 2, 29.5, 336.5, 29.5625, 336.625, 0.0625, 0.0625, 64)
    indices = np.array([[5, 0, 2], [4, 1, 3]], dtype=np.int32)
    monkeypatch.setattr(source_dwd, "ICON_EU_GRID", grid)
    monkeypatch.setattr(source_dwd, "_load_nn_index", lambda: source_dwd._NearestIndex(indices, NATIVE_GRID))


@pytest.mark.parametrize("run,step,variable,suffix", [
    ("2026120400", 72, "tot_prec", "TOT_PREC/r/2026-12-04T00%3A00/s/PT072H00M.grib2"),
    ("2026120406", 12, "ww", "WW/r/2026-12-04T06%3A00/s/PT012H00M.grib2"),
    ("2026120412", 48, "ww", "WW/r/2026-12-04T12%3A00/s/PT048H00M.grib2"),
    ("2026120318", 0, "tot_prec", "TOT_PREC/r/2026-12-03T18%3A00/s/PT000H00M.grib2"),
])
def test_forecast_url(run, step, variable, suffix):
    assert forecast_url(run, step, variable) == f"https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p/{suffix}"


def test_latest_run_probes_072_newest_first_and_handles_day_boundary():
    calls = []

    def opener(request, timeout):
        calls.append(request)
        if request.full_url != forecast_url("2026110118", 72):
            raise http_error(request, 404)
        return response()

    source = DWDSource(opener=opener)
    assert source.latest_run(now=RUN.replace(hour=13)) == RUN.replace(day=1, hour=18)
    assert [r.full_url for r in calls] == [forecast_url(run, 72) for run in
        ("2026110212", "2026110206", "2026110200", "2026110118")]
    assert all(r.method == "HEAD" for r in calls)


def test_latest_run_stops_after_four_previous_cycles():
    calls = []

    def opener(request, timeout):
        calls.append(request)
        raise http_error(request, 404)

    with pytest.raises(RunNotAvailable):
        DWDSource(opener=opener).latest_run(now=RUN)
    assert len(calls) == 5
    assert calls[-1].full_url == forecast_url("2026110100", 72)


def test_latest_run_with_ww_requires_both_products_in_the_same_cycle(capsys):
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        if request.full_url in (forecast_url("2026110212", 48, "ww"), forecast_url("2026110206", 72)):
            raise http_error(request, 404)
        return response()

    source = DWDSource(opener=opener)
    assert source.latest_run(now=RUN.replace(hour=13), include_ww=True) == RUN
    assert calls == [forecast_url("2026110212", 72), forecast_url("2026110212", 48, "ww"),
                     forecast_url("2026110206", 72), forecast_url(RUN, 72), forecast_url(RUN, 48, "ww")]
    assert "corsa=2026110212 ww=+48h HTTP 404" in capsys.readouterr().err


def test_latest_run_with_ww_distinguishes_connection_failure_from_404():
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        if "/WW/" in request.full_url:
            raise URLError("DWD irraggiungibile")
        return response()

    source = DWDSource(attempts=2, opener=opener, sleeper=lambda _: None)
    with pytest.raises(DWDError) as raised:
        source.latest_run(now=RUN, include_ww=True)
    assert not isinstance(raised.value, RunNotAvailable)
    assert calls == [forecast_url(RUN, 72), forecast_url(RUN, 48, "ww"), forecast_url(RUN, 48, "ww")]


def test_head_fallback_reads_only_one_byte_even_if_range_ignored():
    calls = []

    class Probe(BytesIO):
        def read(self, size=-1):
            assert size == 1
            return super().read(size)

    def opener(request, timeout):
        calls.append(request)
        if request.method == "HEAD":
            raise http_error(request, 405)
        assert request.get_header("Range") == "bytes=0-0"
        return Probe(b"not downloaded in full")

    assert DWDSource(opener=opener).latest_run(now=RUN) == RUN
    assert len(calls) == 2


def test_decodes_unstructured_grid_in_native_order():
    field, = decode(synthetic_grib())
    assert field.grid == NATIVE_GRID
    assert field.values.shape == (6,)
    np.testing.assert_array_equal(field.values, [2, 5, 3, 6, 4, 1])


def test_download_applies_index_and_reorders_synthetic_grib(tiny_index):
    source, _ = synthetic_source()
    values, grid = north_south(source.download_total(RUN, 1))
    np.testing.assert_array_equal(values, [[4, 5, 6], [1, 2, 3]])
    assert values[0, 0] == 4  # Cella nord-ovest.
    assert grid == {"width": 3, "height": 2, "lat0": 29.5625, "lon0": -23.5,
                    "dlat": 0.0625, "dlon": 0.0625, "scanning_mode": 0}


def test_real_ww_archive_remaps_to_historical_grid():
    # WW 2026-12-04 00 UTC +12 h. La bitmap lascia sette valori originali,
    # ricodificati in CCSDS, sui rispettivi indici nativi della griglia intera.
    path = Path(__file__).with_name("fixtures") / "icon-eu-2026120400-012-ww-sparse.grib2.gz"
    payload = gzip.decompress(path.read_bytes())
    run = "2026120400"

    def opener(request, timeout):
        assert request.full_url == forecast_url(run, 12, "ww")
        assert request.method == "GET"
        return response(payload)

    field = DWDSource(opener=opener).download_weather(run, 12)
    assert (field.grid.scanning_mode, field.data_template, field.parameter) == (64, 42, "ww")
    values, grid = north_south(field, allow_missing=True)
    assert grid == {"width": 1377, "height": 657, "lat0": 70.5, "lon0": -23.5,
                    "dlat": 0.0625, "dlon": 0.0625, "scanning_mode": 0}
    assert values.shape == (657, 1377)
    # Celle confrontate con la ricerca sferica esaustiva sulle coordinate DWD.
    expected = {(0, 0): 71, (0, 1376): 3, (656, 0): 2, (656, 1376): 3,
                (458, 576): 0, (297, 280): 80, (520, 1116): 95}
    for cell, code in expected.items():
        assert values[cell] == code
    assert np.isnan(values[0, 600])


@pytest.mark.parametrize("change,values,observed", [
    ({"uuid": UUID(int=1)}, (1, 2, 3, 4, 5, 6), "00000000-0000-0000-0000-000000000001"),
    ({"grid_number": 456789}, (1, 2, 3, 4, 5, 6), "grid_number=456789"),
    ({"point_count": 5}, (1, 2, 3, 4, 5), "point_count=5"),
])
def test_download_rejects_mismatched_native_grid(tiny_index, change, values, observed):
    payload = synthetic_grib(values, grid=replace(NATIVE_GRID, **change))
    source, _ = synthetic_source(payload=payload)
    with pytest.raises(DWDError, match=rf"griglia nativa ICON-EU.*osservata.*{observed}"):
        source.download_total(RUN, 1)


def test_complete_manifest_has_exact_contract_keys_and_times(tmp_path, tiny_index):
    source, calls = synthetic_source()
    entry = build_precip_eu(tmp_path, source)
    assert set(entry) == {"model", "run", "attribution", "license", "grid", "encoding",
                          "transform", "units", "interval_hours", "steps"}
    assert entry["model"] == "icon-eu" and entry["run"] == "2026110200"
    assert entry["attribution"] == "Deutscher Wetterdienst (DWD), ICON-EU"
    assert entry["license"] == "CC-BY-4.0"
    assert (entry["encoding"], entry["transform"], entry["units"], entry["interval_hours"]) == (
        "grayscale8", "sqrt", "mm/h", 1)
    assert len(entry["steps"]) == 72
    for k, step in enumerate(entry["steps"], 1):
        assert set(step) == {"valid_time", "url", "min", "max", "quantization_step"}
        from datetime import timedelta
        assert step["valid_time"] == (RUN + timedelta(hours=k)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert step["url"] == f"precip_eu/{k:03d}.png"
        assert step["min"] == 0
        assert step["quantization_step"] == step["max"] / 255
        pixels = read_png(tmp_path / step["url"])
        assert pixels.shape == (2, 3)
        if k == 1:
            np.testing.assert_allclose((pixels * step["quantization_step"]) ** 2,
                                       [[4, 5, 6], [1, 2, 3]], atol=0.03)
        else:
            assert not pixels.any()  # Cumulata invariata = nessuna pioggia nuova.
    assert len(calls) == 72
    assert not (tmp_path / "precip_eu/000.png").exists()


def test_negative_differences_clipped_without_metre_conversion(tmp_path, tiny_index):
    payloads = {1: synthetic_grib((4, 10, 6, 12, 8, 2)),
                2: synthetic_grib((3, 9, 5, 16, 7, 1))}
    source, _ = synthetic_source()
    original = source.download_total

    def download(run, step):
        if step in payloads:
            other, _ = synthetic_source(payload=payloads[step])
            return other.download_total(run, step)
        return original(run, step)

    source.download_total = download
    entry = build_precip_eu(tmp_path, source)
    second = entry["steps"][1]
    assert second["max"] == 2  # sqrt(4 mm/h), nessun x1000.
    np.testing.assert_array_equal(read_png(tmp_path / second["url"]), [[0, 0, 255], [0, 0, 0]])


@pytest.mark.parametrize("payload", [b"corrotto", synthetic_grib(number=193),
                                     synthetic_grib() + synthetic_grib()])
def test_corrupt_or_wrong_parameter_rejected(payload, tiny_index):
    source, _ = synthetic_source(payload=payload)
    with pytest.raises((DWDError, ValueError)):
        source.download_total(RUN, 1)


def test_real_dwd_parameter_code_52_accepted(tiny_index):
    # Il file vero del DWD codifica TOT_PREC come 0.1.52 (corsa 2026110200): deve passare.
    source, _ = synthetic_source(payload=synthetic_grib(number=52))
    field = source.download_total(RUN, 1)
    assert field.number == 52


def test_download_weather_rejects_a_different_grib_parameter(tiny_index):
    source, _ = synthetic_source()
    with pytest.raises(DWDError, match="diverso da ww"):
        source.download_weather(RUN, 12)


def test_nonfinite_domain_and_unexpected_scanning_rejected(tiny_index):
    source, _ = synthetic_source()
    field = source.download_total(RUN, 1)
    field.values[0, 0] = np.nan
    with pytest.raises(DWDError, match="incompleto"):
        north_south(field)
    with pytest.raises(DWDError, match="scanning"):
        north_south(replace(field, grid=replace(field.grid, scanning_mode=0)))


@pytest.mark.parametrize("error", ["503", "url", "timeout", "incomplete"])
def test_transient_errors_retry_with_backoff_and_timeout(error):
    waits, timeouts = [], []

    def opener(request, timeout):
        timeouts.append(timeout)
        if len(timeouts) < 3:
            if error == "503":
                raise http_error(request, 503)
            if error == "url":
                raise URLError("offline")
            if error == "timeout":
                raise TimeoutError()
            raise IncompleteRead(b"half")
        return response(b"ok")

    source = DWDSource(opener=opener, sleeper=waits.append, timeout=7, backoff=0.5)
    assert source._request(forecast_url(RUN, 1)) == b"ok"
    assert waits == [0.5, 1.0]
    assert timeouts == [7, 7, 7]


def test_permanent_http_error_not_retried_or_treated_as_missing_run():
    calls = []

    def opener(request, timeout):
        calls.append(request)
        raise http_error(request, 403)

    with pytest.raises(DWDError, match="403"):
        DWDSource(opener=opener).latest_run(now=RUN)
    assert len(calls) == 1


@pytest.mark.parametrize("total,request_budget,expected", [(2, 20, 2), (20, 2, 2)])
def test_budgets_bound_requests_and_retry_after(total, request_budget, expected):
    now = [0.0]
    waits, timeouts = [], []

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    def opener(request, timeout):
        timeouts.append(timeout)
        raise http_error(request, 503, {"Retry-After": "999999"})

    source = DWDSource(opener=opener, sleeper=sleep, clock=lambda: now[0],
                       total_budget=total, max_elapsed=request_budget)
    with pytest.raises(DWDError):
        source._request(forecast_url(RUN, 1))
    assert waits == [expected]
    assert timeouts == [expected]


def test_total_budget_covers_all_downloads_and_encoding(tmp_path, tiny_index):
    now = [0.0]
    source, calls = synthetic_source(clock=lambda: now[0], total_budget=1)
    original = source.download_total

    def download(run, step):
        field = original(run, step)
        now[0] += 0.6
        return field

    source.download_total = download
    with pytest.raises(DWDError, match="budget totale"):
        build_precip_eu(tmp_path, source)
    assert len(calls) == 2
