import copy
import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.core import geruest as g
from app.core import geruest_austausch as ga
from app.db import init_db
from app.main import app


def _kapitel(titel, **extra):
    k = {
        "titel": titel, "vergangene_zeit": "zwei Tage später", "ort": "Gasthaus Zum Hirschen, Rothenfeld",
        "anwesende_figuren": ["Anna", "Lord Byron"], "ereignis": "Anna trifft Lord Byron. Sie streiten.",
        "zielwortzahl": 1500, "funktion_im_spannungsbogen": "Steigende Handlung",
        "stand_der_liebeshandlung": "Fremde.", "zustand_am_kapitelende": "Abends, Anna allein.",
    }
    k.update(extra)
    return k


@pytest.fixture
def daten():
    return {
        "format": "geschichtenerzaehler-geruest", "version": 1, "epoche": "Regency",
        "titel": "Der Turm im Nebel",
        "rahmen": {"jahr": "1815", "zeitangabe": "Anfang Mai", "ort": "Rothenfeld", "tonlage": "leicht",
                   "jugendschutz_stufe": "Angedeutet", "tempus": "Präsens"},
        "figuren": [
            {"name": "Anna", "alter": 24, "stand_rolle": "Gouvernante", "aussehen": "klein, dunkle Haare",
             "ziel": "Freiheit", "angst": "Armut", "geheimnis": "Erbin"},
            {"name": "Lord Byron", "alter": "30"},
        ],
        "konflikt": "Anna will frei sein.",
        "kapitel": [_kapitel("Ankunft", vergangene_zeit="", funktion_im_spannungsbogen="Exposition"),
                    _kapitel("Der Streit"),
                    _kapitel("Auflösung", funktion_im_spannungsbogen="Auflösung/Lösung")],
        "ausgangslage": "Ein nebliger Morgen in Rothenfeld.",
        "weitere_abschnitte": [{"ueberschrift": "Magiesystem", "text": "Keine Magie."}],
    }


def test_pruefen_akzeptiert_gueltige_datei_und_toleriert_ki_ungenauigkeiten(daten):
    daten["kapitel"][0]["zielwortzahl"] = "ca. 1.500 Wörter"
    daten["kapitel"][1]["anwesende_figuren"] = "Anna, Lord Byron"
    daten["unbekanntes_feld"] = "wird ignoriert"
    d, fehler, _ = ga.pruefen(daten)
    assert fehler == [] and d is not None
    assert d.kapitel[0].zielwortzahl == 1500
    assert d.kapitel[1].anwesende_figuren == ["Anna", "Lord Byron"]
    assert d.figuren[0].alter == "24"


def test_geruest_bauen_ist_vom_bestehenden_parser_lesbar(daten):
    d, _, _ = ga.pruefen(daten)
    text = ga.geruest_bauen(d)
    assert g.titel_erkennen(text) == "Der Turm im Nebel"
    assert g.jahr_erkennen(text) == "1815"
    assert g.jugendschutz_stufe_erkennen(text) == "angedeutet"
    assert g.kapitelplan_erkennen(text) == {1: 1500, 2: 1500, 3: 1500}
    assert g.kapitelplan_pruefen(text) == []
    assert "Anna" in g.figurennamen_erkennen(text)
    assert "Byron" in g.figurennamen_erkennen(text)
    assert g.vergangene_zeit_fuer_kapitel_erkennen(text, 2) == "zwei Tage später"
    assert "## Magiesystem" in text


