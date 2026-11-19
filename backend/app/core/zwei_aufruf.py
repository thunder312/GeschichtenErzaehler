"""Zwei-Aufruf-Schreiben: ein Kapitel in zwei Autor-Aufrufen schreiben.

Hintergrund (Live-Tests 2026-11): Ein einzelner Autor-Aufruf schreibt Kapitel
von ~1500 Zielwoertern nur mit 600-900 Woertern - das Modell fasst die
Ereignisse knapp zusammen. Eine "automatische Fortsetzung" half nicht, weil
der Autor das Kapitel dabei von vorn neu erzaehlte. Besser funktionierte:
die Saetze der Zeile "Ereignis:" in zwei Haelften teilen. Aufruf 1 schreibt
die erste Haelfte (offenes Ende), Aufruf 2 bekommt den Text von Aufruf 1 und
setzt nahtlos fort. Im Test (10 Kapitel) lagen die Kapitel im Mittel bei 79 %
der Zielwortzahl, ohne Dopplungen.

Dieses Modul enthaelt nur die reine Textlogik (Teilen des Kapitelblocks), die
Prompts und der Ablauf stehen in app/api/pipeline.py.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

# Kapitel mit kleinerer Zielwortzahl schreibt der Autor auch in einem Aufruf
# zuverlaessig; das Teilen bringt dort nichts.
MIN_ZIEL_WOERTER = 800

# Ein Feld laeuft bis zur naechsten Feld-Zeile ("    *   Zielwortzahl: ..."); es kann
# also ueber mehrere Zeilen gehen (Gerueste mit Zeilenumbruch in "Ereignis:").
_FELDNAMEN = (r"Ereignis|Ort|Anwesende Figuren|Vergangene Zeit|Zielwortzahl|"
              r"Funktion im Spannungsbogen|Stand der Liebeshandlung|Zustand am Kapitelende")
_FELD_ENDE = (r"(?=\r?\n[ \t]*(?:[*-][ \t]+)?\**(?:" + _FELDNAMEN + r")\**:"
              r"|\r?\n[ \t]*[*-][ \t]+\*\*Kapitel|\r?\nKapitel\s|\Z)")
_EREIGNIS_MUSTER = re.compile(r"(Ereignis:\**[ \t]*)(.+?)" + _FELD_ENDE, re.DOTALL)
_ENDE_MUSTER = re.compile(r"(Zustand am Kapitelende:\**[ \t]*)(.+?)" + _FELD_ENDE, re.DOTALL)
_ZIEL_MUSTER = re.compile(r"(Zielwortzahl:\**[ \t]*)[^\n]*")
_SATZ_ENDE = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class Haelften:
    block_1: str   # Kapitelblock mit erster Haelfte der Ereignisse
    block_2: str   # Kapitelblock mit zweiter Haelfte der Ereignisse
    ziel_1: int    # Zielwortzahl Aufruf 1
    ziel_2: int    # Zielwortzahl Aufruf 2


def ereignis_text(kapitel_block: str | None) -> str:
    """Die (ggf. mehrzeilige) Ereignis-Angabe eines Kapitelblocks, auf eine Zeile."""
    if not kapitel_block:
        return ""
    treffer = _EREIGNIS_MUSTER.search(kapitel_block)
    return " ".join(treffer.group(2).split()) if treffer else ""


def ende_text(kapitel_block: str | None) -> str:
    """Die (ggf. mehrzeilige) Angabe 'Zustand am Kapitelende', auf eine Zeile."""
    if not kapitel_block:
        return ""
    treffer = _ENDE_MUSTER.search(kapitel_block)
    return " ".join(treffer.group(2).split()) if treffer else ""


_FIGUREN_MUSTER = re.compile(r"(Anwesende Figuren:\**[ \t]*)(.+?)" + _FELD_ENDE, re.DOTALL)


def figuren_text(kapitel_block: str | None) -> str:
    """Die Angabe 'Anwesende Figuren' eines Kapitelblocks, auf eine Zeile."""
    if not kapitel_block:
        return ""
    treffer = _FIGUREN_MUSTER.search(kapitel_block)
    return " ".join(treffer.group(2).split()) if treffer else ""



ENDE_ERST_SPAETER = (
    "(wird erst in der zweiten Hälfte erreicht - dieser Teil endet VOR diesem "
    "Zustand, mitten im Geschehen)"
)


def _block_mit(block: str, ereignis: str, ziel: int, ende: str | None = None) -> str:
    treffer = _EREIGNIS_MUSTER.search(block)
    assert treffer is not None
    neu = block[:treffer.start(2)] + ereignis + block[treffer.end(2):]
    if ende is not None:
        e = _ENDE_MUSTER.search(neu)
        if e is not None:
            neu = neu[:e.start(2)] + ende + neu[e.end(2):]
    return _ZIEL_MUSTER.sub(lambda m: f"{m.group(1)}ca. {ziel} Wörter.", neu, count=1)


def haelften_bilden(kapitel_block: str | None, ziel: int | None) -> Haelften | None:
    """Teilt den Kapitelblock; None, wenn das Kapitel in einem Aufruf
    geschrieben werden soll (kein Block/Ziel, Ziel zu klein oder die
    Ereignis-Zeile hat weniger als zwei Saetze)."""
    if not kapitel_block or not ziel or ziel < MIN_ZIEL_WOERTER:
        return None
    treffer = _EREIGNIS_MUSTER.search(kapitel_block)
    if treffer is None:
        return None
    saetze = [s for s in _SATZ_ENDE.split(" ".join(treffer.group(2).split())) if s]
    if len(saetze) < 2:
        return None
    k = math.ceil(len(saetze) / 2)
    ziel_1 = ziel // 2
    ziel_2 = ziel - ziel_1
    return Haelften(
        block_1=_block_mit(kapitel_block, " ".join(saetze[:k]), ziel_1, ENDE_ERST_SPAETER),
        block_2=_block_mit(kapitel_block, " ".join(saetze[k:]), ziel_2),
        ziel_1=ziel_1,
        ziel_2=ziel_2,
    )


def teile_zusammenfuegen(teil_1: str, teil_2: str) -> str:
    """Haengt Teil 2 als neuen Absatz an Teil 1."""
    return f"{teil_1.rstrip()}\n\n{teil_2.lstrip()}".strip()
