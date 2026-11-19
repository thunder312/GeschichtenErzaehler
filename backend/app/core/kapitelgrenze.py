"""Kapitelende-Waechter: schneidet ein Kapitel dort ab, wo es ueber seinen
geplanten Schluss ("Zustand am Kapitelende") hinausgeht.

Hintergrund (Live-Tests 2026-11 'Hermines weitere Grenzen'): Der Autor (Mistral)
haelt sich trotz Prompt-Regeln nicht verlaessLICH an das Kapitelende, sondern
erzaehlt Ereignisse des Folgekapitels schon mit (Begegnung Daniel/Hermine in
Kapitel 1-3 jeweils neu). Prompt-Verschaerfungen allein halfen nicht. Dieser
Waechter fragt nach dem Schreiben die Pruefer-KI, ab welchem Absatz der Plan
verlassen wird, und schneidet dort deterministisch ab.

Reine Textlogik + ein injizierter LLM-Aufruf; Anbindung in app/api/pipeline.py.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from app.core import zwei_aufruf
from app.core.heuristik import Finding, woerter

# Der Schnitt darf hoechstens so viel vom Kapitel kosten; bleibt weniger als
# dieser Anteil der Zielwortzahl uebrig, gilt der Befund als unplausibel.
MIN_REST_ANTEIL = 0.3
MIN_REST_OHNE_ZIEL = 300
# Absatz 1 ist die Ueberschrift, Absatz 2 der Kapitelanfang: davor nie schneiden.
ERSTER_SCHNITT_ABSATZ = 3

SYSTEM = (
    "Du prüfst, ob ein Romankapitel über seinen geplanten Schluss hinaus erzählt. "
    "Antworte ausschließlich als JSON."
)

LLM = Callable[[str, str], Awaitable[str]]


def _absaetze(text: str) -> list[str]:
    return [a for a in text.split("\n\n") if a.strip()]


def prompt_bauen(text: str, kapitel_block: str, folge_block: str | None) -> str:
    absaetze = _absaetze(text)
    nummeriert = "\n\n".join(f"[{i}] {a.strip()}" for i, a in enumerate(absaetze, 1))
    figuren = zwei_aufruf.figuren_text(kapitel_block)
    folge = zwei_aufruf.ereignis_text(folge_block)
    return (
        "=== PLAN FÜR DIESES KAPITEL ===\n"
        f"Anwesende Figuren: {figuren or '(nicht angegeben)'}\n"
        f"Geplante Ereignisse: {zwei_aufruf.ereignis_text(kapitel_block)}\n"
        f"Zustand am Kapitelende: {zwei_aufruf.ende_text(kapitel_block)}\n\n"
        + (f"=== PLAN DES FOLGEKAPITELS (darf hier NICHT schon passieren) ===\n{folge}\n\n"
           if folge else "")
        + f"=== KAPITELTEXT, Absätze nummeriert ===\n{nummeriert}\n\n"
        "=== AUFGABE ===\n"
        "Das Kapitel soll genau beim 'Zustand am Kapitelende' enden. Finde den ERSTEN "
        "Absatz, ab dem der Text über diesen Zustand hinausgeht: Er erzählt Handlung, "
        "die laut Plan erst im Folgekapitel stattfindet (z.B. Begegnung mit einer "
        "Figur, die in diesem Kapitel nicht anwesend sein soll), oder Handlung, die "
        "NACH dem Endzustand liegt. Endet der Text innerhalb des Plans, antworte mit 0.\n"
        'Antwort als JSON: {"absatz": <Nummer oder 0>, "grund": "<ein kurzer Satz>"}'
    )


def schnitt_anwenden(text: str, antwort: str, ziel: int | None) -> tuple[str, list[Finding]]:
    """Schneidet den Text ab dem von der KI genannten Absatz ab - sofern der
    Befund plausibel ist (gueltige Nummer, genug Text bleibt uebrig)."""
    try:
        daten = json.loads(antwort)
        nummer = int(daten.get("absatz", 0))
        grund = str(daten.get("grund", "")).strip()
    except (ValueError, TypeError, AttributeError):
        return text, []
    absaetze = _absaetze(text)
    if nummer <= 0:
        return text, []
    if nummer < ERSTER_SCHNITT_ABSATZ or nummer > len(absaetze):
        return text, []
    rest = "\n\n".join(a.strip() for a in absaetze[:nummer - 1])
    abgeschnitten = "\n\n".join(a.strip() for a in absaetze[nummer - 1:])
    mindest = int(ziel * MIN_REST_ANTEIL) if ziel else MIN_REST_OHNE_ZIEL
    if woerter(rest) < mindest:
        return text, [Finding(
            "kapitelende_ueberschritten",
            f"Der Text geht ab Absatz {nummer} über das geplante Kapitelende hinaus "
            f"({grund}), wurde aber NICHT abgeschnitten, weil nur {woerter(rest)} "
            f"Wörter übrig blieben. Bitte prüfen oder neu schreiben.",
        )]
    return rest, [Finding(
        "kapitelende_abgeschnitten",
        f"Der Text ging ab Absatz {nummer} über das geplante Kapitelende hinaus "
        f"({grund}); {woerter(abgeschnitten)} Wörter wurden abgeschnitten.",
    )]


async def kapitelende_wahren(
    text: str, kapitel_block: str | None, folge_block: str | None,
    ziel: int | None, llm: LLM,
) -> tuple[str, list[Finding]]:
    """Fragt die Pruefer-KI und schneidet ggf. ab. Ohne 'Zustand am
    Kapitelende' im Plan oder bei KI-Fehlern bleibt der Text unveraendert."""
    if not kapitel_block or not zwei_aufruf.ende_text(kapitel_block):
        return text, []
    try:
        antwort = await llm(SYSTEM, prompt_bauen(text, kapitel_block, folge_block))
    except Exception:  # KI nicht erreichbar o.ae.: Schreiben darf nicht daran scheitern
        return text, []
    return schnitt_anwenden(text, antwort, ziel)
