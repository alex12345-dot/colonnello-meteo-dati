from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from pipeline import source_ecmwf
from pipeline.source_ecmwf import (
    MAX_BACKOFF_SECONDS,
    ECMWFSource,
    NetworkError,
    RunNotAvailable,
    find_parameters,
    forecast_url,
    parse_index,
    range_header,
)


FIXTURES = Path(__file__).parent / "fixtures"
MIRROR_URLS = (
    "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
    "https://data.ecmwf.int/forecasts",
)
TERZA = "https://storage.googleapis.com/ecmwf-open-data"
MIRROR_VERI = source_ecmwf.MIRROR_URLS


@pytest.fixture(autouse=True)
def due_mirror(monkeypatch):
    """Rotazione, esclusioni e conteggi qui sotto sono descritti su due host."""
    monkeypatch.setattr(source_ecmwf, "MIRROR_URLS", MIRROR_URLS)


def test_terza_copia_salva_la_richiesta_se_cadono_le_prime_due(monkeypatch):
    monkeypatch.setattr(source_ecmwf, "MIRROR_URLS", MIRROR_VERI)
    assert MIRROR_VERI == (*MIRROR_URLS, TERZA)
    chiamate = []

    def opener(request, timeout):
        chiamate.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]):
            raise HTTPError(request.full_url, 503, "Slow Down", {}, None)
        if request.full_url.startswith(MIRROR_URLS[1]):
            raise ConnectionResetError("caduta")
        return _index_ok()

    source = ECMWFSource(opener=opener, sleeper=lambda _: None)
    for passo in (0, 3, 6, 9):
        assert source.get_index("ifs", "2026091300", passo)
    assert chiamate[-1].startswith(TERZA)
    assert len(chiamate) <= 12


def test_corsa_assente_solo_se_lo_dicono_tutte_e_tre(monkeypatch):
    monkeypatch.setattr(source_ecmwf, "MIRROR_URLS", MIRROR_VERI)
    chiamate = []

    def opener(request, timeout):
        chiamate.append(request.full_url)
        raise HTTPError(request.full_url, 404, "Not Found", {}, None)

    with pytest.raises(RunNotAvailable):
        ECMWFSource(opener=opener, sleeper=lambda _: None).get_index("ifs", "2026091300", 12)
    assert len(chiamate) == 3


def test_index_parsing_and_range_headers():
    entries = parse_index((FIXTURES / "ifs-12h.index").read_text(encoding="utf-8"))
    selected, absent = find_parameters(
        entries,
        ["10u", "10v", "2t", "tp", "msl", "10fg"],
        optional=["10fg"],
    )
    assert absent == []
    assert range_header(selected["10fg"]) == {"Range": "bytes=72929041-74354598"}
    assert range_header(selected["10u"]) == {"Range": "bytes=9964219-10841526"}
    assert range_header(selected["2t"]) == {"Range": "bytes=20612669-21273805"}


def test_forecast_url_matches_public_bucket_layout():
    assert forecast_url("ifs", "2026091300", 12, "grib2").endswith(
        "/20260913/00z/ifs/0p25/oper/20260913000000-12h-oper-fc.grib2"
    )


def test_404_is_run_not_available_without_becoming_network_error():
    calls = []

    def missing(request, timeout):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 404, "missing", {}, None)

    source = ECMWFSource(opener=missing, sleeper=lambda _: None)
    with pytest.raises(RunNotAvailable):
        source.get_index("ifs", "2026091300", 12)
    path = "/20260913/00z/ifs/0p25/oper/20260913000000-12h-oper-fc.index"
    assert calls == [
        f"{host}{path}" for host in MIRROR_URLS
    ]


def test_404_on_one_mirror_can_succeed_on_the_other():
    calls = []

    def delayed_replication(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise HTTPError(request.full_url, 404, "Not Found", {}, None)
        return _index_ok()

    source = ECMWFSource(opener=delayed_replication, sleeper=lambda _: None)
    assert source.get_index("ifs", "2026091300", 12)
    assert calls[0].startswith(MIRROR_URLS[0])
    assert calls[1].startswith(MIRROR_URLS[1])


def test_attempts_one_404_on_all_mirrors_is_run_not_available():
    calls = []

    def missing(request, timeout):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 404, "Not Found", {}, None)

    source = ECMWFSource(attempts=1, opener=missing, sleeper=lambda _: None)
    with pytest.raises(RunNotAvailable):
        source.get_index("ifs", "2026091300", 12)
    assert [url.startswith(MIRROR_URLS[0]) for url in calls] == [True, False]


