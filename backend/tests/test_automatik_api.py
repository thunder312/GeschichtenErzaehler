import asyncio

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.core.ollama_client import ChatEvent
from app.db import init_db
from app.main import app
import app.api.pipeline as pipeline
from app.core import projekt_dateien as pd
from app.services import projekt_pfad


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        projects_dir=tmp_path / "projects",
        database_path=tmp_path / "novelle_gui.db",
        secret_key_path=tmp_path / ".secret_key",
    )
    settings.projects_dir.mkdir(parents=True, exist_ok=True)
    init_db(settings.database_path)
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


KAPITELTEXT_ENTWURF = (
    "Dies ist ein automatisch geschriebenes Kapitel mit ausreichend vielen "
    "Wörtern, damit die Zielwortzahl locker erreicht wird und keine "
    "automatische Fortsetzung ausgelöst wird. " * 3
)


async def _fake_chat_stream(base_url, rolle, system, user, ueberschreibe=None,
                             timeout=3600.0, format=None, modell_override=None):
    yield ChatEvent("content", text=KAPITELTEXT_ENTWURF)
    yield ChatEvent("done", text=KAPITELTEXT_ENTWURF, meta={"woerter": 40, "token_pro_sekunde": 12.0})


async def _fake_sammle_antwort(base_url, rolle, system, user, format=None, modell_override=None,
                                ueberschreibe=None):
    if format == "json":
        return '{"befunde": []}', {}
    return "Kurze Zusammenfassung des Kapitelstands.", {}


@pytest.fixture(autouse=True)
def _mock_ollama(monkeypatch):
    monkeypatch.setattr(pipeline, "chat_stream", _fake_chat_stream)
    monkeypatch.setattr(pipeline, "_sammle_antwort", _fake_sammle_antwort)


@pytest.fixture
def projekt_mit_kapitelplan(client):
    r = client.post("/api/projects", json={"titel": "Automatiktest", "epoche": "Regency"})
    ordner = r.json()["ordner"]
    geruest = (
        "# STORY-GERUEST\n\n## Rahmen\nJahr: 1815\n\n"
        "## Kapitelplan\n"
        "Kapitel 1: Ein Anfang. 5 Wörter.\n"
        "Kapitel 2: Ein Ende. 5 Wörter.\n"
    )
    client.put(f"/api/projects/{ordner}/geruest", json={"inhalt": geruest})
    return ordner


def test_automatik_status_ohne_lauf_ist_leerzustand(client, projekt_mit_kapitelplan):
    r = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status")
    assert r.status_code == 200
    daten = r.json()
    assert daten["laeuft"] is False
    assert daten["abgeschlossen"] is False
    assert daten["log"] == []


def test_automatik_log_zeigt_fortschritt_waehrend_langsamem_streaming(client, projekt_mit_kapitelplan, monkeypatch):
    """Regression 2026-08-12: Auf einem langsamen KI-Ziel (CPU-Inferenz ohne
    dedizierte GPU) blieb das Automatik-Log zwischen "Autor schreibt..." und
    "Kapitel-Entwurf fertig" mehrere Minuten lang leer, weil Streaming-Chunks
    komplett verworfen wurden (siehe _automatik_log_zeile) - das sah aus wie
    ein Haenger, obwohl im Hintergrund aktiv Text erzeugt wurde. Mit
    AUTOMATIK_FORTSCHRITT_INTERVALL_SEK auf 0 gesetzt (jede Zeitspanne
    "ueberschreitet" die Schwelle) muss JEDER Content-Chunk eine Fortschritts-
    Zeile erzeugen oder aktualisieren - aber alle Chunks derselben laufenden
    Antwort teilen sich EINE Zeile (per Index ersetzt), statt das Log mit
    einer Zeile pro Chunk vollzuspammen."""
    monkeypatch.setattr(pipeline, "AUTOMATIK_FORTSCHRITT_INTERVALL_SEK", 0.0)

    async def _fake_chat_stream_mehrere_chunks(base_url, rolle, system, user, ueberschreibe=None,
                                                timeout=3600.0, format=None, modell_override=None):
        yield ChatEvent("content", text="Erster Teil. ")
        yield ChatEvent("content", text="Zweiter Teil. ")
        yield ChatEvent("content", text="Dritter Teil. " * 20)
        yield ChatEvent("done", text="Erster Teil. Zweiter Teil. " + "Dritter Teil. " * 20,
                         meta={"woerter": 44, "token_pro_sekunde": 5.1})

    monkeypatch.setattr(pipeline, "chat_stream", _fake_chat_stream_mehrere_chunks)

    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 1})
    assert r.status_code == 200

    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    fortschritts_zeilen = [z for z in status["log"] if "schreibt noch" in z]
    # Genau EINE Fortschrittszeile fuer Kapitel 1 - nicht eine je Chunk -,
    # weil alle Chunks derselben Antwort dieselbe Zeile per Index ersetzen.
    # (Kapitel 2 erzeugt eine zweite, eigene Fortschrittszeile.)
    assert 1 <= len(fortschritts_zeilen) <= 2
    assert any("Wörter bisher" in z for z in fortschritts_zeilen)
    # Die finale, echte Wortzahl-Zeile muss weiterhin ganz normal erscheinen.
    assert any("Kapitel-Entwurf fertig" in z for z in status["log"])


def test_automatik_status_fuehrt_aktuellen_autor_text_live_mit(client, projekt_mit_kapitelplan, monkeypatch):
    """Das "Autor"-Fenster im Frontend (SchreibenPage.tsx) zeigt beim
    interaktiven Schreiben den per WebSocket gestreamten Text - im
    Automatikmodus gibt es keine WebSocket-Verbindung, also muss derselbe
    Text ueber aktueller_text() im Status-Objekt ankommen, sonst bleibt das
    Fenster ab dem ersten unbeaufsichtigten Kapitel fuer immer leer."""
    monkeypatch.setattr(pipeline, "AUTOMATIK_FORTSCHRITT_INTERVALL_SEK", 0.0)

    async def _fake_chat_stream_zwei_chunks(base_url, rolle, system, user, ueberschreibe=None,
                                             timeout=3600.0, format=None, modell_override=None):
        yield ChatEvent("content", text="Er trat ans Fenster. ")
        yield ChatEvent("content", text="Der Regen fiel unaufhörlich " * 10)
        yield ChatEvent("done", text="Er trat ans Fenster. " + "Der Regen fiel unaufhörlich " * 10,
                         meta={"woerter": 42, "token_pro_sekunde": 4.5})

    monkeypatch.setattr(pipeline, "chat_stream", _fake_chat_stream_zwei_chunks)

    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 1})
    assert r.status_code == 200

    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    # Nach Abschluss von Kapitel 1 enthaelt aktueller_text den vollstaendigen,
    # zuletzt erzeugten Text (nicht leer, nicht nur den ersten Chunk).
    assert status["aktueller_text"] is not None
    assert "Er trat ans Fenster." in status["aktueller_text"]
    assert "Der Regen fiel unaufhörlich" in status["aktueller_text"]


