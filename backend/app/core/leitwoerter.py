"""Leitwort-Budget: abstrakte Gefuehlswoerter, die der Autor Kapitel fuer Kapitel
wiederholt ("Sicherheit", "Geborgenheit", "Angst" ...).

Hintergrund (Prod-Geschichte "Asche und Amboss", 2026-12): In 10 Kapiteln kamen
"Sicherheit" 33x, "Angst" 17x und "geborgen" 7x vor - fast jedes Kapitel hatte
denselben Gedanken ("sie fuehlte sich sicher und geborgen", "Angst vor dem
Urteil des Dorfes"). Die Chronik fuehrt Ereignisse, aber keine Wortwahl, und
der Chronist-Block "Bereits verwendete Bilder" faengt solche Abstrakta nicht
zuverlaessig ab. Deshalb zaehlt dieses Modul deterministisch im bisherigen
Kapiteltext und liefert dem Autor-Prompt einen Hinweisblock.

Reine Textlogik, kein I/O ausser dem Lesen der Kapiteldateien.
"""

from __future__ import annotations

import re
from pathlib import Path

# Anzeigename -> Regex (auf Kleinschreibung, Stamm genuegt).
LEITWOERTER: dict[str, str] = {
    "Sicherheit / sicher fühlen": r"sicherheit|sich\s+(?:so\s+)?sicher\b|sicher\s+und\s+geborgen|sicher\s+aufgehoben",
    "Geborgenheit / geborgen": r"geborgen",
    "Angst / Ängste": r"\bangst\b|\bängste",
    "Hoffnung": r"hoffnung",
    "Vertrauen": r"vertrauen\b|vertraute\b",
    "Leere": r"\bleere\b",
}

# Ab dieser Gesamtzahl in den bisherigen Kapiteln wird ein Wort gelistet.
SCHWELLE = 3


def zaehle(text: str) -> dict[str, int]:
    """Zaehlt die Leitwoerter in einem Text (Gross-/Kleinschreibung egal)."""
    klein = text.lower()
    return {name: len(re.findall(muster, klein)) for name, muster in LEITWOERTER.items()}


def zaehle_bisherige_kapitel(projekt: Path, bis_kapitel: int) -> dict[str, int]:
    """Summe ueber kapitel_01.md ... kapitel_<bis_kapitel>.md (fehlende Dateien
    werden uebersprungen)."""
    summe = {name: 0 for name in LEITWOERTER}
    for n in range(1, bis_kapitel + 1):
        datei = projekt / f"kapitel_{n:02d}.md"
        if not datei.exists():
            continue
        try:
            text = datei.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for name, anzahl in zaehle(text).items():
            summe[name] += anzahl
    return summe


def hinweisblock(projekt: Path, bis_kapitel: int) -> str:
    """Prompt-Block fuer den Autor, oder "" wenn nichts auffaellig oft vorkam."""
    if bis_kapitel < 1:
        return ""
    auffaellig = {n: a for n, a in zaehle_bisherige_kapitel(projekt, bis_kapitel).items()
                  if a >= SCHWELLE}
    if not auffaellig:
        return ""
    zeilen = "\n".join(f"- {name}: bisher {anzahl}x" for name, anzahl in
                       sorted(auffaellig.items(), key=lambda e: -e[1]))
    return (
        "=== ÜBERBEANSPRUCHTE LEITWÖRTER (bereits oft benutzt) ===\n"
        f"{zeilen}\n"
        "Diese Gefühlswörter und der dahinterstehende Gedanke (z.B. \"sie fühlte sich "
        "sicher und geborgen\", \"Angst vor dem Urteil des Dorfes\") sind in den "
        "bisherigen Kapiteln schon abgenutzt. Verwende sie in diesem Kapitel "
        "höchstens EINMAL und stelle den Gedanken nicht erneut als Gedankenblock "
        "dar. Zeige das Gefühl stattdessen durch eine neue, konkrete Handlung, "
        "Geste oder Wahrnehmung - oder lasse es weg, wenn das Kapitel es nicht "
        "braucht. Keine Figur erklärt in diesem Kapitel schon wieder, "
        "dass sie Angst hat oder sich geborgen fühlt, wenn das bereits erzählt ist.\n\n"
    )