def test_attempts_one_404_on_first_mirror_can_succeed_on_second():
    calls = []

    def delayed_replication(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]):
            raise HTTPError(request.full_url, 404, "Not Found", {}, None)
        return _index_ok()

    source = ECMWFSource(attempts=1, opener=delayed_replication, sleeper=lambda _: None)
    assert source.get_index("ifs", "2026091300", 12)
    assert [url.startswith(MIRROR_URLS[0]) for url in calls] == [True, False]


def test_503_on_first_mirror_rotates_to_second_and_succeeds(capsys):
    calls = []
    waits = []

    def throttled_once(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise HTTPError(request.full_url, 503, "Slow Down", {}, None)
        return _index_ok()

    source = ECMWFSource(opener=throttled_once, sleeper=waits.append)
    assert source.get_index("ifs", "2026091300", 12)
    assert calls[0].startswith(MIRROR_URLS[0])
    assert calls[1].startswith(MIRROR_URLS[1])
    assert waits == [0.5]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert MIRROR_URLS[0] in captured.err
    assert "stato=503" in captured.err
    assert "tentativo=1" in captured.err
    assert "attesa=0.5" in captured.err


def test_transient_failures_rotate_mirrors_on_every_attempt():
    calls = []

    def throttled(request, timeout):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 503, "Slow Down", {}, None)

    source = ECMWFSource(attempts=3, opener=throttled, sleeper=lambda _: None)
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091300", 12)
    assert [url.startswith(MIRROR_URLS[0]) for url in calls] == [True, False, True]


def test_network_exception_is_reported_on_stderr(capsys):
    def offline(request, timeout):
        raise URLError("offline reale")

    source = ECMWFSource(attempts=1, opener=offline, sleeper=lambda _: None)
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091300", 12)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "URLError" in captured.err
    assert "offline reale" in captured.err
    assert "tentativo=1" in captured.err


def test_network_error_retries_and_stays_distinct():
    calls = []

    def offline(request, timeout):
        calls.append(request.full_url)
        raise URLError("offline")

    source = ECMWFSource(attempts=3, opener=offline, sleeper=lambda _: None)
    with pytest.raises(NetworkError) as raised:
        source.get_index("ifs", "2026091300", 12)
    assert not isinstance(raised.value, RunNotAvailable)
    assert len(calls) == 3


def test_connection_failures_exclude_host_across_requests(capsys):
    calls = []

    def first_mirror_offline(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]):
            raise TimeoutError("mirror irraggiungibile")
        return _index_ok()

    source = ECMWFSource(opener=first_mirror_offline, sleeper=lambda _: None)
    source.get_index("ifs", "2026091300", 12)
    source.get_index("ifs", "2026091306", 12)
    source.get_index("ifs", "2026091312", 12)

    assert [url.startswith(MIRROR_URLS[0]) for url in calls] == [
        True,
        False,
        True,
        False,
        False,
    ]
    captured = capsys.readouterr()
    assert captured.err.count(f"ECMWF host={MIRROR_URLS[0]} escluso") == 1
    assert "errori_connessione=2" in captured.err


def test_transient_http_errors_do_not_exclude_host():
    calls = []

    def throttled_primary_offline_secondary(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]):
            raise HTTPError(request.full_url, 503, "Slow Down", {}, None)
        raise TimeoutError("mirror irraggiungibile")

    source = ECMWFSource(
        attempts=6,
        opener=throttled_primary_offline_secondary,
        sleeper=lambda _: None,
    )
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091300", 12)

    assert [url.startswith(MIRROR_URLS[0]) for url in calls] == [
        True,
        False,
        True,
        False,
        True,
        True,
    ]


def test_all_excluded_hosts_reset_connection_failures():
    calls = []

    def offline(request, timeout):
        calls.append(request.full_url)
        raise TimeoutError("mirror irraggiungibile")

    source = ECMWFSource(attempts=5, opener=offline, sleeper=lambda _: None)
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091300", 12)

    assert [url.startswith(MIRROR_URLS[0]) for url in calls] == [
        True,
        False,
        True,
        False,
        True,
    ]
    assert source._connection_failures == {MIRROR_URLS[0]: 1}
    assert source._excluded_hosts == set()