def test_automatik_start_schreibt_alle_fehlenden_kapitel_und_schliesst_ab(client, projekt_mit_kapitelplan):
    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 2})
    assert r.status_code == 200
    assert r.json()["gestartet"] is True

    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["abgeschlossen"] is True
    assert status["laeuft"] is False
    assert status["fehler"] is None
    assert status["gesamt_kapitel"] == 2
    # Beide Kapitel wurden tatsaechlich als Datei gespeichert.
    r2 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/kapitel/1")
    r3 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/kapitel/2")
    assert r2.status_code == 200 and r2.text.strip()
    assert r3.status_code == 200 and r3.text.strip()


def test_automatik_log_zeigt_pruefer_start_je_durchlauf(client, projekt_mit_kapitelplan):
    """Regression 2026-08-12: Phase 2 (Pruefen & Anwenden je Durchlauf) rief
    _pruefe_kapitel() bisher OHNE jede Log-Zeile auf - zwischen dem Ende
    eines Durchlaufs und der "N Korrektur(en) angewendet"-Zeile des naechsten
    herrschte komplette Stille, bis die vier parallelen Pruefer-Rollen
    fertig waren. Live gemeldet als vermeintlicher Haenger bei Kapitel 6,
    obwohl der Lauf kurz danach sauber abschloss. Jeder Durchlauf muss jetzt
    VOR dem Pruef-Aufruf eine eigene "Prüfer laufen..."-Zeile bekommen."""
    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 2})
    assert r.status_code == 200

    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    pruefer_start_zeilen = [z for z in status["log"] if "Prüfer laufen..." in z]
    # Mindestens ein "Prüfer laufen..." je geschriebenem Kapitel (Phase 2
    # startet fuer jedes Kapitel mit Durchlauf 1).
    assert len(pruefer_start_zeilen) >= status["gesamt_kapitel"]
    assert any("Kapitel 1, Durchlauf 1: Prüfer laufen..." in z for z in status["log"])


def test_automatik_start_ueberspringt_bereits_konvergierte_kapitel_bei_neuem_kapitel(
    client, projekt_mit_kapitelplan,
):
    """Vorfall 2026-09-02 (Produktiv): Nutzer ergaenzt eine bereits fertig
    geprüfte Geschichte im Gerüst um ein weiteres Kapitel und startet
    danach den NORMALEN "Automatikmodus starten"-Button (nicht den
    dedizierten "Weitere Kapitel schreiben"-Button/nur_neue_kapitel-Flag).
    Phase 2 darf die laengst konvergierten Kapitel 1+2 dann NICHT erneut
    durch alle Pruefer-Rollen schicken, sondern nur das neue Kapitel 3
    pruefen."""
    r1 = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 2})
    assert r1.status_code == 200
    status1 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status1["abgeschlossen"] is True

    geruest_mit_kapitel_3 = (
        "# STORY-GERUEST\n\n## Rahmen\nJahr: 1815\n\n"
        "## Kapitelplan\n"
        "Kapitel 1: Ein Anfang. 5 Wörter.\n"
        "Kapitel 2: Ein Ende. 5 Wörter.\n"
        "Kapitel 3: Eine Fortsetzung. 5 Wörter.\n"
    )
    client.put(f"/api/projects/{projekt_mit_kapitelplan}/geruest", json={"inhalt": geruest_mit_kapitel_3})

    r2 = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 2})
    assert r2.status_code == 200
    status2 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status2["abgeschlossen"] is True
    assert status2["gesamt_kapitel"] == 3

    assert any("Kapitel 1: bereits vollständig geprüft" in z for z in status2["log"])
    assert any("Kapitel 2: bereits vollständig geprüft" in z for z in status2["log"])
    assert not any("Kapitel 1, Durchlauf" in z for z in status2["log"])
    assert not any("Kapitel 2, Durchlauf" in z for z in status2["log"])
    assert any("Kapitel 3, Durchlauf 1: Prüfer laufen..." in z for z in status2["log"])


def test_automatik_start_prueft_altes_kapitel_mit_veraltetem_marker_nicht_neu(
    client, projekt_mit_kapitelplan, monkeypatch,
):
    """Wiederkehrender Prod-Vorfall: eine fertig geprüfte Geschichte wird im
    Gerüst um Kapitel erweitert, danach normaler "Automatikmodus starten".
    Phase 2 fing trotzdem wieder bei einem ALTEN Kapitel an, weil dessen
    Konvergenz-Marker durch eine einzelne Handkorrektur im Tab "Prüfen &
    Anwenden" ungültig geworden war (automatik.kapitel_bereits_konvergiert
    greift dann nicht mehr). Regel (b) in _automatik_lauf fängt das ab:
    Kapitel, die schon VOR diesem Lauf existierten und mindestens einmal
    komplett durch Phase 2 liefen (Eintrag in automatik_geprueft.json,
    egal ob aktuell), werden nicht erneut geprüft."""
    from app.services import projekt_pfad

    settings = app.dependency_overrides[get_settings]()
    projekt = projekt_pfad(settings, "daniel", projekt_mit_kapitelplan) / "projekt"

    r1 = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 1})
    assert r1.status_code == 200
    assert client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()["abgeschlossen"] is True

    # Kapitel 1 "von Hand" nachkorrigieren -> sein Marker-Hash passt nicht mehr.
    kap1 = projekt / "kapitel_01.md"
    kap1_neu = kap1.read_text(encoding="utf-8") + "\n\nEin von Hand ergänzter Satz."
    kap1.write_text(kap1_neu, encoding="utf-8")

    geruest_mit_kapitel_3 = (
        "# STORY-GERUEST\n\n## Rahmen\nJahr: 1815\n\n## Kapitelplan\n"
        "Kapitel 1: Ein Anfang. 5 Wörter.\n"
        "Kapitel 2: Ein Ende. 5 Wörter.\n"
        "Kapitel 3: Eine Fortsetzung. 5 Wörter.\n"
    )
    client.put(f"/api/projects/{projekt_mit_kapitelplan}/geruest", json={"inhalt": geruest_mit_kapitel_3})

    geprueft: list[int] = []
    urspruenglich = pipeline._pruefe_kapitel

    async def _spy(settings_, p, base_url, n, kapiteltext, zusatzhinweis=""):
        geprueft.append(n)
        return await urspruenglich(settings_, p, base_url, n, kapiteltext, zusatzhinweis)

    monkeypatch.setattr(pipeline, "_pruefe_kapitel", _spy)

    r2 = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 1})
    assert r2.status_code == 200
    status2 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status2["abgeschlossen"] is True

    # Kapitel 1 (veralteter Marker) UND Kapitel 2 (gültiger Marker) bleiben
    # unberührt, nur das neue Kapitel 3 wird geprüft.
    assert set(geprueft) == {3}
    assert kap1.read_text(encoding="utf-8") == kap1_neu
    assert any("Kapitel 1: vor diesem Lauf bereits geschrieben und geprüft" in z for z in status2["log"])
    assert any("Kapitel 2:" in z and "übersprungen" in z.lower() for z in status2["log"]) \
        or any("Kapitel 2: bereits vollständig geprüft" in z for z in status2["log"])
    assert not any("Kapitel 1, Durchlauf" in z for z in status2["log"])
    assert not any("Kapitel 2, Durchlauf" in z for z in status2["log"])
    assert any("Kapitel 3, Durchlauf 1" in z for z in status2["log"])


