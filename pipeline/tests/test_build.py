from pathlib import Path
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from urllib.error import HTTPError

import pytest

import pipeline.build as build_module
from pipeline.build import build, parse_steps
from pipeline.grib2 import iter_messages
from pipeline.allerte import geometry_fingerprint
from pipeline.source_dpc import DPCError
from pipeline.source_ecmwf import BASE_URL, ECMWFSource, IndeterminateRun, RunNotAvailable
from pipeline.tests.test_source_dwd import synthetic_source, tiny_index
from pipeline.tests.test_source_ecmwf import _index_ok
from pipeline.tests.test_windy_layers import SyntheticSource


FIXTURE = Path(__file__).parent / "fixtures" / "ifs-12h-surface.grib2"


class OfflineSource:
    def __init__(self):
        messages = [bytes(message) for message in iter_messages(FIXTURE.read_bytes())]
        self.payloads = dict(zip(("tp", "10u", "10v", "2t"), messages, strict=True))

    def download_parameters(self, model, run, step, parameters, optional=()):
        return {name: self.payloads[name] for name in parameters}, []


def test_native_model_steps():
    assert parse_steps("0-12", "ifs") == [0, 3, 6, 9, 12]
    assert parse_steps("0-12", "aifs-single") == [0, 6, 12]


def test_latest_reuses_published_ecmwf_files_without_downloading(tmp_path, capsys):
    old, out = tmp_path / "published", tmp_path / "out"
    first = build("ifs", "2026111912", "12", "t2m", old, source=OfflineSource())
    out.mkdir()
    (out / "manifest.json").write_bytes((old / "manifest.json").read_bytes())

    class PublishedRun:
        def latest_run(self, model, *, step, not_before):
            assert (model, step) == ("ifs", 12)
            assert not_before == datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
            return not_before

        def download_parameters(self, *args, **kwargs):
            pytest.fail("una corsa gia' pubblicata non richiede altri GRIB ECMWF")

    second = build("ifs", "latest", "12", "t2m", out, source=PublishedRun(), previous_output=old)
    assert second == first
    assert (out / "t2m/012.png").read_bytes() == (old / "t2m/012.png").read_bytes()
    assert "nessuna novita' ECMWF" in capsys.readouterr().err


@pytest.mark.parametrize("requested", ["latest", "2026111906"])
def test_build_keeps_published_ecmwf_when_candidate_is_older(tmp_path, requested, capsys):
    old, out = tmp_path / "published", tmp_path / "out"
    first = build("ifs", "2026111912", "12", "t2m", old, source=OfflineSource())

    class OlderRun:
        def latest_run(self, model, *, step, not_before):
            return not_before - timedelta(hours=6)

        def download_parameters(self, *args, **kwargs):
            pytest.fail("la corsa precedente a quella online va scartata prima del download")

    second = build("ifs", requested, "0-12", "t2m,precip", out, source=OlderRun(), previous_output=old)
    assert second["run"] == first["run"] == "2026111912"
    assert second["steps"] == first["steps"] and second["layers"] == first["layers"]
    assert (out / "t2m/012.png").read_bytes() == (old / "t2m/012.png").read_bytes()
    assert "2026111906, precedente a quella pubblicata" in second["warnings"][0]["message"]
    assert "Conservata la corsa 2026111912" in capsys.readouterr().err

    (old / "t2m/012.png").unlink()
    with pytest.raises(RunNotAvailable, match="precedente a quella pubblicata"):
        build("ifs", requested, "12", "t2m", out, source=OlderRun(), previous_output=old)