def test_503_slow_down_insiste_molte_volte_con_attese_brevi():
    # Il "503 Slow Down" del bucket ECMWF colpisce ~55 % delle richieste anche a una al
    # secondo (misura del 17/09/2026): e' una moneta, non una punizione al nostro ritmo.
    # Quindi conta il numero di tentativi, e le prime attese devono restare brevi.
    waits = []
    calls = []

    def throttled(request, timeout):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 503, "Slow Down", {}, None)

    source = ECMWFSource(opener=throttled, sleeper=waits.append)
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091300", 0)
    # 0,55^16 = 0,007 % di perdere una richiesta: su ~110 richieste il giro regge.
    assert len(calls) == 16
    assert waits[:5] == [0.5, 1.0, 2.0, 4.0, 8.0]
    assert sum(waits[:5]) <= 16.0  # i primi cinque tentativi entro un quarto di minuto
    assert max(waits) == MAX_BACKOFF_SECONDS  # nessuna attesa da un minuto senza Retry-After


def test_503_ripetuti_finiscono_comunque_in_un_successo():
    # Il difetto vero del 16-17/09/2026: dodici 503 di fila esaurivano i sei tentativi e
    # facevano morire il giro su una corsa che c'era. Ora la tredicesima risposta si prende.
    risposte = []

    class Risposta:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return b'{"param": "2t", "_offset": 0, "_length": 10}'

    def flaky(request, timeout):
        risposte.append(request.full_url)
        if len(risposte) <= 12:
            raise HTTPError(request.full_url, 503, "Slow Down", {}, None)
        return Risposta()

    source = ECMWFSource(opener=flaky, sleeper=lambda _: None)
    assert source.get_index("ifs", "2026091300", 0)[0]["param"] == "2t"
    assert len(risposte) == 13


def test_budget_temporale_interrompe_i_tentativi_lenti():
    # Una sequenza di timeout non deve moltiplicare 16 volte il timeout di rete e consumare
    # il job intero. Il secondo tentativo riceve soltanto il tempo ancora disponibile.
    elapsed = [0.0]
    timeouts = []

    def clock():
        return elapsed[0]

    def slow_timeout(request, timeout):
        timeouts.append(timeout)
        elapsed[0] += timeout
        raise TimeoutError("rete lenta")

    def sleep(seconds):
        elapsed[0] += seconds

    source = ECMWFSource(
        opener=slow_timeout,
        sleeper=sleep,
        clock=clock,
        timeout=30.0,
        max_elapsed=60.0,
    )
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091300", 0)

    assert timeouts == [30.0, 29.5]
    assert elapsed[0] == 60.0


def test_permanent_http_errors_are_not_retried():
    calls = []

    def forbidden(request, timeout):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 403, "Forbidden", {}, None)

    source = ECMWFSource(opener=forbidden, sleeper=lambda _: pytest.fail("non deve attendere"))
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091300", 0)
    assert len(calls) == 1