def test_automatik_start_verweigert_zweiten_gleichzeitigen_lauf(client, projekt_mit_kapitelplan, monkeypatch):
    # Simuliert einen bereits laufenden Job, ohne tatsaechlich einen zu
    # starten (der echte Lauf ist in Tests synchron/blockierend ueber
    # BackgroundTasks und waere hier schon fertig, bevor der zweite Aufruf
    # passiert - der Zustand wird deshalb direkt in der Statusdatei gesetzt).
    from app.core import automatik
    from app.services import projekt_pfad

    settings = app.dependency_overrides[get_settings]()
    projekt_root = projekt_pfad(settings, "daniel", projekt_mit_kapitelplan)
    status = automatik.status_lesen(projekt_root)
    status["laeuft"] = True
    automatik.status_schreiben(projekt_root, status)

    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={})
    assert r.status_code == 409


def test_automatik_start_haengt_verlauf_eintrag_an(client, projekt_mit_kapitelplan):
    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 1})
    assert r.status_code == 200

    verlauf = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/verlauf").json()
    assert len(verlauf) == 1
    assert verlauf[0]["status"] == "abgeschlossen"
    assert verlauf[0]["fortgesetzt"] is False
    assert verlauf[0]["dauer_sekunden"] >= 0


def test_automatik_fortsetzen_ueberspringt_bereits_geprueftes_kapitel(client, projekt_mit_kapitelplan, monkeypatch):
    """Reproduziert die Zwangstrennungs-Situation, die zu diesem Feature
    fuehrte: Kapitel 2 scheitert PERSISTENT (auch alle Retries, siehe
    AUTOMATIK_RETRY_VERSUCHE) im ERSTEN Pruef-Durchlauf der Phase 2
    (simulierter Verbindungsabbruch) - der Aufruf davor (waehrend Phase 1,
    direkt nach dem Schreiben von Kapitel 2, siehe _kapitel_schreiben_kern)
    laeuft absichtlich noch durch, damit beide Kapiteldateien wie im echten
    Vorfall bereits vollstaendig auf der Platte liegen, wenn der Fehler
    passiert. Ein Fortsetzen-Lauf darf Kapitel 1 NICHT erneut pruefen,
    sondern muss direkt bei Kapitel 2 weitermachen."""
    # Retry-Wartezeit auf 0 fuer den Test (sonst wuerde ein Fehlschlag echte
    # 5/10/15 Minuten Wartezeit ausloesen, siehe _automatik_mit_retry).
    monkeypatch.setattr(pipeline, "AUTOMATIK_RETRY_WARTEZEIT_SEK", 0)

    urspruengliche_pruefung = pipeline._pruefe_kapitel
    aufrufe: list[int] = []
    # Scheitert ab dem ZWEITEN Aufruf fuer Kapitel 2 (also ab Phase 2) und
    # bleibt es fuer den ganzen ersten Lauf inkl. aller Retries - bis der
    # Fortsetzen-Lauf die Verbindung "repariert".
    zustand = {"scheitert": True}

    async def _pruefung_die_bei_kapitel_2_ab_phase_2_scheitert(settings_, projekt, base_url, n, kapiteltext, zusatzhinweis=""):
        aufrufe.append(n)
        if n == 2 and zustand["scheitert"] and aufrufe.count(2) >= 2:
            raise pipeline.OllamaFehler("Simulierter Verbindungsabbruch")
        return await urspruengliche_pruefung(settings_, projekt, base_url, n, kapiteltext, zusatzhinweis)

    monkeypatch.setattr(pipeline, "_pruefe_kapitel", _pruefung_die_bei_kapitel_2_ab_phase_2_scheitert)

    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 1})
    assert r.status_code == 200
    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["fehler"] is not None
    assert status["phase"] == "pruefen"
    assert status["aktuelles_kapitel"] == 2
    assert status["aktueller_durchlauf"] == 1
    assert status["fortsetzbar"] is True
    assert status["fehler_schritt"] == {
        "kapitel": 2, "phase": "pruefen", "durchlauf": 1, "fehler_nummer": "OllamaFehler",
    }
    # Phase 1 (Schreiben inkl. eingebauter Erstpruefung) fuer beide Kapitel,
    # dann Phase 2: Kapitel 1 Durchlauf 1 (ok), Kapitel 2 Durchlauf 1 - erster
    # Versuch plus AUTOMATIK_RETRY_VERSUCHE weitere, alle scheitern.
    assert aufrufe == [1, 2, 1] + [2] * (pipeline.AUTOMATIK_RETRY_VERSUCHE + 1)
    r1 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/kapitel/1")
    r2 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/kapitel/2")
    assert r1.status_code == 200 and r2.status_code == 200

    aufrufe.clear()
    zustand["scheitert"] = False  # "Server ist wieder erreichbar" fuer den Fortsetzen-Lauf.
    r2 = client.post(
        f"/api/projects/{projekt_mit_kapitelplan}/automatik/start",
        json={"max_durchlaeufe": 1, "fortsetzen": True},
    )
    assert r2.status_code == 200
    status2 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status2["abgeschlossen"] is True
    assert status2["fehler"] is None
    assert status2["fortsetzbar"] is False
    assert status2["fehler_schritt"] is None
    # Beim Fortsetzen kommt nur EIN weiterer Aufruf fuer Kapitel 2 dazu -
    # weder Kapitel 1 noch ein weiterer Schreib-Durchgang wird wiederholt.
    assert aufrufe == [2]

    verlauf = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/verlauf").json()
    assert [e["status"] for e in verlauf] == ["fehler", "abgeschlossen"]
    assert verlauf[1]["fortgesetzt"] is True


