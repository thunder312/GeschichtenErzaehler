"""Kapitelende-Waechter: Abschneiden ab dem von der KI genannten Absatz."""

import asyncio
import json

from app.core import kapitelgrenze as k

BLOCK = (
    "*   **Kapitel zwei: Suche**\n"
    "    *   Anwesende Figuren: Hermine, Statisten\n"
    "    *   Ereignis: Hermine fragt sich durch.\n"
    "    *   Zielwortzahl: ca. 100 Wörter.\n"
    "    *   Zustand am Kapitelende: Hermine steht am Turm.\n"
)
FOLGE = "*   **Kapitel drei: Turm**\n    *   Ereignis: Daniel teleportiert sie.\n    *   Zielwortzahl: ca. 100 Wörter.\n"
ABSAETZE = [f"Absatz {i} " + "wort " * 20 for i in range(1, 7)]
TEXT = "\n\n".join(ABSAETZE)


def _llm(antwort):
    async def llm(system, user):
        llm.user = user
        return antwort if isinstance(antwort, str) else json.dumps(antwort)
    return llm


def test_schneidet_ab_genanntem_absatz():
    text, f = k.schnitt_anwenden(TEXT, '{"absatz": 5, "grund": "Daniel erscheint"}', 100)
    assert text.endswith("wort") and "Absatz 5" not in text and "Absatz 4" in text
    assert f[0].code == "kapitelende_abgeschnitten" and "Daniel erscheint" in f[0].meldung


def test_null_ungueltig_und_zu_frueh_aendern_nichts():
    for antwort in ['{"absatz": 0}', "kein json", '{"absatz": 2}', '{"absatz": 99}', '{"absatz": "x"}']:
        text, f = k.schnitt_anwenden(TEXT, antwort, 100)
        assert text == TEXT and f == []


def test_unplausibler_schnitt_bleibt_als_warnung():
    text, f = k.schnitt_anwenden(TEXT, '{"absatz": 3}', 1000)   # Rest 40 < 400 Woerter
    assert text == TEXT and f[0].code == "kapitelende_ueberschritten"


def test_wahren_fragt_ki_mit_plan_und_folgekapitel():
    llm = _llm({"absatz": 5, "grund": "x"})
    text, f = asyncio.run(k.kapitelende_wahren(TEXT, BLOCK, FOLGE, 100, llm))
    assert "Absatz 5" not in text
    assert "Hermine steht am Turm" in llm.user and "Daniel teleportiert sie" in llm.user
    assert "[5] Absatz 5" in llm.user


def test_ohne_endzustand_oder_bei_ki_fehler_unveraendert():
    llm = _llm({"absatz": 5})
    assert asyncio.run(k.kapitelende_wahren(TEXT, None, FOLGE, 100, llm)) == (TEXT, [])

    async def kaputt(system, user):
        raise RuntimeError("weg")
    assert asyncio.run(k.kapitelende_wahren(TEXT, BLOCK, FOLGE, 100, kaputt)) == (TEXT, [])