def test_retry_after_is_clamped_and_accepts_http_date():
    from email.message import Message
    from datetime import datetime, timedelta, timezone
    from pipeline.source_ecmwf import MAX_WAIT_SECONDS, _retry_after_seconds

    def err(value):
        headers = Message()
        headers["Retry-After"] = value
        return HTTPError("u", 503, "Slow Down", headers, None)

    assert _retry_after_seconds(err("3600")) == MAX_WAIT_SECONDS
    assert _retry_after_seconds(err("inf")) is None
    assert _retry_after_seconds(err("-5")) == 0.0
    now = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)
    later = (now + timedelta(seconds=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert _retry_after_seconds(err(later), now=now) == 30.0
    assert _retry_after_seconds(err("boh")) is None


def test_incomplete_read_is_retried():
    from http.client import IncompleteRead

    state = {"n": 0}
    index_text = (FIXTURES / "ifs-12h.index").read_bytes()

    class Body:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            state["n"] += 1
            if state["n"] == 1:
                raise IncompleteRead(b"met")
            return index_text

    source = ECMWFSource(opener=lambda request, timeout: Body(), sleeper=lambda _: None)
    assert source.get_index("ifs", "2026091300", 12)
    assert state["n"] == 2


def test_503_honours_retry_after_and_then_succeeds():
    from email.message import Message

    waits = []
    state = {"n": 0}
    index_text = (FIXTURES / "ifs-12h.index").read_bytes()

    class Ok:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return index_text

    def flaky(request, timeout):
        state["n"] += 1
        if state["n"] == 1:
            headers = Message()
            headers["Retry-After"] = "30"
            raise HTTPError(request.full_url, 503, "Slow Down", headers, None)
        return Ok()

    source = ECMWFSource(opener=flaky, sleeper=waits.append)
    assert source.get_index("ifs", "2026091300", 12)
    assert waits == [30.0]
    assert state["n"] == 2


def _index_ok():
    index_text = (FIXTURES / "ifs-12h.index").read_bytes()

    class Ok:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return index_text

    return Ok()


def test_latest_run_stops_at_the_first_published_run():
    # 16/09/2026: la sonda chiedeva tutte le 12 candidate e un 503 sulla decima
    # buttava via la corsa buona gia' trovata. Ora: entrambi i mirror confermano
    # la 404 della prima candidata, poi la seconda candidata risponde 200 e si ferma.
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        if len(calls) <= 2:
            raise HTTPError(request.full_url, 404, "Not Found", {}, None)
        return _index_ok()

    from datetime import datetime, timezone
    source = ECMWFSource(opener=opener, sleeper=lambda _: None)
    run = source.latest_run("ifs", now=datetime(2026, 9, 16, 18, 30, tzinfo=timezone.utc))
    assert run == datetime(2026, 9, 16, 12, tzinfo=timezone.utc)
    assert len(calls) == 3


def test_latest_run_falls_back_twice_and_logs_each_candidate(capsys):
    now = datetime(2026, 11, 19, 22, 24, tzinfo=timezone.utc)
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        if "/06z/" in request.full_url:
            return _index_ok()
        raise HTTPError(request.full_url, 404, "Not Found", {}, None)

    source = ECMWFSource(opener=opener, sleeper=lambda _: None)
    assert source.latest_run("ifs", now=now) == now.replace(hour=6, minute=0)
    assert [url.split("/20261119/")[1][:3] for url in calls] == ["18z", "18z", "12z", "12z", "06z"]
    log = capsys.readouterr().err
    assert "corsa=2026111918 index=+0h HTTP 404 su tutti i mirror" in log
    assert "corsa=2026111912 index=+0h HTTP 404 su tutti i mirror" in log
    assert "corsa=2026111906 index=+0h disponibile" in log


def test_latest_run_probes_at_most_four_candidates():
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 404, "Not Found", {}, None)

    source = ECMWFSource(opener=opener, sleeper=lambda _: None)
    with pytest.raises(RunNotAvailable, match="ultime 4 corse"):
        source.latest_run("ifs", now=datetime(2026, 11, 19, 22, tzinfo=timezone.utc))
    assert len(calls) == 4 * len(MIRROR_URLS)


@pytest.mark.parametrize("head_status", [404, 405, 503, None])
def test_latest_run_rechecks_throttled_mirror_with_head(head_status, capsys):
    now = datetime(2026, 11, 19, 22, tzinfo=timezone.utc)
    calls = []

    def opener(request, timeout):
        method = request.get_method()
        calls.append((request.full_url, method))
        if "/12z/" in request.full_url:
            return _index_ok()
        if not request.full_url.startswith(MIRROR_URLS[0]):
            raise HTTPError(request.full_url, 404, "Not Found", {}, None)
        if method == "HEAD" and head_status is None:
            raise TimeoutError("mirror irraggiungibile sul HEAD")
        status = head_status if method == "HEAD" else 503
        raise HTTPError(request.full_url, status, "simulato", {}, None)

    source = ECMWFSource(opener=opener, attempts=4, sleeper=lambda _: None)
    if head_status == 404:
        assert source.latest_run("ifs", now=now) == now.replace(hour=12)
        assert [method for _, method in calls] == ["GET", "GET", "HEAD", "GET"]
    else:
        with pytest.raises(NetworkError):
            source.latest_run("ifs", now=now)
        assert all("/18z/" in url for url, _ in calls)
        assert "disponibilita' indeterminata" in capsys.readouterr().err
    assert sum(method == "HEAD" for _, method in calls) == 1


def test_latest_run_does_not_advance_on_404_and_unreachable_mirror():
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]):
            raise HTTPError(request.full_url, 404, "Not Found", {}, None)
        raise TimeoutError("mirror irraggiungibile")

    source = ECMWFSource(attempts=3, opener=opener, sleeper=lambda _: None)
    with pytest.raises(NetworkError):
        source.latest_run("ifs", now=datetime(2026, 11, 19, 22, tzinfo=timezone.utc))
    assert all("/18z/" in url for url in calls)