def test_automatik_wiederholt_bei_serverfehler_und_gibt_dann_auf(client, projekt_mit_kapitelplan, monkeypatch):
    """Kernverhalten des Vorfalls vom 2026-08-02 (stundenlange 502-
    Aussetzer, siehe Bedienungsanleitung): ein Ollama-Fehler beim Schreiben
    eines Kapitels darf nicht sofort zum Abbruch fuehren, sondern erst nach
    AUTOMATIK_RETRY_VERSUCHE weiteren, erfolglosen Versuchen. Erholt sich
    die Verbindung rechtzeitig (hier: beim letzten erlaubten Versuch),
    laeuft der Automatikmodus normal weiter, ohne dass status["fehler"]
    jemals gesetzt wird."""
    monkeypatch.setattr(pipeline, "AUTOMATIK_RETRY_WARTEZEIT_SEK", 0)

    urspruenglicher_kern = pipeline._kapitel_schreiben_kern
    versuche_kapitel_1 = {"n": 0}

    async def _kern_der_bei_kapitel_1_erst_beim_letzten_versuch_klappt(
        settings_, projekt_root_, base_url, n, zusatzhinweis, ssh_ziel_id, on_event,
    ):
        if n == 1:
            versuche_kapitel_1["n"] += 1
            if versuche_kapitel_1["n"] <= pipeline.AUTOMATIK_RETRY_VERSUCHE:
                raise pipeline.OllamaFehler("Ollama nicht erreichbar unter http://127.0.0.1:18321: HTTP 502")
        return await urspruenglicher_kern(settings_, projekt_root_, base_url, n, zusatzhinweis, ssh_ziel_id, on_event)

    monkeypatch.setattr(pipeline, "_kapitel_schreiben_kern", _kern_der_bei_kapitel_1_erst_beim_letzten_versuch_klappt)

    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 1})
    assert r.status_code == 200

    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["fehler"] is None
    assert status["abgeschlossen"] is True
    assert versuche_kapitel_1["n"] == pipeline.AUTOMATIK_RETRY_VERSUCHE + 1
    # Ein Fehler-Log pro gescheitertem Versuch, plus eine Erfolgsmeldung fuer
    # die Wiederholung.
    fehler_zeilen = [z for z in status["log"] if z.startswith("Fehler bei Schreiben von Kapitel 1")]
    assert len(fehler_zeilen) == pipeline.AUTOMATIK_RETRY_VERSUCHE
    assert any("Wiederholung erfolgreich" in z for z in status["log"])


def test_automatik_stop_waehrend_durchlauf_wird_nicht_verloren(client, projekt_mit_kapitelplan, monkeypatch):
    """Regression: ein Stop-Klick WAEHREND eines laufenden Pruef-Durchlaufs
    (nicht nur zwischen zwei Kapiteln) darf nicht durch den naechsten
    status_schreiben()-Aufruf mit dem veralteten In-Memory-Wert von
    "stop_angefordert" wieder ueberschrieben werden - sonst wuerde ein
    mitten in Kapitel 1 geklickter Stop stillschweigend ignoriert und die
    Automatik wuerde bis zum Ende durchlaufen."""
    from app.core import automatik
    from app.services import projekt_pfad

    settings = app.dependency_overrides[get_settings]()
    projekt_root = projekt_pfad(settings, "daniel", projekt_mit_kapitelplan)

    aufrufe: list[int] = []

    async def _fake_pruefung(settings_, projekt, base_url, n, kapiteltext, zusatzhinweis=""):
        # Bewusst KEIN echter Aufruf/Dateischreiben (pd.schreib sichert eine
        # vorhandene Fassung ueber einen Sekunden-genauen Zeitstempel als
        # .bak - bei mehreren Aufrufen fuer dasselbe Kapitel INNERHALB
        # derselben Sekunde, wie hier durch die gemockten, verzoegerungsfreien
        # LLM-Aufrufe moeglich, wuerde das zu einem echten, aber fuer diesen
        # Test irrelevanten FileExistsError-Kollisionsrisiko fuehren).
        aufrufe.append(n)
        if n == 1 and aufrufe.count(1) == 2:
            status = automatik.status_lesen(projekt_root)
            status["stop_angefordert"] = True
            automatik.status_schreiben(projekt_root, status)
        return pipeline.BefundeAntwort(kapitel=n, erzeugt_am="x", jahr=None, befunde=[], quelltext_sha256=None)

    monkeypatch.setattr(pipeline, "_pruefe_kapitel", _fake_pruefung)
    # Erzwingt mehrere Durchlaeufe (sonst wuerde die Schleife nach Durchlauf 1
    # schon wegen "0 Korrekturen angewendet" von selbst enden, ohne dass der
    # Stop ueberhaupt noetig waere, um den Fehler zu zeigen).
    monkeypatch.setattr(
        automatik, "befunde_anwenden",
        lambda text, befunde: (text, [{"art": "angewendet", "grund": None, "fundstelle": "x", "vorschlag": "y"}]),
    )

    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 5})
    assert r.status_code == 200

    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["abgeschlossen"] is False
    assert any("Gestoppt" in zeile and "Durchlauf 2" in zeile for zeile in status["log"])
    # Phase 1 schreibt zuerst BEIDE Kapitel (Aufrufe fuer 1 und 2), danach
    # beginnt Phase 2 bei Kapitel 1: Durchlauf 1 laeuft noch durch, Durchlauf
    # 2 wird durch den Stop verhindert - Kapitel 2s Pruef-Phase wird gar
    # nicht erst erreicht.
    assert aufrufe == [1, 2, 1]


def test_automatik_stop_setzt_flag_und_bricht_vor_naechstem_kapitel_ab(client, projekt_mit_kapitelplan, monkeypatch):
    """_automatik_lauf() setzt "stop_angefordert" beim Start selbst auf
    False zurueck (frischer Lauf) - ein vorab gesetztes Flag wuerde also
    sofort ueberschrieben. Realistischer Test deshalb: das Flag wird ALS
    SEITENEFFEKT nach dem Schreiben von Kapitel 1 gesetzt (simuliert einen
    User-Klick auf "Stoppen" waehrend Kapitel 1 lief) - die Schleife muss
    das vor Kapitel 2 bemerken und sauber abbrechen, Kapitel 1 bleibt aber
    gespeichert."""
    from app.core import automatik
    from app.services import projekt_pfad

    settings = app.dependency_overrides[get_settings]()
    projekt_root = projekt_pfad(settings, "daniel", projekt_mit_kapitelplan)

    urspruenglicher_kern = pipeline._kapitel_schreiben_kern
    aufrufe = {"n": 0}

    async def _kern_der_nach_erstem_kapitel_stoppt(settings_, projekt_root_, base_url, n, zusatzhinweis, ssh_ziel_id, on_event):
        ergebnis = await urspruenglicher_kern(settings_, projekt_root_, base_url, n, zusatzhinweis, ssh_ziel_id, on_event)
        aufrufe["n"] += 1
        if aufrufe["n"] == 1:
            status = automatik.status_lesen(projekt_root_)
            status["stop_angefordert"] = True
            automatik.status_schreiben(projekt_root_, status)
        return ergebnis

    monkeypatch.setattr(pipeline, "_kapitel_schreiben_kern", _kern_der_nach_erstem_kapitel_stoppt)

    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={})
    assert r.status_code == 200

    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["abgeschlossen"] is False
    assert status["laeuft"] is False
    assert any("Gestoppt" in zeile and "Kapitel 2" in zeile for zeile in status["log"])
    # Kapitel 1 wurde noch geschrieben, Kapitel 2 nicht mehr.
    r1 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/kapitel/1")
    r2 = client.get(f"/api/projects/{projekt_mit_kapitelplan}/kapitel/2")
    assert r1.status_code == 200 and r1.text.strip()
    assert r2.status_code == 404


