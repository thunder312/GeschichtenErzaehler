import asyncio

import pytest
from pydantic import ValidationError

from app.core import ollama_client as oc
from app.core.ollama_client import denken_an
from app.core.pruef_schema import AnachronismusAntwortLLM, KontinuitaetAntwortLLM

GUT = '{"zitat": "a", "widerspruch": "b", "beleg": "c"}'
KAPUTT = '{"zitat": "d", "w widerspruch": "e", "beleg": "f"}'


def test_kaputter_eintrag_verwirft_nicht_die_anderen():
    antwort = KontinuitaetAntwortLLM.model_validate_json(f'{{"befunde": [{GUT}, {KAPUTT}]}}')
    assert [e.zitat for e in antwort.befunde] == ["a"]


def test_nur_kaputte_eintraege_bleiben_ein_fehler():
    with pytest.raises(ValidationError):
        KontinuitaetAntwortLLM.model_validate_json(f'{{"befunde": [{KAPUTT}]}}')


def test_gemma26b_denkt_nie_kleines_gemma_schon():
    assert denken_an("kontinuitaet", "gemma4:26b-a4b-it-q4_K_M") is False
    assert denken_an("kontinuitaet", "gemma4") is True
    assert denken_an("kontinuitaet", "gemma4", False) is False


def test_wiederholungsabbruch_wird_einmal_mit_anderem_seed_versucht(monkeypatch):
    aufrufe = []

    async def stream(*a, ueberschreibe=None, **kw):
        aufrufe.append(ueberschreibe)
        if len(aufrufe) == 1:
            yield oc.ChatEvent("error", text="prediction aborted, token repeat limit reached")
        else:
            yield oc.ChatEvent("done", text="ok", meta={})

    monkeypatch.setattr(oc, "chat_stream", stream)
    text, _ = asyncio.run(oc.sammle_antwort("x", "kontinuitaet", "s", "u"))
    assert text == "ok" and aufrufe[1]["seed"] == 7


def test_abgeschnittene_antwort_rettet_vollstaendige_eintraege():
    eintrag = ('{"kategorie": "anachronismus", "fundstelle": "Lagerhaus {alt}", '
               '"problem": "p", "sicherheit": "mittel", "vorschlag": "Speicher"}')
    text = '{"befunde": [\n  ' + eintrag + ",\n  " + eintrag + ',\n  {"kategorie": "anach'
    antwort = AnachronismusAntwortLLM.model_validate_json(text)
    assert [e.fundstelle for e in antwort.befunde] == ["Lagerhaus {alt}"] * 2


def test_ohne_vollstaendigen_eintrag_bleibt_es_unlesbar():
    with pytest.raises(ValidationError):
        AnachronismusAntwortLLM.model_validate_json('{"befunde": [{"kategorie": "anach')


@pytest.mark.parametrize("modell, erwartet", [("gemma4:26b-a4b-it-q4_K_M", 4096), ("gemma4:latest", 12288)])
def test_pruefer_obergrenze_nur_ohne_denken(monkeypatch, modell, erwartet):
    gesendet = {}

    class Abbruch(Exception):
        pass

    def fake_stream(self, methode, url, json=None, **kwargs):
        gesendet.update(json)
        raise Abbruch

    monkeypatch.setattr(oc.httpx.AsyncClient, "stream", fake_stream)

    async def lauf():
        async for _ in oc.chat_stream("http://x", "anachronismus", "s", "u", modell_override=modell):
            pass

    with pytest.raises(Abbruch):
        asyncio.run(lauf())
    assert gesendet["options"]["num_predict"] == erwartet
