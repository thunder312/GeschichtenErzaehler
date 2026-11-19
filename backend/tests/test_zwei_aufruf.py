"""Zwei-Aufruf-Schreiben: Teilen des Kapitelblocks und Ablauf im Automatikmodus."""

import pytest
from fastapi.testclient import TestClient

import app.api.pipeline as pipeline
from app.config import Settings, get_settings
from app.core import zwei_aufruf as z
from app.core.ollama_client import ChatEvent
from app.db import init_db
from app.main import app

BLOCK = (
    "*   **Kapitel eins: Der Brief**\n"
    "    *   Ort: Burg\n"
    "    *   Ereignis: Konrad erhält einen Brief. Ambros warnt ihn. Konrad versteckt den Brief. Er wartet.\n"
    "    *   Zielwortzahl: ca. 1500 Wörter.\n"
    "    *   Zustand am Kapitelende: Brief versteckt.\n"
)


def test_haelften_teilen_saetze_und_ziel():
    h = z.haelften_bilden(BLOCK, 1500)
    assert h is not None
    assert (h.ziel_1, h.ziel_2) == (750, 750)
    assert "Ereignis: Konrad erhält einen Brief. Ambros warnt ihn.\n" in h.block_1
    assert "Konrad versteckt" not in h.block_1
    assert "Ereignis: Konrad versteckt den Brief. Er wartet.\n" in h.block_2
    assert "Zielwortzahl: ca. 750 Wörter." in h.block_1 and "Zielwortzahl: ca. 750 Wörter." in h.block_2
    assert "Zustand am Kapitelende: Brief versteckt." in h.block_2


def test_ungerade_satzzahl_gibt_erster_haelfte_den_groesseren_teil():
    block = BLOCK.replace(" Er wartet.", "")
    h = z.haelften_bilden(block, 1500)
    assert "Ambros warnt ihn." in h.block_1
    assert "Ereignis: Konrad versteckt den Brief.\n" in h.block_2


@pytest.mark.parametrize("block,ziel", [
    (None, 1500),
    (BLOCK, None),
    (BLOCK, 799),  # unter MIN_ZIEL_WOERTER
    (BLOCK.replace("Konrad erhält einen Brief. Ambros warnt ihn. Konrad versteckt den Brief. Er wartet.",
                   "Konrad erhält einen Brief."), 1500),  # nur ein Satz
    ("*   **Kapitel eins**\n    *   Zielwortzahl: ca. 1500 Wörter.\n", 1500),  # keine Ereignis-Zeile
])
def test_kein_teilen_wenn_nicht_sinnvoll(block, ziel):
    assert z.haelften_bilden(block, ziel) is None


def test_fett_markierte_labels_werden_erkannt():
    block = BLOCK.replace("Ereignis:", "**Ereignis:**").replace("Zielwortzahl:", "**Zielwortzahl:**")
    h = z.haelften_bilden(block, 1600)
    assert h is not None
    assert "**Ereignis:** Konrad erhält einen Brief. Ambros warnt ihn." in h.block_1
    assert "**Zielwortzahl:** ca. 800 Wörter." in h.block_2


def test_teile_werden_als_absaetze_verbunden():
    assert z.teile_zusammenfuegen("Anfang.\n", "\nEnde.") == "Anfang.\n\nEnde."


# --- Ablauf im Automatikmodus -------------------------------------------------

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


async def _fake_sammle_antwort(base_url, rolle, system, user, format=None, modell_override=None,
                                ueberschreibe=None):
    if format == "json":
        return '{"befunde": []}', {}
    return "Kurze Zusammenfassung des Kapitelstands.", {}


def _projekt(client, kapitelplan):
    r = client.post("/api/projects", json={"titel": "Zweiaufruf", "epoche": "Regency"})
    ordner = r.json()["ordner"]
    geruest = f"# STORY-GERUEST\n\n## Rahmen\nJahr: 1815\n\n## Kapitelplan\n{kapitelplan}"
    client.put(f"/api/projects/{ordner}/geruest", json={"inhalt": geruest})
    return ordner


def _starten(client, ordner, monkeypatch, antworten):
    """Faked den Autor; liefert die Liste der an ihn gesendeten Prompts."""
    prompts: list[str] = []

    async def fake_chat_stream(base_url, rolle, system, user, ueberschreibe=None,
                                timeout=3600.0, format=None, modell_override=None):
        prompts.append(user)
        text = antworten[len(prompts) - 1] if len(prompts) <= len(antworten) else antworten[-1]
        yield ChatEvent("content", text=text)
        yield ChatEvent("done", text=text, meta={
            "woerter": len(text.split()), "token": 100, "prompt_token": 500 * len(prompts),
            "token_pro_sekunde": 10.0, "done_reason": "stop", "sekunden": 5.0,
        })

    monkeypatch.setattr(pipeline, "chat_stream", fake_chat_stream)
    monkeypatch.setattr(pipeline, "_sammle_antwort", _fake_sammle_antwort)
    r = client.post(f"/api/projects/{ordner}/automatik/start", json={"max_durchlaeufe": 1})
    assert r.status_code == 200
    return prompts