def test_automatik_haelt_nach_checkpoint_bei_ungeloesten_funden_an(client, monkeypatch):
    """Vorfall "Das-Echo-der-Verpflichtung-Ein-Geheimnis-in-Winterbottom-
    Hall" (2026-08-10): Der Automatikmodus schrieb unbeaufsichtigt alle 6
    Kapitel durch, obwohl schon nach Kapitel 3 ein Grossteil der Pruefer-
    Funde uebersprungen wurde (u.a. ein echter Kontinuitaetsbruch). Ab
    AUTOMATIK_CHECKPOINT_INTERVALL (3) muss der Lauf anhalten, wenn das
    Protokoll ungeloeste ("uebersprungen") Funde enthaelt, statt blind mit
    Kapitel 4 weiterzumachen."""
    from app.schemas import Befund, BefundBeschreibung, BefundeAntwort

    r = client.post("/api/projects", json={"titel": "Checkpointtest", "epoche": "Regency"})
    ordner = r.json()["ordner"]
    geruest = (
        "# STORY-GERUEST\n\n## Rahmen\nJahr: 1815\n\n"
        "## Kapitelplan\n"
        "Kapitel 1: Ein Anfang. 5 Wörter.\n"
        "Kapitel 2: Weiter. 5 Wörter.\n"
        "Kapitel 3: Noch mehr. 5 Wörter.\n"
        "Kapitel 4: Ein Ende. 5 Wörter.\n"
    )
    client.put(f"/api/projects/{ordner}/geruest", json={"inhalt": geruest})

    async def _pruefung_mit_ungeloestem_fund(settings_, projekt, base_url, n, kapiteltext, zusatzhinweis=""):
        befund = Befund(
            id="b1", kategorien=["kontinuitaet"], fundstelle="irrelevant",
            beschreibungen=[BefundBeschreibung(quelle="kontinuitaet", text="Testbefund")],
            sicherheit=None, vorschlag=None, konflikt=False, gefunden=False,
            start=None, end=None,
        )
        return BefundeAntwort(kapitel=n, erzeugt_am="2026-01-01 10:00", jahr="1815", befunde=[befund])

    monkeypatch.setattr(pipeline, "_pruefe_kapitel", _pruefung_mit_ungeloestem_fund)

    r = client.post(f"/api/projects/{ordner}/automatik/start", json={"max_durchlaeufe": 1})
    assert r.status_code == 200
    status = client.get(f"/api/projects/{ordner}/automatik/status").json()

    assert status["abgeschlossen"] is False
    assert status["laeuft"] is False
    assert status["fehler"] is None
    assert status["fortsetzbar"] is True
    assert status["phase"] == "pruefen"
    assert status["aktuelles_kapitel"] == 4
    assert any("Angehalten nach Kapitel 3" in zeile for zeile in status["log"])
    # Kapitel 4 wurde in Phase 1 zwar schon geschrieben, aber noch nicht
    # geprueft - der "uebersprungen"-Protokolleintrag existiert nur fuer 1-3.
    kapitel_mit_befund = {e["kapitel"] for e in status["protokoll"] if e["art"] == "uebersprungen"}
    assert kapitel_mit_befund == {1, 2, 3}

    r4 = client.get(f"/api/projects/{ordner}/kapitel/4")
    assert r4.status_code == 200 and r4.text.strip()

    # "Fortsetzen" fuehrt den Lauf zu Ende, OHNE Kapitel 1-3 erneut zu pruefen.
    aufrufe: list[int] = []
    urspruengliche_fake = pipeline._pruefe_kapitel

    async def _zaehle_aufrufe(settings_, projekt, base_url, n, kapiteltext, zusatzhinweis=""):
        aufrufe.append(n)
        return await urspruengliche_fake(settings_, projekt, base_url, n, kapiteltext, zusatzhinweis)

    monkeypatch.setattr(pipeline, "_pruefe_kapitel", _zaehle_aufrufe)
    r2 = client.post(f"/api/projects/{ordner}/automatik/start", json={"max_durchlaeufe": 1, "fortsetzen": True})
    assert r2.status_code == 200
    status2 = client.get(f"/api/projects/{ordner}/automatik/status").json()
    assert status2["abgeschlossen"] is True
    assert aufrufe == [4]


def test_automatik_bestaetigt_alles_ueberspringt_checkpoint(client, monkeypatch):
    """Button "Bestätige alles auf dem Weg" (automatisch_bestaetigen=True):
    derselbe Aufbau wie test_automatik_haelt_nach_checkpoint_bei_ungeloesten_
    funden_an oben, aber der Lauf soll trotz ungeloester Funde NICHT am
    Checkpoint nach Kapitel 3 anhalten, sondern in einem einzigen Aufruf bis
    Kapitel 4 durchlaufen - die uebersprungenen Funde landen trotzdem wie
    gewohnt im Protokoll."""
    from app.schemas import Befund, BefundBeschreibung, BefundeAntwort

    r = client.post("/api/projects", json={"titel": "Checkpointtest Bestaetigt", "epoche": "Regency"})
    ordner = r.json()["ordner"]
    geruest = (
        "# STORY-GERUEST\n\n## Rahmen\nJahr: 1815\n\n"
        "## Kapitelplan\n"
        "Kapitel 1: Ein Anfang. 5 Wörter.\n"
        "Kapitel 2: Weiter. 5 Wörter.\n"
        "Kapitel 3: Noch mehr. 5 Wörter.\n"
        "Kapitel 4: Ein Ende. 5 Wörter.\n"
    )
    client.put(f"/api/projects/{ordner}/geruest", json={"inhalt": geruest})

    async def _pruefung_mit_ungeloestem_fund(settings_, projekt, base_url, n, kapiteltext, zusatzhinweis=""):
        befund = Befund(
            id="b1", kategorien=["kontinuitaet"], fundstelle="irrelevant",
            beschreibungen=[BefundBeschreibung(quelle="kontinuitaet", text="Testbefund")],
            sicherheit=None, vorschlag=None, konflikt=False, gefunden=False,
            start=None, end=None,
        )
        return BefundeAntwort(kapitel=n, erzeugt_am="2026-01-01 10:00", jahr="1815", befunde=[befund])

    monkeypatch.setattr(pipeline, "_pruefe_kapitel", _pruefung_mit_ungeloestem_fund)

    r = client.post(
        f"/api/projects/{ordner}/automatik/start",
        json={"max_durchlaeufe": 1, "automatisch_bestaetigen": True},
    )
    assert r.status_code == 200
    status = client.get(f"/api/projects/{ordner}/automatik/status").json()

    assert status["abgeschlossen"] is True
    assert status["laeuft"] is False
    assert status["fehler"] is None
    assert not any("Angehalten nach Kapitel" in zeile for zeile in status["log"])
    assert any("ohne Zwischenstopp fortgesetzt" in zeile for zeile in status["log"])
    kapitel_mit_befund = {e["kapitel"] for e in status["protokoll"] if e["art"] == "uebersprungen"}
    assert kapitel_mit_befund == {1, 2, 3, 4}


