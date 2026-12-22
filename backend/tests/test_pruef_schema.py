import asyncio

import pytest
from pydantic import ValidationError

from app.core import ollama_client as oc
from app.core.ollama_client import denken_an
from app.core.pruef_schema import KontinuitaetAntwortLLM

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
