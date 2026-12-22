"""Ein Pruefer mit "token repeat limit" darf nur sich selbst ausfallen lassen,
nicht die ganze Kapitelpruefung (sonst schreibt die Automatik das Kapitel neu)."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import pipeline
from app.core import projekt_dateien as pd

ABBRUCH = "Ollama-Fehler (kontinuitaet): prediction aborted, token repeat limit reached"
TEXT = "Er ging durch das Tor. Dann blieb er stehen."


def _pruefen(monkeypatch, tmp_path, fehlertext):
    projekt = tmp_path / "projekt"
    projekt.mkdir()
    pd.geruest_datei(projekt).write_text("# Geruest\n", encoding="utf-8")

    async def fake_stream(settings, base_url, rolle, system, user, **kwargs):
        if rolle == "kontinuitaet":
            raise HTTPException(502, fehlertext)
        return "[]", {}

    async def keine_funde(text, url):
        return []

    monkeypatch.setattr(pipeline, "_sammle_stream", fake_stream)
    monkeypatch.setattr(pipeline.pd, "persona_lesen", lambda *a: "Persona")
    monkeypatch.setattr(pipeline.lt, "grammatik_befunde", keine_funde)
    settings = SimpleNamespace(languagetool_url=None)
    return asyncio.run(pipeline._pruefe_kapitel(settings, projekt, "http://x", 1, TEXT))


def test_wiederholungsabbruch_ueberspringt_nur_diesen_pruefer(monkeypatch, tmp_path):
    antwort = _pruefen(monkeypatch, tmp_path, ABBRUCH)
    assert antwort.uebersprungene_pruefungen == ["Kontinuitäts-Prüfer"]
    zeile = pipeline._automatik_log_zeile(
        {"phase": "pruefen", "typ": "done", "befunde": antwort.model_dump()})
    assert "Kontinuitäts-Prüfer" in zeile


def test_andere_fehler_brechen_weiterhin_ab(monkeypatch, tmp_path):
    with pytest.raises(HTTPException):
        _pruefen(monkeypatch, tmp_path, "Ollama nicht erreichbar")