@pytest.mark.parametrize("published_hour", [None, 6, 12, 18])
def test_build_limits_indeterminate_ecmwf_fallback_to_publication(tmp_path, published_hour, capsys):
    old, out = tmp_path / "published", tmp_path / "out"
    if published_hour is not None:
        first = build("ifs", f"20261119{published_hour:02d}", "12", "t2m", old, source=OfflineSource())
    calls, downloaded = [], []

    def opener(request, timeout):
        assert request.get_method() == "GET"
        cycle = int(request.full_url.split("/20261119/")[1][:2])
        calls.append(cycle)
        if cycle == 12:
            return _index_ok()
        assert cycle == 18
        if request.full_url.startswith(BASE_URL):
            raise HTTPError(request.full_url, 503, "Slow Down", {}, None)
        raise TimeoutError("data.ecmwf.int irraggiungibile")

    class MirrorSource(ECMWFSource):
        def latest_run(self, model, **options):
            return super().latest_run(model, now=datetime(2026, 11, 19, 22, tzinfo=timezone.utc), **options)

        def download_parameters(self, model, run, *args, **kwargs):
            downloaded.append(run.hour)
            return OfflineSource().download_parameters(model, run, *args, **kwargs)

    source = MirrorSource(opener=opener, attempts=4, sleeper=lambda _: None)
    if published_hour is None:
        with pytest.raises(IndeterminateRun):
            build("ifs", "latest", "12", "t2m", out, source=source, previous_output=old)
        assert set(calls) == {18} and downloaded == []
        assert not (out / "manifest.json").exists()
        return
    manifest = build("ifs", "latest", "12", "t2m", out, source=source, previous_output=old)
    assert manifest["run"] == f"20261119{max(12, published_hour):02d}"
    assert set(calls) == ({18} if published_hour == 18 else {18, 12})
    assert "corsa=2026111918 index=+12h disponibilita' indeterminata" in capsys.readouterr().err
    assert downloaded == ([12] if published_hour == 6 else [])
    if published_hour >= 12:
        assert manifest["steps"] == first["steps"]
        assert (out / "t2m/012.png").read_bytes() == (old / "t2m/012.png").read_bytes()


def test_latest_completes_missing_ecmwf_gust_in_published_cycle(tmp_path):
    old, out = tmp_path / "published", tmp_path / "out"
    first = build("ifs", "2026111912", "0,3", "msl,gust", old, source=SyntheticSource(missing_gust=True))
    assert first["warnings"] == [{"step": 0, "missing_parameters": ["10fg"]}]
    assert "gust" not in first["steps"][0]["layers"] and "gust" in first["steps"][1]["layers"]

    class CompleteSource(SyntheticSource):
        def latest_run(self, model, *, step, not_before):
            return not_before

    source = CompleteSource()
    second = build("ifs", "latest", "0,3", "msl,gust", out, source=source, previous_output=old)
    assert second["run"] == first["run"] and second["warnings"] == []
    assert "gust" in second["steps"][0]["layers"]
    assert (out / "gust/000.png").is_file()
    assert (out / "gust/003.png").read_bytes() == (old / "gust/003.png").read_bytes()


def test_offline_build_writes_layers_and_manifest(tmp_path):
    manifest = build(
        "ifs",
        "2026091300",
        "12",
        "wind10m,t2m,precip",
        tmp_path,
        source=OfflineSource(),
    )
    assert manifest["steps"][0]["valid_time"] == "2026-09-13T12:00:00Z"
    assert manifest["license"] == "CC-BY-4.0"
    assert set(manifest["steps"][0]["layers"]) == {"wind10m", "t2m", "precip"}
    assert (tmp_path / "manifest.json").is_file()
    assert (tmp_path / "wind10m" / "012.png").is_file()