@pytest.mark.parametrize("aenderung, erwartet", [
    (lambda d: d.update(titel=""), "titel fehlt"),
    (lambda d: d["rahmen"].update(jahr="[Jahr]"), "rahmen.jahr"),
    (lambda d: d.update(konflikt=""), "konflikt fehlt"),
    (lambda d: d.update(figuren=[]), "keine Figur"),
    (lambda d: d.update(kapitel=[]), "kein Kapitel"),
    (lambda d: d["kapitel"][1].update(ereignis=""), "kapitel[2]: ereignis fehlt"),
    (lambda d: d["kapitel"][1].update(zielwortzahl=0), "kapitel[2]: zielwortzahl"),
    (lambda d: d["kapitel"][1].update(anwesende_figuren=[]), "kapitel[2]: anwesende_figuren"),
    (lambda d: d["figuren"].append({"name": "anna"}), "mehrfach"),
    (lambda d: d["weitere_abschnitte"].append({"ueberschrift": "Konflikt", "text": "x"}), "reserviert"),
    (lambda d: d.update(format="anderes-format"), "Unbekanntes Format"),
])
def test_pruefen_lehnt_unvollstaendige_dateien_ab(daten, aenderung, erwartet):
    aenderung(daten)
    d, fehler, _ = ga.pruefen(daten)
    assert d is None
    assert any(erwartet in f for f in fehler), fehler


def test_pruefen_warnt_bei_unbekannter_figur_im_kapitel(daten):
    daten["kapitel"][1]["anwesende_figuren"] = ["Anna", "Fremder Reiter"]
    d, fehler, hinweise = ga.pruefen(daten)
    assert fehler == [] and any("Fremder Reiter" in h for h in hinweise)


def test_eingeschleuste_ueberschriften_oeffnen_keinen_neuen_abschnitt(daten):
    daten["konflikt"] = "Zeile eins\n## Kapitelplan\nKapitel 9: Boese"
    d, fehler, _ = ga.pruefen(daten)
    assert fehler == []
    text = ga.geruest_bauen(d)
    assert text.count("## Kapitelplan") == 1


def test_export_import_roundtrip_verliert_nichts(daten):
    d, _, _ = ga.pruefen(daten)
    text = ga.geruest_bauen(d)
    exportiert = ga.geruest_zu_daten(text, "Regency")
    assert "_anleitung" in exportiert and list(exportiert)[0] == "_anleitung"
    d2, fehler, _ = ga.pruefen(copy.deepcopy(exportiert))
    assert fehler == [], fehler
    assert ga.geruest_bauen(d2) == text
    assert [f.name for f in d2.figuren] == ["Anna", "Lord Byron"]
    assert d2.figuren[0].aussehen == "klein, dunkle Haare"
    assert d2.rahmen.zeitangabe == "Anfang Mai"
    assert d2.weitere_abschnitte[0].ueberschrift == "Magiesystem"


def test_export_liest_architekt_format_mit_unbekannten_abschnitten():
    geruest = (
        "# STORY-GERUEST\n\n## Rahmen\nJahr: 1250, Ort: Burg Falkenstein, Jahreszeit: Herbst, "
        "Erzählperspektive: Dritte Person\n\n## Titel\nDie Burg\n\n## Figuren\n"
        "*   **Hermine (jung):** Alter: 17. Stand: Magd. Ziel: Freiheit. Geheimnis: Findelkind.\n\n"
        "## Konflikt\nSie will fort.\n\n## Weltregeln\nKeine Magie.\n\n## Kapitelplan\n"
        "**Kapitel 1: Aufbruch**\n    *   Ort: Burg\n    *   Anwesende Figuren: Hermine\n"
        "    *   Ereignis: Sie geht.\n    *   Zielwortzahl: ca. 1.200 Wörter\n"
    )
    daten = ga.geruest_zu_daten(geruest, "Mittelalter")
    assert daten["rahmen"]["jahr"] == "1250" and daten["rahmen"]["jahreszeit"] == "Herbst"
    assert daten["figuren"][0]["name"] == "Hermine (jung)"
    assert daten["figuren"][0]["stand_rolle"] == "Magd"
    assert daten["kapitel"][0]["zielwortzahl"] == 1200
    assert daten["weitere_abschnitte"] == [{"ueberschrift": "Weltregeln", "text": "Keine Magie."}]