def test_automatik_resten_bestaetigen_aendert_projektlisten_badge(client, projekt_mit_kapitelplan):
    """Nachdem die im Protokoll verbliebenen Reste (uebersprungene Funde)
    ueber den neuen Endpunkt quittiert wurden, soll die Projektliste nicht
    mehr "abgeschlossen_mit_resten" zeigen, obwohl das Protokoll selbst
    unveraendert bleibt (siehe app/core/automatik.py:reste_vorhanden)."""
    from app.core import automatik
    from app.services import projekt_pfad

    settings = app.dependency_overrides[get_settings]()
    projekt_root = projekt_pfad(settings, "daniel", projekt_mit_kapitelplan)
    status = automatik.status_lesen(projekt_root)
    status.update({
        "gestartet_am": "2026-01-01 10:00", "laeuft": False, "abgeschlossen": True, "fehler": None,
        "protokoll": [{"art": "uebersprungen", "grund": "konflikt"}],
    })
    automatik.status_schreiben(projekt_root, status)

    def zustand_in_projektliste() -> str | None:
        projekte = client.get("/api/projects").json()
        projekt = next(p for p in projekte if p["ordner"] == projekt_mit_kapitelplan)
        return projekt["automatik_zustand"]

    assert zustand_in_projektliste() == "abgeschlossen_mit_resten"
    vorher = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert vorher["resten_bestaetigt"] is False

    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/resten-bestaetigen")
    assert r.status_code == 200
    assert r.json()["resten_bestaetigt"] is True

    nachher = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert nachher["resten_bestaetigt"] is True
    assert zustand_in_projektliste() == "abgeschlossen_sauber"


def test_automatik_resten_bestaetigen_waehrend_lauf_liefert_409(client, projekt_mit_kapitelplan):
    from app.core import automatik
    from app.services import projekt_pfad

    settings = app.dependency_overrides[get_settings]()
    projekt_root = projekt_pfad(settings, "daniel", projekt_mit_kapitelplan)
    status = automatik.status_lesen(projekt_root)
    status["laeuft"] = True
    automatik.status_schreiben(projekt_root, status)

    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/resten-bestaetigen")
    assert r.status_code == 409


# --- "Weitere Kapitel schreiben" (inkrementelles Erweitern) ---------------

def _projekt_mit_drei_kapiteln(client):
    from app.services import projekt_pfad
    settings = app.dependency_overrides[get_settings]()
    r = client.post("/api/projects", json={"titel": "Inkrementell", "epoche": "Regency"})
    ordner = r.json()["ordner"]
    geruest = (
        "# STORY-GERUEST\n\n## Rahmen\nJahr: 1815\n\n"
        "## Kapitelplan\n"
        "Kapitel 1: Anfang. 5 Wörter.\n"
        "Kapitel 2: Mitte. 5 Wörter.\n"
        "Kapitel 3: Schluss. 5 Wörter.\n"
    )
    client.put(f"/api/projects/{ordner}/geruest", json={"inhalt": geruest})
    return ordner, projekt_pfad(settings, "daniel", ordner) / "projekt"


def test_automatik_nur_neue_kapitel_laesst_fertige_kapitel_unangetastet(client, monkeypatch):
    ordner, projekt = _projekt_mit_drei_kapiteln(client)
    kap1, kap2 = projekt / "kapitel_01.md", projekt / "kapitel_02.md"
    kap1.write_text("# Kapitel 1\n\nDer fertige, unantastbare Text von Kapitel eins.", encoding="utf-8")
    kap2.write_text("# Kapitel 2\n\nDer fertige, unantastbare Text von Kapitel zwei.", encoding="utf-8")
    (projekt / "stand_01.md").write_text("Stand nach Kapitel 1.", encoding="utf-8")
    (projekt / "stand_02.md").write_text("Stand nach Kapitel 2.", encoding="utf-8")
    vorher1, vorher2 = kap1.read_text(encoding="utf-8"), kap2.read_text(encoding="utf-8")

    geprueft: list[int] = []
    urspruenglich = pipeline._pruefe_kapitel

    async def _spy(settings_, p, base_url, n, kapiteltext, zusatzhinweis=""):
        geprueft.append(n)
        return await urspruenglich(settings_, p, base_url, n, kapiteltext, zusatzhinweis)

    monkeypatch.setattr(pipeline, "_pruefe_kapitel", _spy)

    r = client.post(
        f"/api/projects/{ordner}/automatik/start",
        json={"max_durchlaeufe": 1, "nur_neue_kapitel": True},
    )
    assert r.status_code == 200

    status = client.get(f"/api/projects/{ordner}/automatik/status").json()
    assert status["abgeschlossen"] is True
    assert status["fehler"] is None
    # Weder Phase 1 (Erstpruefung im Schreib-Kern) noch Phase 2 fassen Kapitel
    # 1 oder 2 an - nur das neue Kapitel 3.
    assert set(geprueft) == {3}
    assert kap1.read_text(encoding="utf-8") == vorher1
    assert kap2.read_text(encoding="utf-8") == vorher2
    assert (projekt / "kapitel_03.md").exists()
    assert any("Kapitel 1–2 werden nicht erneut geprüft" in z for z in status["log"])


def test_automatik_nur_neue_kapitel_ohne_luecke_meldet_nichts_zu_tun(client):
    ordner, projekt = _projekt_mit_drei_kapiteln(client)
    for i in (1, 2, 3):
        (projekt / f"kapitel_0{i}.md").write_text(f"# Kapitel {i}\n\nText.", encoding="utf-8")

    r = client.post(
        f"/api/projects/{ordner}/automatik/start",
        json={"max_durchlaeufe": 1, "nur_neue_kapitel": True},
    )
    assert r.status_code == 200
    status = client.get(f"/api/projects/{ordner}/automatik/status").json()
    assert status["abgeschlossen"] is True
    assert any("bereits geschrieben" in z for z in status["log"])