def test_build_reports_each_completed_step_only_on_stderr(tmp_path, capsys, monkeypatch):
    instants = iter((10.0, 11.25))
    monkeypatch.setattr(build_module, "monotonic", lambda: next(instants), raising=False)

    build(
        "ifs",
        "2026091300",
        "12",
        "wind10m,t2m,precip",
        tmp_path,
        source=OfflineSource(),
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "passo 12 completato in 1.25 s\n"



def test_manifest_dichiara_origine_della_griglia(tmp_path):
    """La griglia ECMWF parte a 180 gradi est: senza origine dichiarata il client
    disegna il mondo ruotato di meta' senza che nulla segnali l'errore."""
    manifest = build(
        "ifs", "2026091300", "12", "wind10m,t2m,precip", tmp_path, source=OfflineSource()
    )
    grid = manifest["grid"]
    assert grid["width"] == 1440 and grid["height"] == 721
    assert grid["lon0"] == -180.0, "origine longitudine mancante o sbagliata"
    assert grid["lat0"] == 90.0
    assert grid["dlon"] == 0.25 and grid["dlat"] == 0.25
    assert "scanning_mode" in grid


def test_build_publishes_dpc_and_keeps_unchanged_geometry(tmp_path, dpc_pair, monkeypatch):
    manifest = build("ifs", "2026091300", "12", "t2m", tmp_path, source=OfflineSource())
    entry = manifest["allerte"]
    assert entry == {
        "url": "allerte.json", "zone_url": "zone-allerta.json",
        "file": "allerte.json", "zone": "zone-allerta.json", "bollettino": "20261025_1326",
        "emesso": "2026-10-25T13:26:00+01:00", "impronta_zone": geometry_fingerprint(dpc_pair[0]),
        "stato": "aggiornato",
    }
    assert json.loads((tmp_path / entry["url"]).read_text(encoding="utf-8"))["bollettino"] == entry["bollettino"]
    zone_file = tmp_path / entry["zone_url"]
    previous = zone_file.read_bytes(), zone_file.stat().st_mtime_ns

    def must_not_regenerate(*args, **kwargs):
        raise AssertionError("geometrie identiche non devono essere rigenerate")

    monkeypatch.setattr(build_module, "simplify_zones", must_not_regenerate)
    repeated = build("ifs", "2026091300", "12", "t2m", tmp_path, source=OfflineSource())
    assert repeated["allerte"]["stato"] == "aggiornato"
    assert (zone_file.read_bytes(), zone_file.stat().st_mtime_ns) == previous


def test_changed_geometry_is_regenerated(tmp_path, dpc_pair):
    first = build("ifs", "2026091300", "12", "t2m", tmp_path, source=OfflineSource())
    changed = deepcopy(dpc_pair[0])
    # Traslazione completa: cambia davvero il file geometrico, senza aprire gli anelli.
    for point in changed["features"][0]["geometry"]["coordinates"][0]:
        point[0] += 0.1

    class ChangedDPC:
        def latest_bulletin(self):
            return "20261026_1326", changed, dpc_pair[1]

    previous = (tmp_path / "zone-allerta.json").read_bytes()
    second = build("ifs", "2026091300", "12", "t2m", tmp_path,
                   source=OfflineSource(), dpc_source=ChangedDPC())
    assert second["allerte"]["stato"] == "aggiornato"
    assert second["allerte"]["impronta_zone"] != first["allerte"]["impronta_zone"]
    assert (tmp_path / "zone-allerta.json").read_bytes() != previous


class FailedDPC:
    def latest_bulletin(self):
        raise DPCError("host=api.github.com HTTP=503; tentativi=3")


def test_failed_dpc_keeps_last_good_files_and_ecmwf_continues(tmp_path, capsys):
    first = build("ifs", "2026091300", "12", "t2m", tmp_path, source=OfflineSource())
    old_files = {name: (tmp_path / name).read_bytes() for name in ("allerte.json", "zone-allerta.json")}
    second = build("ifs", "2026091306", "12", "t2m", tmp_path,
                   source=OfflineSource(), dpc_source=FailedDPC())
    assert second["run"] == "2026091306"
    assert second["steps"][0]["layers"]["t2m"]
    assert second["allerte"] == {**first["allerte"], "stato": "non aggiornato"}
    assert all((tmp_path / name).read_bytes() == content for name, content in old_files.items())
    assert second["warnings"][-1]["source"] == "DPC"
    assert "::warning::DPC non aggiornato: DPCError: host=api.github.com HTTP=503" in capsys.readouterr().err
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == second


def test_first_dpc_failure_has_warning_without_fabricated_alerts(tmp_path):
    manifest = build("ifs", "2026091300", "12", "t2m", tmp_path,
                     source=OfflineSource(), dpc_source=FailedDPC())
    assert "allerte" not in manifest
    assert not (tmp_path / "allerte.json").exists()
    assert manifest["warnings"][-1]["source"] == "DPC"


def test_unknown_level_preserves_previous_files(tmp_path, dpc_pair):
    first = build("ifs", "2026091300", "12", "t2m", tmp_path, source=OfflineSource())
    previous = (tmp_path / "allerte.json").read_bytes()
    dpc_pair[0]["features"][0]["properties"]["Per rischio idraulico"] = "INDEFINITO"

    class InvalidDPC:
        def latest_bulletin(self):
            return "20261026_1326", *dpc_pair

    result = build("ifs", "2026091300", "12", "t2m", tmp_path,
                   source=OfflineSource(), dpc_source=InvalidDPC())
    assert result["allerte"] == {**first["allerte"], "stato": "non aggiornato"}
    assert (tmp_path / "allerte.json").read_bytes() == previous


class FailedVigilanza:
    def latest_bulletin(self):
        raise DPCError("vigilanza HTTP=503")


def test_build_publishes_vigilanza(tmp_path):
    manifest = build("ifs", "2026091300", "12", "t2m", tmp_path, source=OfflineSource())
    assert manifest["vigilanza"] == {"url": "vigilanza.json", "file": "vigilanza.json", "data": "2026-10-25", "stato": "aggiornato"}
    bulletin = json.loads((tmp_path / "vigilanza.json").read_text(encoding="utf-8"))
    assert bulletin["data"] == manifest["vigilanza"]["data"]
    assert len(bulletin["giorni"][0]["fenomeni"]) == 27
    assert bulletin["giorni"][0]["fenomeni"][0] == {
        "id": 1, "categoria": "pioggia", "nome": "Piogge sparse o intermittenti",
        "lat": 38.0706, "lon": 12.627,
    }
    assert not (tmp_path / "vigilanza.json.tmp").exists()


def test_unknown_vigilanza_phenomenon_is_published_with_warning(tmp_path, vig_bulletin, caplog):
    class UnknownPhenomenonVigilanza:
        def latest_bulletin(self):
            inputs = vig_bulletin()
            next(iter(inputs[2]["oggi"]["objects"].values()))["geometries"][0]["properties"]["id_fenomeno"] = 999
            return inputs

    manifest = build("ifs", "2026091300", "12", "t2m", tmp_path,
                     source=OfflineSource(), vigilanza_source=UnknownPhenomenonVigilanza())
    assert manifest["vigilanza"]["stato"] == "aggiornato"
    bulletin = json.loads((tmp_path / "vigilanza.json").read_text(encoding="utf-8"))
    point = bulletin["giorni"][0]["fenomeni"][0]
    assert (point["id"], point["categoria"], point["nome"]) == (999, "altro", "Fenomeno 999")
    assert any(record.levelname == "WARNING" and "999" in record.getMessage() for record in caplog.records)
    assert not (tmp_path / "vigilanza.json.tmp").exists()


def test_failed_vigilanza_preserves_last_good_and_other_sources(tmp_path, capsys):
    first = build("ifs", "2026091300", "12", "t2m", tmp_path, source=OfflineSource())
    good = (tmp_path / "vigilanza.json").read_bytes()
    second = build("ifs", "2026091306", "12", "t2m", tmp_path,
                   source=OfflineSource(), vigilanza_source=FailedVigilanza())
    assert second["vigilanza"] == {**first["vigilanza"], "stato": "non aggiornato"}
    assert (tmp_path / "vigilanza.json").read_bytes() == good
    assert second["run"] == "2026091306" and second["steps"][0]["layers"]["t2m"]
    assert second["allerte"]["stato"] == "aggiornato"
    assert second["warnings"][-1]["source"] == "DPC vigilanza"
    assert "::warning::DPC vigilanza non aggiornato: DPCError: vigilanza HTTP=503" in capsys.readouterr().err
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == second


def test_first_vigilanza_failure_has_no_fabricated_product(tmp_path):
    manifest = build("ifs", "2026091300", "12", "t2m", tmp_path,
                     source=OfflineSource(), vigilanza_source=FailedVigilanza())
    assert "vigilanza" not in manifest
    assert not (tmp_path / "vigilanza.json").exists()
    assert manifest["allerte"]["stato"] == "aggiornato"
    assert manifest["warnings"][-1]["source"] == "DPC vigilanza"


def test_invalid_vigilanza_preserves_good_file(tmp_path, vig_bulletin):
    first = build("ifs", "2026091300", "12", "t2m", tmp_path, source=OfflineSource())
    good = (tmp_path / "vigilanza.json").read_bytes()

    class InvalidVigilanza:
        def latest_bulletin(self):
            stamp, index, topologies, style = vig_bulletin()
            index["today"]["html_description"] = "<p>incompleto</p>"
            return stamp, index, topologies, style

    manifest = build("ifs", "2026091300", "12", "t2m", tmp_path,
                     source=OfflineSource(), vigilanza_source=InvalidVigilanza())
    assert manifest["vigilanza"] == {**first["vigilanza"], "stato": "non aggiornato"}
    assert (tmp_path / "vigilanza.json").read_bytes() == good


def test_build_adds_complete_icon_eu_without_changing_ecmwf(tmp_path, tiny_index):
    baseline = build("ifs", "2026091300", "12", "t2m,precip", tmp_path / "baseline",
                     source=OfflineSource())
    dwd, _ = synthetic_source()
    manifest = build("ifs", "2026091300", "12", "t2m,precip", tmp_path,
                     source=OfflineSource(), dwd_source=dwd)
    assert {key: value for key, value in manifest.items() if key != "precip_eu"} == baseline
    assert len(manifest["precip_eu"]["steps"]) == 72
    assert (tmp_path / "precip_eu/072.png").is_file()
    for name in ("t2m/012.png", "precip/012.png"):
        assert (tmp_path / name).read_bytes() == (tmp_path / "baseline" / name).read_bytes()
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == manifest


@pytest.mark.parametrize("failure,expected", [
    ("missing", "PT036H00M.grib2"), ("decode", "firma GRIB mancante"),
    ("encode", "disco non disponibile"), ("discovery", "sonda non disponibile"),
])
def test_icon_eu_failure_omits_entire_block_and_preserves_ecmwf_and_dpc(
        tmp_path, capsys, monkeypatch, tiny_index, failure, expected):
    # Una voce precedente non va ripubblicata quando mancano i PNG o la fonte fallisce.
    (tmp_path / "manifest.json").write_text(json.dumps({"precip_eu": {"run": "old"}}))
    dwd, _ = synthetic_source(missing=36 if failure == "missing" else None,
                              payload=b"corrotto" if failure == "decode" else None)
    if failure == "discovery":
        def unavailable():
            raise RuntimeError("sonda non disponibile")
        dwd.latest_run = unavailable
    if failure == "encode":
        import pipeline.source_dwd as dwd_module
        def bad_encode(*args, **kwargs):
            raise OSError("disco non disponibile")
        monkeypatch.setattr(dwd_module, "encode_precip_rate", bad_encode)
    manifest = build("ifs", "2026091300", "12", "t2m", tmp_path,
                     source=OfflineSource(), dwd_source=dwd)
    assert "precip_eu" not in manifest
    assert manifest["steps"][0]["layers"]["t2m"]["url"] == "t2m/012.png"
    assert (tmp_path / "t2m/012.png").is_file()
    assert manifest["allerte"]["stato"] == manifest["vigilanza"]["stato"] == "aggiornato"
    assert manifest["warnings"][0]["source"] == "ICON-EU"
    assert expected in manifest["warnings"][0]["message"]
    assert "::warning::ICON-EU non pubblicato:" in capsys.readouterr().err
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == manifest


def test_cli_enables_icon_eu(monkeypatch, tmp_path):
    source = object()
    calls = []
    monkeypatch.setattr(build_module, "DWDSource", lambda: source)
    monkeypatch.setattr(build_module, "build", lambda *args, **kwargs: calls.append(kwargs))
    assert build_module.main(["--model", "ifs", "--run", "latest", "--steps", "0-72",
                              "--layers", "t2m", "--out", str(tmp_path)]) == 0
    assert calls == [{"dwd_source": source}]