def test_vorlage_enthaelt_anleitung_und_beispielkapitel():
    v = ga.vorlage_daten("Regency")
    assert v["epoche"] == "Regency" and len(v["_anleitung"]) > 10
    assert len(v["kapitel"]) == 2
    text = " ".join(v["_anleitung"])
    assert "KAPITEL SIND ERWEITERBAR" in text and "FIGUREN SIND ERWEITERBAR" in text
    json.dumps(v)  # serialisierbar
    # Die unausgefuellte Vorlage darf NICHT importierbar sein (Platzhalter).
    d, fehler, _ = ga.pruefen(v)
    assert d is None


# ---------------------------------------------------------------- API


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


def test_api_import_legt_projekt_mit_gerueest_fundus_und_stand_00_an(client, daten, tmp_path):
    daten["verbotsliste"] = "Handy"
    r = client.post("/api/projects/geruest-import", json={"daten": daten})
    assert r.status_code == 201, r.text
    antwort = r.json()
    assert antwort["titel"] == "Der Turm im Nebel" and antwort["kapitel"] == 3
    assert antwort["figuren_im_fundus"] == 2

    detail = client.get(f"/api/projects/{antwort['ordner']}").json()
    assert g.titel_erkennen(detail["geruest"]) == "Der Turm im Nebel"
    assert detail["kapitelplan"] == {"1": 1500, "2": 1500, "3": 1500}
    assert detail["jahr"] == "1815" and detail["jugendschutz_stufe"] == "angedeutet"

    projekt = tmp_path / "projects" / "daniel" / antwort["ordner"]
    assert (projekt / ".epoche").read_text(encoding="utf-8").strip() == "Regency"
    assert "Nebliger Morgen".lower() in (projekt / "projekt" / "stand_00.md").read_text(encoding="utf-8").lower()
    assert (projekt / "projekt" / "verbotsliste.md").read_text(encoding="utf-8").strip() == "Handy"
    fundus = (tmp_path / "projects" / "daniel" / "fundus.md").read_text(encoding="utf-8")
    assert "### Anna" in fundus and "Gouvernante" in fundus and "## Regency" in fundus


def test_api_import_unbekannte_epoche_und_ungueltige_datei(client, daten):
    r = client.post("/api/projects/geruest-import", json={"daten": daten, "epoche": "GibtEsNicht"})
    assert r.status_code == 422 and "nicht gefunden" in r.json()["detail"]
    daten["titel"] = ""
    r = client.post("/api/projects/geruest-import", json={"daten": daten})
    assert r.status_code == 422 and "titel fehlt" in r.json()["detail"]


def test_api_import_epoche_aus_dropdown_ueberschreibt_datei(client, daten):
    daten["epoche"] = "GibtEsNicht"
    r = client.post("/api/projects/geruest-import", json={"daten": daten, "epoche": "regency"})
    assert r.status_code == 201, r.text


def test_api_zweiter_import_gleicher_titel_ueberschreibt_nicht(client, daten):
    a = client.post("/api/projects/geruest-import", json={"daten": daten}).json()["ordner"]
    b = client.post("/api/projects/geruest-import", json={"daten": daten}).json()["ordner"]
    assert a != b


def test_api_export_und_vorlage(client, daten):
    ordner = client.post("/api/projects/geruest-import", json={"daten": daten}).json()["ordner"]
    r = client.get(f"/api/projects/{ordner}/geruest-export")
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    export = r.json()
    assert export["titel"] == "Der Turm im Nebel" and export["epoche"] == "Regency"
    assert len(export["kapitel"]) == 3 and export["figuren"][0]["name"] == "Anna"
    # Export ist direkt wieder importierbar.
    r2 = client.post("/api/projects/geruest-import", json={"daten": export})
    assert r2.status_code == 201, r2.text

    v = client.get("/api/projects/geruest-vorlage", params={"epoche": "Regency"})
    assert v.status_code == 200 and v.json()["epoche"] == "Regency"