KAPITELPLAN_LANG = (
    "Kapitel 1: Der Brief\n"
    "Ereignis: Konrad erhält einen Brief. Ambros warnt ihn. Konrad versteckt den Brief. Er wartet.\n"
    "Zielwortzahl: ca. 1500 Wörter.\n"
    "Zustand am Kapitelende: Brief versteckt.\n"
)


def test_langes_kapitel_wird_in_zwei_autor_aufrufen_geschrieben(client, monkeypatch):
    ordner = _projekt(client, KAPITELPLAN_LANG)
    prompts = _starten(client, ordner, monkeypatch, [
        "Konrad las den Brief im Schein der Kerze. Ambros trat ein und flüsterte eine Warnung.",
        "Später verbarg Konrad den Brief unter einer Dielenbohle und wartete bis zum Morgen.",
    ])
    assert len(prompts) == 2
    assert "ERSTE HÄLFTE" in prompts[0] and "ZWEITE HÄLFTE" not in prompts[0]
    # Das Geruest im Prompt enthaelt den ganzen Block; entscheidend ist der Abschnitt
    # "NUR DIESES KAPITEL SCHREIBEN" am Ende.
    auftrag_1 = prompts[0].split("NUR DIESES KAPITEL SCHREIBEN")[1]
    assert "Konrad versteckt den Brief" not in auftrag_1
    assert "Konrad erhält einen Brief" in auftrag_1
    assert "ZWEITE HÄLFTE" in prompts[1]
    # Aufruf 2 sieht den Text von Aufruf 1 als bisherigen Text.
    assert "Konrad las den Brief im Schein der Kerze." in prompts[1]
    auftrag_2 = prompts[1].split("NUR DIESES KAPITEL SCHREIBEN")[1]
    assert "Konrad versteckt den Brief" in auftrag_2
    assert "Konrad erhält einen Brief" not in auftrag_2

    status = client.get(f"/api/projects/{ordner}/automatik/status").json()
    assert status["fehler"] is None
    text = client.get(f"/api/projects/{ordner}/kapitel/1").text
    assert "im Schein der Kerze" in text and "Dielenbohle" in text
    assert text.index("im Schein der Kerze") < text.index("Dielenbohle")
    # EIN "Kapitel-Entwurf fertig" mit der Wortzahl des ganzen Kapitels.
    fertig = [z for z in status["log"] if "Kapitel-Entwurf fertig" in z]
    assert len(fertig) == 1


def test_kurzes_kapitel_bleibt_ein_aufruf(client, monkeypatch):
    kurz = KAPITELPLAN_LANG.replace("1500", "500")
    ordner = _projekt(client, kurz)
    prompts = _starten(client, ordner, monkeypatch, ["Ein einziger Aufruf genügt hier völlig."])
    assert len(prompts) == 1
    assert "HÄLFTE" not in prompts[0]


MEHRZEILIG = (
    "*   **Kapitel drei: Der Turm**\n"
    "    *   Ort: Turm\n"
    "    *   Ereignis: Daniel bemerkt Hermine. Er teleportiert sie in den Turm.\n"
    "Dann legt Hermine ihr Problem dar. Daniel stimmt zu.\n"
    "    *   Zielwortzahl: ca. 1500 Wörter.\n"
    "    *   Zustand am Kapitelende: Hermine hat ein Zimmer.\n"
    "Die Arbeit kann starten.\n"
    "*   **Kapitel vier: Lachen**\n"
    "    *   Ereignis: Erste Versuche misslingen.\n"
    "    *   Zielwortzahl: ca. 1500 Wörter.\n"
)


def test_mehrzeiliges_ereignis_wird_vollstaendig_geteilt():
    h = z.haelften_bilden(MEHRZEILIG.split("*   **Kapitel vier")[0], 1500)
    assert h is not None
    assert z.ereignis_text(h.block_1) == "Daniel bemerkt Hermine. Er teleportiert sie in den Turm."
    # Folgezeilen duerfen NICHT in beiden Halbbloecken stehen
    assert "legt Hermine ihr Problem" not in h.block_1
    assert z.ereignis_text(h.block_2) == "Dann legt Hermine ihr Problem dar. Daniel stimmt zu."


def test_ende_in_erster_haelfte_verborgen_in_zweiter_voll():
    h = z.haelften_bilden(MEHRZEILIG.split("*   **Kapitel vier")[0], 1500)
    assert "Hermine hat ein Zimmer" not in h.block_1
    assert z.ENDE_ERST_SPAETER in h.block_1
    assert z.ende_text(h.block_2) == "Hermine hat ein Zimmer. Die Arbeit kann starten."


def test_grenze_block_nennt_folgekapitel():
    text = "## Kapitelplan\n" + MEHRZEILIG
    grenze = pipeline._grenze_block(text, 3)
    assert "KAPITEL 4" in grenze and "Erste Versuche misslingen." in grenze
    assert pipeline._grenze_block(text, 4) == ""   # letztes Kapitel: keine Grenze


def test_figuren_text_mehrzeilig_und_fehlend():
    block = ("*   **Kapitel zwei**\n    *   Anwesende Figuren: Hermine, generische\n"
             "Statisten\n    *   Ereignis: A. B.\n")
    assert z.figuren_text(block) == "Hermine, generische Statisten"
    assert z.figuren_text("*   **Kapitel eins**\n    *   Ereignis: A.\n") == ""