def test_automatik_fortsetzen_vorschau_zeigt_anknuepfpunkt(client):
    ordner, projekt = _projekt_mit_drei_kapiteln(client)
    (projekt / "kapitel_01.md").write_text("K1", encoding="utf-8")
    (projekt / "kapitel_02.md").write_text("K2", encoding="utf-8")
    (projekt / "stand_02.md").write_text("Zwei Menschen, ein Versprechen, offener Ausgang.", encoding="utf-8")

    v = client.get(f"/api/projects/{ordner}/automatik/fortsetzen-vorschau").json()
    assert v["geplant_bis"] == 3
    assert v["geschrieben"] == [1, 2]
    assert v["naechstes_kapitel"] == 3
    assert v["zu_schreiben"] == [3]
    assert v["anknuepfpunkt"]["kapitel"] == 2
    assert v["anknuepfpunkt"]["stand_vorhanden"] is True
    assert "Versprechen" in v["anknuepfpunkt"]["stand_text"]
    assert v["anknuepfpunkt"]["stand_veraltet"] is False


def test_automatik_fortsetzen_vorschau_meldet_fehlenden_stand(client):
    ordner, projekt = _projekt_mit_drei_kapiteln(client)
    (projekt / "kapitel_01.md").write_text("K1", encoding="utf-8")
    (projekt / "kapitel_02.md").write_text("K2", encoding="utf-8")

    v = client.get(f"/api/projects/{ordner}/automatik/fortsetzen-vorschau").json()
    assert v["naechstes_kapitel"] == 3
    assert v["anknuepfpunkt"]["stand_vorhanden"] is False
    assert v["anknuepfpunkt"]["stand_text"] is None


def test_automatik_fortsetzen_vorschau_meldet_veralteten_stand(client):
    import os
    import time as _time

    ordner, projekt = _projekt_mit_drei_kapiteln(client)
    (projekt / "kapitel_01.md").write_text("K1", encoding="utf-8")
    (projekt / "kapitel_02.md").write_text("K2 - inzwischen ueberarbeitet", encoding="utf-8")
    (projekt / "stand_02.md").write_text("alte Zusammenfassung", encoding="utf-8")
    spaeter = _time.time() + 30
    os.utime(projekt / "kapitel_02.md", (spaeter, spaeter))

    v = client.get(f"/api/projects/{ordner}/automatik/fortsetzen-vorschau").json()
    assert v["anknuepfpunkt"]["stand_vorhanden"] is True
    assert v["anknuepfpunkt"]["stand_veraltet"] is True


def test_automatik_fortsetzen_vorschau_alles_geschrieben(client):
    ordner, projekt = _projekt_mit_drei_kapiteln(client)
    for i in (1, 2, 3):
        (projekt / f"kapitel_0{i}.md").write_text(f"K{i}", encoding="utf-8")

    v = client.get(f"/api/projects/{ordner}/automatik/fortsetzen-vorschau").json()
    assert v["naechstes_kapitel"] is None
    assert v["zu_schreiben"] == []
    assert v["anknuepfpunkt"] is None


def test_kapitel_befunde_neu_verankern_repositioniert_offene_funde(tmp_path):
    """Live-Fund 2026-09-02 ("Das-Recht-des-Samurais"): ein NICHT angewendeter
    (uebersprungener) Fund, der im Text HINTER einem angewendeten Fund liegt,
    verschiebt sich durchs Splicen des angewendeten Funds - ohne Neuveranke-
    rung zeigt die gespeicherte befunde_NN.json weiter auf die alte (jetzt
    falsche) Stelle, der Frontend-Anker-Check haelt den Fund faelschlich fuer
    "verwaist" und blendet ihn aus "Prüfen & Anwenden" aus, obwohl er
    inhaltlich noch offen ist."""
    import hashlib
    import json
    from app.core import automatik, projekt_dateien as pd
    from app.schemas import Befund, BefundeAntwort

    projekt = tmp_path / "projekt"
    projekt.mkdir()
    text_vorher = "Er ging zu Fuss durch den Wald und traf einen unsicheren Freund."
    fundstelle_offen = "unsicheren Freund"
    befund_angewendet = Befund(
        id="b1", kategorien=["lektor"], fundstelle="Fuss",
        beschreibungen=[], sicherheit="hoch", vorschlag="Fuß",
        konflikt=False, konflikt_vorschlaege=None, gefunden=True,
        start=text_vorher.index("Fuss"), end=text_vorher.index("Fuss") + len("Fuss"),
    )
    befund_offen = Befund(
        id="b2", kategorien=["lektor"], fundstelle=fundstelle_offen,
        beschreibungen=[], sicherheit="niedrig", vorschlag=None,
        konflikt=False, konflikt_vorschlaege=None, gefunden=True,
        start=text_vorher.index(fundstelle_offen),
        end=text_vorher.index(fundstelle_offen) + len(fundstelle_offen),
    )
    antwort = BefundeAntwort(
        kapitel=1, erzeugt_am="2026-09-02 10:00", jahr="1815",
        befunde=[befund_angewendet, befund_offen],
        quelltext_sha256="irrelevant-fuer-diesen-test",
    )
    befunde_dicts = [b.model_dump() for b in antwort.befunde]
    korrigiert, protokoll_eintraege = automatik.befunde_anwenden(text_vorher, befunde_dicts)
    assert korrigiert != text_vorher
    # "Fuss" (4 Zeichen) wird zu "Fuß" (3 Zeichen) - alles danach verschiebt
    # sich um 1 Zeichen nach vorne, inkl. der offenen Fundstelle.
    urspruengliche_position_veraltet = korrigiert[befund_offen.start:befund_offen.end] != fundstelle_offen
    assert urspruengliche_position_veraltet

    pipeline._kapitel_befunde_neu_verankern(projekt, 1, antwort, protokoll_eintraege, korrigiert)

    gespeichert = json.loads(pd.befunde_datei(projekt, 1).read_text(encoding="utf-8"))
    assert len(gespeichert["befunde"]) == 1
    offen = gespeichert["befunde"][0]
    assert offen["id"] == "b2"
    assert offen["gefunden"] is True
    assert korrigiert[offen["start"]:offen["end"]] == fundstelle_offen
    assert offen["start"] == befund_offen.start - 1
    assert gespeichert["quelltext_sha256"] == hashlib.sha256(korrigiert.encode("utf-8")).hexdigest()


# --- Feature "KI- und Speicherkontrolle" -----------------------------------
# Das Fragen + Herunterfahren macht das Frontend VOR dem Start; das Backend
# vermerkt nur die schon gestoppten Container fuer das "wieder hochfahren?"-
# Angebot nach dem Lauf.

def test_automatik_uebernimmt_vom_frontend_gestoppte_container_in_den_status(
    client, projekt_mit_kapitelplan,
):
    r = client.post(
        f"/api/projects/{projekt_mit_kapitelplan}/automatik/start",
        json={"max_durchlaeufe": 1, "speicherkontrolle_gestoppt": ["sd-server", "sd-server-pony"]},
    )
    assert r.status_code == 200
    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["abgeschlossen"] is True
    assert sorted(status["speicherkontrolle_gestoppt"]) == ["sd-server", "sd-server-pony"]
    assert any("Speicherkontrolle" in z for z in status["log"])