def test_available_runs_keeps_newer_runs_when_an_older_one_is_throttled():
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        if len(calls) <= 2:
            return _index_ok()
        raise HTTPError(request.full_url, 503, "Slow Down", {}, None)

    from datetime import datetime, timezone
    source = ECMWFSource(attempts=2, opener=opener, sleeper=lambda _: None)
    runs = source.available_runs("ifs", now=datetime(2026, 9, 16, 18, 30, tzinfo=timezone.utc))
    assert len(runs) == 2
    assert len(calls) == 4  # due riuscite + due tentativi della terza, poi stop


def test_un_host_escluso_non_rende_la_corsa_assente():
    # Rilievo [P1] della review del 18/09/2026: un mirror che dice 404 e l'altro che va in
    # timeout NON provano che la corsa manchi. Se qui tornasse RunNotAvailable, latest_run
    # scivolerebbe silenziosamente su una corsa piu' vecchia e l'app resterebbe con dati
    # vecchi invece di far fallire il giro.
    def primo_assente_secondo_irraggiungibile(request, timeout):
        if request.full_url.startswith(MIRROR_URLS[0]):
            raise HTTPError(request.full_url, 404, "Not Found", {}, None)
        raise TimeoutError("mirror irraggiungibile")

    source = ECMWFSource(
        attempts=6, opener=primo_assente_secondo_irraggiungibile, sleeper=lambda _: None
    )
    with pytest.raises(NetworkError) as raised:
        source.get_index("ifs", "2026091300", 12)
    assert not isinstance(raised.value, RunNotAvailable)


def test_una_risposta_riuscita_azzera_i_fallimenti_di_connessione():
    # Rilievo [P2]: i fallimenti vanno contati consecutivi. Due timeout separati da decine di
    # richieste riuscite non sono un host guasto, e escluderlo toglie failover proprio mentre
    # si scaricano i cento oggetti del giro.
    calls = []
    # Esiti programmati del primo host, nell'ordine in cui viene interrogato: un intoppo,
    # poi due risposte buone, poi un secondo intoppo molto piu' tardi.
    esiti_host0 = iter([False, True, True, False, True])

    def guasto_isolato(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]) and not next(esiti_host0):
            raise TimeoutError("intoppo isolato")
        return _index_ok()

    source = ECMWFSource(opener=guasto_isolato, sleeper=lambda _: None)
    for ora in ("2026091300", "2026091306", "2026091312", "2026091318", "2026091400"):
        assert source.get_index("ifs", ora, 12)

    # Due fallimenti separati da richieste riuscite non escludono l'host: l'ultima richiesta
    # deve ripartire dal primo mirror e ottenere risposta da li'.
    assert calls[-1].startswith(MIRROR_URLS[0])
    assert sum(1 for url in calls if url.startswith(MIRROR_URLS[0])) == 5


def test_un_host_escluso_che_torna_a_rispondere_rientra_in_rotazione():
    # Rilievo [P2] della terza review del 18/09/2026: l'esclusione e' un sospetto, non una
    # condanna. Se l'host escluso viene interrogato come ripiego e risponde, ha dimostrato di
    # essere tornato: tenerlo fuori lascerebbe il resto del giro senza failover.
    calls = []
    stato = {"host0_giu": True, "host1_assente": False}

    def mirror_che_cambiano_stato(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]):
            if stato["host0_giu"]:
                raise TimeoutError("mirror irraggiungibile")
            return _index_ok()
        if stato["host1_assente"]:
            raise HTTPError(request.full_url, 404, "Not Found", {}, None)
        return _index_ok()

    source = ECMWFSource(opener=mirror_che_cambiano_stato, sleeper=lambda _: None)

    # host0 va in timeout due volte di fila e viene escluso; le corse arrivano da host1.
    assert source.get_index("ifs", "2026091300", 12)
    assert source.get_index("ifs", "2026091306", 12)
    assert MIRROR_URLS[0] in source._excluded_hosts

    # host0 e' tornato e host1 non ha ancora l'oggetto: il ripiego interroga l'escluso,
    # che risponde e quindi rientra in rotazione.
    stato["host0_giu"] = False
    stato["host1_assente"] = True
    assert source.get_index("ifs", "2026091312", 12)
    assert MIRROR_URLS[0] not in source._excluded_hosts

    calls.clear()
    assert source.get_index("ifs", "2026091318", 12)
    assert calls[0].startswith(MIRROR_URLS[0])


