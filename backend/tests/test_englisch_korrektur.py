import asyncio

from app.api import pipeline
from app.core import sprachregeln as sr


def _lauf(antwort, monkeypatch, text="Nichts seemed to work."):
    async def fake(settings, base_url, rolle, system, user, **kw):
        if isinstance(antwort, Exception):
            raise antwort
        return antwort, {}
    monkeypatch.setattr(pipeline, "_sammle_stream", fake)
    funde = sr.englisch_roh_befunde(text)
    return asyncio.run(pipeline._englisch_vorschlaege_fuellen(None, "", funde))


def test_gueltiger_ersatz_wird_vorschlag(monkeypatch):
    assert _lauf("Nichts schien zu funktionieren.\n", monkeypatch)[0].vorschlag == "Nichts schien zu funktionieren."


def test_ungueltiger_ersatz_bleibt_ohne_vorschlag(monkeypatch):
    assert _lauf("Nichts seemed to funktionieren.", monkeypatch)[0].vorschlag is None


def test_ki_fehler_bleibt_ohne_vorschlag(monkeypatch):
    assert _lauf(RuntimeError("weg"), monkeypatch)[0].vorschlag is None


def test_zu_viele_funde_kein_automatischer_ersatz(monkeypatch):
    text = " ".join("Nichts seemed to work." for _ in range(pipeline.ENGLISCH_KORREKTUR_MAX_SAETZE + 1))
    assert all(f.vorschlag is None for f in _lauf("Nichts schien zu funktionieren.", monkeypatch, text))