def test_automatik_ohne_angabe_hat_leere_gestoppt_liste(client, projekt_mit_kapitelplan):
    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/start", json={"max_durchlaeufe": 1})
    assert r.status_code == 200
    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["speicherkontrolle_gestoppt"] == []


def test_lektor_laeuft_pro_abschnitt_und_nachlauf_ohne_inhaltspruefer(client, projekt_mit_kapitelplan, monkeypatch):
    """Der Lektor bekommt wie der Satzbau-Pruefer mehrere Abschnitts-Aufrufe
    statt eines Aufrufs fuer das ganze Kapitel; im Nachlauf (nur_lektorat)
    laufen nur Lektor-Aufrufe und es wird keine befunde_NN.json geschrieben."""
    settings = app.dependency_overrides[get_settings]()
    projekt = projekt_pfad(settings, "daniel", projekt_mit_kapitelplan) / "projekt"
    aufrufe: list[str] = []

    async def _spy(settings_, base_url, rolle, system, user, format=None):
        aufrufe.append(rolle)
        return '{"befunde": []}', {}

    monkeypatch.setattr(pipeline, "_sammle_stream", _spy)
    absatz = "Ein ganz normaler Absatz mit genug Text. " * 20
    text = "\n\n".join([absatz] * 6)

    asyncio.run(pipeline._pruefe_kapitel(settings, projekt, "http://x", 1, text, nur_lektorat=True))
    assert aufrufe and set(aufrufe) == {"lektor"} and len(aufrufe) > 1
    assert not pd.befunde_datei(projekt, 1).exists()

    aufrufe.clear()
    asyncio.run(pipeline._pruefe_kapitel(settings, projekt, "http://x", 1, text))
    assert aufrufe.count("lektor") > 1
    assert "anachronismus" in aufrufe and "kontinuitaet" in aufrufe
    assert "satzbau" not in aufrufe


# --- Optionen "Sound bei Fertigstellung" / "Danach PC herunterfahren" -------

def _shutdown_spy(monkeypatch, moeglich=True):
    aufrufe: list[str] = []
    monkeypatch.setattr(pipeline.herunterfahren, "moeglich", lambda: moeglich)
    monkeypatch.setattr(pipeline.herunterfahren, "planen", lambda sekunden=60: aufrufe.append(f"planen {sekunden}"))
    monkeypatch.setattr(pipeline.herunterfahren, "abbrechen", lambda: aufrufe.append("abbrechen"))
    return aufrufe


def test_automatik_sound_option_landet_im_status(client, projekt_mit_kapitelplan):
    r = client.post(
        f"/api/projects/{projekt_mit_kapitelplan}/automatik/start",
        json={"max_durchlaeufe": 1, "nach_fertig_sound": True},
    )
    assert r.status_code == 200
    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["abgeschlossen"] is True
    assert status["nach_fertig_sound"] is True
    assert status["nach_fertig_herunterfahren"] is False
    assert status["herunterfahren_geplant_bis"] is None


def test_automatik_herunterfahren_wird_nach_abgeschlossenem_lauf_geplant(
    client, projekt_mit_kapitelplan, monkeypatch,
):
    aufrufe = _shutdown_spy(monkeypatch)
    r = client.post(
        f"/api/projects/{projekt_mit_kapitelplan}/automatik/start",
        json={"max_durchlaeufe": 1, "nach_fertig_herunterfahren": True},
    )
    assert r.status_code == 200
    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert aufrufe == ["planen 60"]
    assert status["herunterfahren_geplant_bis"] is not None
    assert status["herunterfahren_moeglich"] is True
    assert any("fährt in 60 Sekunden herunter" in z for z in status["log"])


def test_automatik_herunterfahren_abgelehnt_wenn_nicht_moeglich(client, projekt_mit_kapitelplan, monkeypatch):
    aufrufe = _shutdown_spy(monkeypatch, moeglich=False)
    r = client.post(
        f"/api/projects/{projekt_mit_kapitelplan}/automatik/start",
        json={"max_durchlaeufe": 1, "nach_fertig_herunterfahren": True},
    )
    assert r.status_code == 400
    assert aufrufe == []


def test_automatik_herunterfahren_nicht_bei_fehler_oder_stopp(client, projekt_mit_kapitelplan, monkeypatch):
    aufrufe = _shutdown_spy(monkeypatch)

    async def _kaputt(*args, **kwargs):
        raise RuntimeError("kaputt")
        yield  # pragma: no cover

    monkeypatch.setattr(pipeline, "chat_stream", _kaputt)
    monkeypatch.setattr(pipeline, "AUTOMATIK_RETRY_VERSUCHE", 0)
    r = client.post(
        f"/api/projects/{projekt_mit_kapitelplan}/automatik/start",
        json={"max_durchlaeufe": 1, "nach_fertig_herunterfahren": True},
    )
    assert r.status_code == 200
    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["abgeschlossen"] is False
    assert status["fehler"]
    assert aufrufe == []


def test_automatik_herunterfahren_nicht_wenn_anderes_projekt_laeuft(client, projekt_mit_kapitelplan, monkeypatch):
    aufrufe = _shutdown_spy(monkeypatch)
    settings = app.dependency_overrides[get_settings]()
    fremd = settings.projects_dir / "daniel" / "Fremd" / "projekt"
    fremd.mkdir(parents=True)
    (fremd / "automatik_status.json").write_text('{"laeuft": true}', encoding="utf-8")

    client.post(
        f"/api/projects/{projekt_mit_kapitelplan}/automatik/start",
        json={"max_durchlaeufe": 1, "nach_fertig_herunterfahren": True},
    )
    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["abgeschlossen"] is True
    assert aufrufe == []
    assert status["herunterfahren_geplant_bis"] is None
    assert any("läuft noch ein Automatikmodus" in z for z in status["log"])


def test_automatik_herunterfahren_abbrechen(client, projekt_mit_kapitelplan, monkeypatch):
    aufrufe = _shutdown_spy(monkeypatch)
    client.post(
        f"/api/projects/{projekt_mit_kapitelplan}/automatik/start",
        json={"max_durchlaeufe": 1, "nach_fertig_herunterfahren": True},
    )
    r = client.post(f"/api/projects/{projekt_mit_kapitelplan}/automatik/herunterfahren-abbrechen")
    assert r.status_code == 200
    assert aufrufe == ["planen 60", "abbrechen"]
    status = client.get(f"/api/projects/{projekt_mit_kapitelplan}/automatik/status").json()
    assert status["herunterfahren_geplant_bis"] is None
    assert status["nach_fertig_herunterfahren"] is False