def test_host_escluso_rientra_quando_l_unico_attivo_strozza():
    # Rilievo [P2] della quarta review: se l'unico host attivo risponde 503, l'escluso non
    # veniva piu' interrogato e si bruciavano tutti i tentativi su un mirror strozzato pur
    # avendone uno sano.
    calls = []
    stato = {"host0_giu": True}

    def host0_giu_poi_su_host1_strozzato(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]):
            if stato["host0_giu"]:
                raise TimeoutError("mirror irraggiungibile")
            return _index_ok()
        raise HTTPError(request.full_url, 503, "Slow Down", {}, None)

    source = ECMWFSource(attempts=8, opener=host0_giu_poi_su_host1_strozzato, sleeper=lambda _: None)
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091300", 12)
    assert MIRROR_URLS[0] in source._excluded_hosts

    stato["host0_giu"] = False
    calls.clear()
    assert source.get_index("ifs", "2026091306", 12)
    assert any(url.startswith(MIRROR_URLS[0]) for url in calls)
    assert MIRROR_URLS[0] not in source._excluded_hosts


def test_una_risposta_http_interrompe_la_sequenza_di_fallimenti():
    # Rilievo [P2] della quarta review: un 404 o un 503 sono RISPOSTE, quindi provano che
    # l'host e' raggiungibile. La sequenza timeout, 503, timeout non e' un mirror guasto.
    esiti = iter(["timeout", "503", "timeout", "ok", "ok", "ok"])

    def host0_alterno(request, timeout):
        if not request.full_url.startswith(MIRROR_URLS[0]):
            return _index_ok()
        esito = next(esiti)
        if esito == "timeout":
            raise TimeoutError("intoppo isolato")
        if esito == "503":
            raise HTTPError(request.full_url, 503, "Slow Down", {}, None)
        return _index_ok()

    source = ECMWFSource(opener=host0_alterno, sleeper=lambda _: None)
    for ora in ("2026091300", "2026091306", "2026091312"):
        assert source.get_index("ifs", ora, 12)
    assert source._excluded_hosts == set()


def test_l_escluso_ha_una_sola_prova_e_non_brucia_tutti_i_tentativi():
    # Rilievo [P2] della quinta review: con l'unico host attivo che dice 404 e l'escluso in
    # timeout, il ripiego finale riselezionava l'escluso fino a esaurire 16 tentativi e 240 s.
    # Grattare lo stesso muro non produce dati: si esce subito con un errore di rete.
    calls = []

    def host0_giu_host1_assente(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]):
            raise TimeoutError("mirror irraggiungibile")
        raise HTTPError(request.full_url, 404, "Not Found", {}, None)

    source = ECMWFSource(opener=host0_giu_host1_assente, sleeper=lambda _: None)
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091300", 12)
    assert MIRROR_URLS[0] in source._excluded_hosts

    calls.clear()
    with pytest.raises(NetworkError) as raised:
        source.get_index("ifs", "2026091306", 12)
    assert not isinstance(raised.value, RunNotAvailable)
    # host1 dice 404 una volta, host0 ha la sua unica prova: quattro chiamate sono gia' tante.
    assert len(calls) <= 4


def test_una_risposta_503_rimette_in_rotazione_un_host_escluso():
    # Rilievo [P3] della quinta review: l'esclusione nasce dall'irraggiungibilita'. Un 503 e'
    # una risposta, quindi l'host e' tornato raggiungibile e deve rientrare.
    calls = []
    stato = {"host0_giu": True, "host1_assente": False}

    def host0_giu_poi_strozzato(request, timeout):
        calls.append(request.full_url)
        if request.full_url.startswith(MIRROR_URLS[0]):
            if stato["host0_giu"]:
                raise TimeoutError("mirror irraggiungibile")
            raise HTTPError(request.full_url, 503, "Slow Down", {}, None)
        if stato["host1_assente"]:
            raise HTTPError(request.full_url, 404, "Not Found", {}, None)
        return _index_ok()

    source = ECMWFSource(attempts=4, opener=host0_giu_poi_strozzato, sleeper=lambda _: None)
    assert source.get_index("ifs", "2026091300", 12)
    assert source.get_index("ifs", "2026091306", 12)
    assert MIRROR_URLS[0] in source._excluded_hosts

    # host1 non ha l'oggetto: il ripiego interroga l'escluso, che risponde 503. La richiesta
    # fallisce, ma host0 ha dimostrato di essere raggiungibile e deve rientrare in rotazione.
    stato["host0_giu"] = False
    stato["host1_assente"] = True
    calls.clear()
    with pytest.raises(NetworkError):
        source.get_index("ifs", "2026091312", 12)
    assert any(url.startswith(MIRROR_URLS[0]) for url in calls)
    assert MIRROR_URLS[0] not in source._excluded_hosts
