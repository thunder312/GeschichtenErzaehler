"""Die eigentlichen Pipeline-Schritte: Schreiben (WebSocket, streamend),
Pruefen (Anachronismus/Stimmigkeit, Kontinuitaet, Lektorat UND der
dedizierte Satzbau-Pruefer laufen parallel und liefern eine gemeinsame
Fund-Liste, siehe _pruefe_kapitel), Stand, Export/Zusammenfassen,
Rechtschreibpruefung.

Portiert aus pre-GUI/novelle.py (cmd_schreiben, _pruefe, cmd_anwenden,
cmd_lektorieren, cmd_stand, cmd_export, cmd_zusammenfassen,
cmd_rechtschreibung) - Prompt-Aufbau und Reihenfolge der Nachbearbeitungs-
Schritte sind bewusst wortgleich zum Original, damit dieselbe Geschichte in
CLI und GUI gleich behandelt wird (siehe doc/Schnittstellen-Uebersicht.md).
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar

from fastapi import (
    APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Response, UploadFile,
    WebSocket, WebSocketDisconnect,
)
from pydantic import ValidationError

from app import db
from app.auth import get_current_user, get_current_user_ws
from app.config import Settings, get_settings
from app.core import athene_steuerung as ath
from app.core import automatik
from app.core import bild_generierung
from app.core import befunde_ablehnung
from app.core import cover_log as cl
from app.core import fundus as fundus_core
from app.core import geruest as g
from app.core import herunterfahren
from app.core import heuristik as h
from app.core import languagetool as lt
from app.core import projekt_dateien as pd
from app.core import sprachregeln
from app.core import kapitelgrenze
from app.core import leitwoerter
from app.core import zwei_aufruf
from app.core import ssh_manager
from app.core.befunde_merge import (
    RoherBefund,
    befunde_zusammenfuehren,
    figurennamen_schuetzen,
    vorschlag_dupliziert_kontext,
    vorschlag_verdaechtig,
)
from app.core.bild_generierung import BildGenerierungFehler
from app.core.fundstellen import befunde_neu_verankern, finde_fundstelle
from app.core.ollama_client import OllamaFehler, chat_stream, modelle_entladen
from app.core.ollama_client import sammle_antwort as _sammle_antwort
from app.core.pdf_export import buch_pdf_erzeugen
from app.core.pruef_schema import AnachronismusAntwortLLM, KontinuitaetAntwortLLM, LektorAntwortLLM
from app.core.rollen import ROLLEN, STUFE_DIREKTIVEN
from app.core.textutil import woerter
from app.schemas import (
    AutomatikAnknuepfpunkt,
    AutomatikFortsetzenVorschau,
    AutomatikStartAnfrage,
    AutomatikStatusAntwort,
    AutomatikVerlaufEintrag,
    Befund,
    BefundeAntwort,
    Benutzer,
    CoverGenerierenAnfrage,
    CoverLogAntwort,
    CoverLogEintragAntwort,
    CoverLogKommentarAnfrage,
    CoverPromptAntwort,
    RechtschreibAntwort,
    RechtschreibWort,
)
from app.services import (
    athene_container_setzen,
    athene_status,
    athene_steuerung_verfuegbar,
    bild_basis_url,
    fundus_datei,
    ollama_basis_url,
    projekt_pfad,
    rollen_modell_override,
    ssh_ziel_aus_db,
)

OnEvent = Callable[[dict], Awaitable[None]]

router = APIRouter(prefix="/api/projects", tags=["pipeline"])
logger = logging.getLogger(__name__)

# Unter dieser Schwelle (Anteil der Zielwortzahl) meldet die Nachbearbeitung
# einen "zu_kurz"-Hinweis. Eine automatische Fortsetzung gibt es bewusst nicht
# mehr: Der Autor erzaehlte das Kapitel dabei von vorn neu statt weiterzu-
# schreiben (Live-Test 2026-11-17, 10 Kapitel), das Ergebnis war eine
# umformulierte Doppelung.
ZU_KURZ_SCHWELLE = 0.70


async def _sammle_stream(
    settings: Settings, base_url: str, rolle: str, system: str, user: str,
    format: dict | str | None = None, ueberschreibe: dict | None = None,
) -> tuple[str, dict]:
    """Duenner Wrapper um app.core.ollama_client.sammle_antwort() fuer die
    reinen HTTP-Endpunkte dieses Routers: uebersetzt das dort bewusst
    FastAPI-freie OllamaFehler in eine HTTPException, wie es dieser Router
    schon immer getan hat (siehe app/main.py - andere Router wie
    app/api/architekt.py fangen OllamaFehler dagegen direkt ab, da sie als
    WebSocket keine HTTP-Antwort liefern). Loest zusaetzlich den globalen
    Admin-Modell-Override fuer die Rolle auf (Tab KI-Ziele -> Persona-Modell-
    Zuordnung, siehe app/services.py:rollen_modell_override)."""
    try:
        zusatz = {"ueberschreibe": ueberschreibe} if ueberschreibe else {}
        return await _sammle_antwort(
            base_url, rolle, system, user, format=format,
            modell_override=rollen_modell_override(settings, rolle), **zusatz,
        )
    except OllamaFehler as e:
        raise HTTPException(502, str(e)) from e


CHRONIK_PERSONA = """Du bist Chronist eines Erzählprojekts und führst eine knappe Chronik.
Fasse das Kapitel in 3 bis 6 Stichpunkten zusammen. Jeder Stichpunkt ist EIN
abgeschlossener Handlungsschritt: wer tut was, wo, zu welcher Tageszeit. Nenne
ausdrücklich, was eine Figur dabei NEU erfährt oder erzählt (z.B. "Grete erzählt
William ihre Herkunft: Vater Spieler, als Einsatz verloren, Flucht, Räuber") und
welche Tätigkeit/Szenerie die Szene prägt. Nur was im Text steht, nichts
ergänzen. Höchstens 130 Wörter, Stichpunkte mit "- ", keine Überschrift.
Antworte auf Deutsch."""


def _chronik_bloecke(text: str) -> dict[int, str]:
    bloecke: dict[int, str] = {}
    for m in re.finditer(r"^## Kapitel (\d+)\s*\n(.*?)(?=^## Kapitel \d+|\Z)", text, re.MULTILINE | re.DOTALL):
        bloecke[int(m.group(1))] = m.group(2).strip()
    return bloecke


def chronik_lesen(projekt: Path, bis_kapitel: int | None = None) -> str:
    """Chronik der Kapitel 1..bis_kapitel als Text; leer, wenn es keine gibt."""
    bloecke = _chronik_bloecke(pd.lies(pd.chronik_datei(projekt), pflicht=False, ersatz=""))
    return "\n\n".join(
        f"## Kapitel {k}\n{b}" for k, b in sorted(bloecke.items())
        if bis_kapitel is None or k <= bis_kapitel
    )


def _chronik_eintrag_setzen(projekt: Path, n: int, eintrag: str) -> None:
    """Setzt/ersetzt den Chronik-Block von Kapitel n und verwirft Bloecke
    spaeterer Kapitel (Kapitel wurde neu geschrieben, Folgekapitel sind dann
    ohnehin ueberholt)."""
    bloecke = _chronik_bloecke(pd.lies(pd.chronik_datei(projekt), pflicht=False, ersatz=""))
    bloecke = {k: b for k, b in bloecke.items() if k < n}
    bloecke[n] = eintrag.strip()
    pd.schreib(pd.chronik_datei(projekt), "\n\n".join(
        f"## Kapitel {k}\n{b}" for k, b in sorted(bloecke.items())
    ), force=True)


def _anschluss_block(geruest_text: str, n: int) -> str:
    """Deterministischer Anschluss an das Vorkapitel aus dem Geruest (nicht aus
    dem vom Chronisten formulierten Stand - der schrieb 'seit Gewaechshaus-
    Abend' ueber mehrere Kapitel fort)."""
    if n <= 1:
        return ""
    vorblock = g.kapitel_block_erkennen(geruest_text, n - 1) or ""
    m = re.search(r"Zustand am Kapitelende:\**\s*(.+)", vorblock)
    ende = m.group(1).strip() if m else ""
    vz = g.vergangene_zeit_fuer_kapitel_erkennen(geruest_text, n) or ""
    teile = [f"=== ANSCHLUSS AN KAPITEL {n - 1} ==="]
    if ende:
        teile.append(f"Kapitel {n - 1} endete so (laut Plan): {ende}")
    if vz:
        teile.append(f"Vergangene Zeit seit dieser Szene: {vz}")
    teile.append(
        "Beginne mit einem Zeitbezug ausschließlich auf diese letzte Szene oder "
        "nenne nur die Zeitspanne. Beziehe dich nicht auf ältere Szenen "
        '(z.B. "seit dem Abend im ..."), wenn danach weitere Begegnungen '
        "stattfanden (siehe CHRONIK)."
    )
    return "\n".join(teile)


def _grenze_block(geruest_text: str, n: int) -> str:
    """Sagt dem Autor, was ERST im Folgekapitel passiert. Der gekuerzte Plan
    zeigt von den anderen Kapiteln nur die Titelzeile; der Autor kannte die
    Kapitelgrenze deshalb nicht und erzaehlte Ereignisse des naechsten Kapitels
    schon mit (Live-Test 'Hermines weitere Grenzen': das Treffen von Daniel und
    Hermine wurde in drei Kapiteln jeweils neu erzaehlt)."""
    block = g.kapitel_block_erkennen(geruest_text, n + 1)
    ereignis = zwei_aufruf.ereignis_text(block)
    if not block or not ereignis:
        return ""
    titel = block.splitlines()[0].strip().lstrip("*-# ").rstrip("*").strip()
    if len(ereignis) > 700:
        ereignis = ereignis[:700].rsplit(" ", 1)[0] + " ..."
    return (
        f"\n\n=== GRENZE: DAS FOLGT ERST IN KAPITEL {n + 1} - HIER NICHT ERZÄHLEN ===\n"
        f"{titel}\nEreignis dort: {ereignis}\n"
        f"Nichts davon darf in Kapitel {n} geschehen, angedeutet oder vorweggenommen "
        f"werden. Kapitel {n} endet vor diesen Ereignissen."
    )


def _geruest_fuer_autor(geruest_text: str, n: int) -> str:
    """Kuerzt den Kapitelplan fuer den Autor-Prompt: nur Kapitel n voll, alle
    anderen als Titelzeile. Der Autor-Prompt (Persona ~27k Zeichen + Geruest +
    Stand + Chronik) sprengte sonst num_ctx=16384 - Ollama schneidet dann den
    ANFANG (die Persona) ab und die Ausgabe bricht vorzeitig ab. Was vom
    Vorkapitel zaehlt, steht im Anschluss-Block, was schon erzaehlt wurde, in
    der Chronik. Findet sich keine Kapitelstruktur, bleibt alles unveraendert."""
    kuerzer = geruest_text
    for k in sorted(g.kapitelplan_erkennen(geruest_text)):
        if k == n:
            continue
        block = g.kapitel_block_erkennen(geruest_text, k)
        if not block or block not in kuerzer:
            continue
        kuerzer = kuerzer.replace(block, block.splitlines()[0].rstrip(), 1)
    return kuerzer


def _stand_ohne_ereignisliste(stand: str) -> str:
    """Entfernt '## Bereits erzaehlte Ereignisse' aus dem Stand (steht stattdessen
    in der Chronik), um Prompt-Platz zu sparen."""
    return re.sub(r"^## Bereits erzählte Ereignisse\s*\n.*?(?=^## |\Z)", "", stand,
                  flags=re.MULTILINE | re.DOTALL).rstrip()


def _ohne_eigene_duplikate(eintraege: list, schluessel: tuple[str, ...]) -> list:
    """Ein einzelner Pruefer-Aufruf wiederholt gelegentlich denselben Fund
    innerhalb der EIGENEN Antwort (z.B. wortgleiche fundstelle+vorschlag
    zweimal in einer JSON-Liste) - beobachtet beim Lektor auf einem echten
    Kapitel. Filtert das VOR der Weiterverarbeitung heraus, damit nicht
    zwei identische, oft gleichermassen nicht auffindbare Eintraege im
    Frontend nebeneinander auftauchen. Vergleicht nur die uebergebenen
    Attributnamen (z.B. ("fundstelle", "vorschlag")), nicht das ganze
    Objekt."""
    gesehen: set[tuple] = set()
    ergebnis = []
    for eintrag in eintraege:
        schluesselwert = tuple(getattr(eintrag, feld) for feld in schluessel)
        if schluesselwert in gesehen:
            continue
        gesehen.add(schluesselwert)
        ergebnis.append(eintrag)
    return ergebnis


def _ist_echte_korrektur(fundstelle: str, vorschlag: str | None) -> bool:
    """False, wenn "vorschlag" (nach Normalisierung von Leerraum) wortgleich
    mit "fundstelle" ist - beobachtet beim Lektor auf einem echten Kapitel:
    ueber die Haelfte der gemeldeten Funde schlug woertlich denselben Text
    als 'Korrektur' vor, obwohl die Persona explizit anweist, nur echte
    Verstoesse zu melden. Ein Prompt-Hinweis allein reicht dagegen nicht
    zuverlaessig - dieser Check filtert deterministisch, unabhaengig davon,
    ob sich das Modell an die Anweisung haelt."""
    if vorschlag is None:
        return True
    return " ".join(vorschlag.split()) != " ".join(fundstelle.split())


def _nur_umgestellt(fundstelle: str, vorschlag: str) -> bool:
    """True, wenn "vorschlag" aus denselben Buchstaben besteht wie "fundstelle"
    (ohne Satzzeichen, Leerraum und Gross-/Kleinschreibung), also hoechstens
    Woerter umstellt oder zusammenzieht. Eine reine Verb-Letzt-Korrektur darf
    nichts anderes tun - auch das Zusammenziehen eines getrennten Verbs ("drang
    ... ein" -> "eindrang") laesst die Buchstaben gleich. Realer Fund: der
    Satzbau-Pruefer wollte "als fuerchte sie" in "als sie fuerchtete" aendern
    und damit nicht nur die Stellung, sondern auch Modus und Zeit (aus
    "als ob sie fuerchte" wurde ein zeitliches "als") - die Persona verbietet
    das ausdruecklich, ein Prompt-Hinweis allein haelt das Modell aber nicht
    zuverlaessig davon ab."""
    def buchstaben(text: str) -> Counter:
        return Counter(c for c in text.casefold() if c.isalpha())
    return buchstaben(fundstelle) == buchstaben(vorschlag)


def _anachronismus_roh_befunde(kapiteltext: str, antwort_text: str) -> list[RoherBefund]:
    try:
        antwort = AnachronismusAntwortLLM.model_validate_json(antwort_text)
    except ValidationError:
        return [RoherBefund(
            kategorie="anachronismus", fundstelle="", sicherheit="gering", vorschlag=None,
            beschreibung="Antwort des Anachronismus-/Stimmigkeits-Pruefers konnte nicht gelesen werden (kein gueltiges JSON).",
            start=None, end=None,
        )]
    ergebnis = []
    for eintrag in _ohne_eigene_duplikate(antwort.befunde, ("fundstelle", "vorschlag")):
        vorschlag = eintrag.vorschlag
        if vorschlag and vorschlag_verdaechtig(eintrag.fundstelle, vorschlag):
            vorschlag = None
        if not _ist_echte_korrektur(eintrag.fundstelle, vorschlag):
            continue
        bereich = finde_fundstelle(kapiteltext, eintrag.fundstelle)
        if vorschlag and bereich and vorschlag_dupliziert_kontext(kapiteltext, bereich[0], bereich[1], vorschlag):
            vorschlag = None
        ergebnis.append(RoherBefund(
            kategorie=eintrag.kategorie,
            fundstelle=eintrag.fundstelle,
            beschreibung=eintrag.problem,
            sicherheit=eintrag.sicherheit,
            vorschlag=vorschlag,
            start=bereich[0] if bereich else None,
            end=bereich[1] if bereich else None,
        ))
    return ergebnis


def _kontinuitaet_roh_befunde(kapiteltext: str, antwort_text: str) -> list[RoherBefund]:
    try:
        antwort = KontinuitaetAntwortLLM.model_validate_json(antwort_text)
    except ValidationError:
        return [RoherBefund(
            kategorie="kontinuitaet", fundstelle="", sicherheit=None, vorschlag=None,
            beschreibung="Antwort des Kontinuitaets-Pruefers konnte nicht gelesen werden (kein gueltiges JSON).",
            start=None, end=None,
        )]
    ergebnis = []
    for eintrag in _ohne_eigene_duplikate(antwort.befunde, ("zitat", "vorschlag")):
        vorschlag = None if eintrag.unsicher else eintrag.vorschlag
        if vorschlag and vorschlag_verdaechtig(eintrag.zitat, vorschlag):
            vorschlag = None
        if not _ist_echte_korrektur(eintrag.zitat, vorschlag):
            continue
        bereich = finde_fundstelle(kapiteltext, eintrag.zitat)
        if vorschlag and bereich and vorschlag_dupliziert_kontext(kapiteltext, bereich[0], bereich[1], vorschlag):
            vorschlag = None
        beschreibung = eintrag.widerspruch
        if eintrag.beleg:
            beschreibung += f" (Beleg: {eintrag.beleg})"
        ergebnis.append(RoherBefund(
            kategorie="kontinuitaet",
            fundstelle=eintrag.zitat,
            beschreibung=beschreibung,
            sicherheit=None,
            vorschlag=vorschlag,
            start=bereich[0] if bereich else None,
            end=bereich[1] if bereich else None,
        ))
    return ergebnis


def _lektor_roh_befunde(kapiteltext: str, antwort_text: str) -> list[RoherBefund]:
    try:
        antwort = LektorAntwortLLM.model_validate_json(antwort_text)
    except ValidationError:
        return [RoherBefund(
            kategorie="lektorat", fundstelle="", sicherheit="hoch", vorschlag=None,
            beschreibung="Antwort des Lektors konnte nicht gelesen werden (kein gueltiges JSON).",
            start=None, end=None,
        )]
    ergebnis = []
    for eintrag in _ohne_eigene_duplikate(antwort.befunde, ("fundstelle", "vorschlag")):
        vorschlag = eintrag.vorschlag
        if vorschlag and vorschlag_verdaechtig(eintrag.fundstelle, vorschlag):
            vorschlag = None
        if not _ist_echte_korrektur(eintrag.fundstelle, vorschlag):
            continue
        bereich = finde_fundstelle(kapiteltext, eintrag.fundstelle)
        if vorschlag and bereich and vorschlag_dupliziert_kontext(kapiteltext, bereich[0], bereich[1], vorschlag):
            vorschlag = None
        ergebnis.append(RoherBefund(
            kategorie="lektorat",
            fundstelle=eintrag.fundstelle,
            beschreibung=eintrag.problem,
            # Lektor meldet laut Persona nur, was er auch sicher als echten
            # Duden-Verstoss erkennt (kein Sicherheits-Feld im Modell noetig,
            # anders als bei Anachronismus/Stimmigkeit) - daher konstant
            # "hoch", damit die Merge-Logik es wie die anderen "hoch"-Funde
            # behandelt.
            sicherheit="hoch",
            vorschlag=vorschlag,
            start=bereich[0] if bereich else None,
            end=bereich[1] if bereich else None,
        ))
    return ergebnis


def _satzbau_roh_befunde(kapiteltext: str, antwort_text: str) -> list[RoherBefund]:
    """Dediziert eigener, schmaler Pruefer NUR fuer Verb-Letzt-Stellung in
    Nebensaetzen (Rolle "satzbau", siehe rollen.py) - dieselbe Antwort-Form
    wie beim Lektor, deshalb dasselbe Pydantic-Schema (LektorAntwortLLM).
    Kategorie bewusst ebenfalls "lektorat", damit sich ein hier gefundener
    Fund nahtlos ins bestehende Lektorat-Farbschema/-Merge einreiht, statt
    eine eigene, dem Nutzer neu zu erklaerende Kategorie zu brauchen."""
    try:
        antwort = LektorAntwortLLM.model_validate_json(antwort_text)
    except ValidationError:
        return [RoherBefund(
            kategorie="lektorat", fundstelle="", sicherheit="hoch", vorschlag=None,
            beschreibung="Antwort des Satzbau-Pruefers konnte nicht gelesen werden (kein gueltiges JSON).",
            start=None, end=None,
        )]
    ergebnis = []
    for eintrag in _ohne_eigene_duplikate(antwort.befunde, ("fundstelle", "vorschlag")):
        vorschlag = eintrag.vorschlag
        if vorschlag and vorschlag_verdaechtig(eintrag.fundstelle, vorschlag):
            vorschlag = None
        beschreibung = eintrag.problem
        # Reine Verb-Letzt-Korrekturen stellen nur um. Aendert der Vorschlag
        # Buchstaben (andere Verbform/Zeit/Wortwahl), ist er nicht mehr nur die
        # eine Regel dieses Pruefers - der Fund bleibt, aber ohne Ein-Klick-Ersatz.
        if vorschlag and not _nur_umgestellt(eintrag.fundstelle, vorschlag):
            vorschlag = None
            beschreibung += " (kein Vorschlag: die Korrektur hätte Wortformen verändert)"
        if not _ist_echte_korrektur(eintrag.fundstelle, vorschlag):
            continue
        bereich = finde_fundstelle(kapiteltext, eintrag.fundstelle)
        if vorschlag and bereich and vorschlag_dupliziert_kontext(kapiteltext, bereich[0], bereich[1], vorschlag):
            vorschlag = None
        ergebnis.append(RoherBefund(
            kategorie="lektorat",
            fundstelle=eintrag.fundstelle,
            beschreibung=beschreibung,
            sicherheit="hoch",
            vorschlag=vorschlag,
            start=bereich[0] if bereich else None,
            end=bereich[1] if bereich else None,
        ))
    return ergebnis


def _zeichensetzung_roh_befunde(kapiteltext: str) -> list[RoherBefund]:
    """Deterministisch erkennbare "Wort.Wort"-Stellen (fehlendes Leerzeichen
    nach Satzzeichen) als direkt uebernehmbare Lektorat-Funde - typische
    Folge einer verrutschten Pruefer-Ersetzung, die der LLM-Lektor
    regelmaessig uebersieht (Vorfall "Die-Bibliothek-der-verborgenen-
    Kapitel", Kapitel 2). Anders als h.zeichensetzung_pruefen() (das beim
    Schreiben nur einen Hinweis-Finding erzeugt) laeuft das hier IM
    /pruefen-Weg mit, damit die Stelle im Tab "Prüfen & Anwenden" mit
    Ein-Klick-Vorschlag ("… Die" statt "…Die") auftaucht. Kein KI-Aufruf."""
    ergebnis: list[RoherBefund] = []
    gesehen: set[str] = set()
    for m in h._FEHLENDES_LEERZEICHEN_MUSTER.finditer(kapiteltext):
        fundstelle = m.group(0)
        if fundstelle in gesehen:
            continue
        gesehen.add(fundstelle)
        # Leerzeichen genau an der Satzzeichen-Grenze einfuegen.
        bruch = re.search(r"[.!?]", fundstelle)
        assert bruch is not None
        vorschlag = fundstelle[: bruch.end()] + " " + fundstelle[bruch.end():]
        ergebnis.append(RoherBefund(
            kategorie="lektorat",
            fundstelle=fundstelle,
            beschreibung="Nach dem Satzzeichen fehlt ein Leerzeichen.",
            sicherheit="hoch",
            vorschlag=vorschlag,
            start=m.start(),
            end=m.end(),
        ))
    return ergebnis


# Epochenuebergreifende Regeln, die fuer JEDEN Autor gelten - bewusst hier und
# nicht in den einzelnen epochen/*/autor.txt (die nur neuen Projekten
# zugutekaemen und sonst in jeder Epoche einzeln gepflegt werden muessten).
AUTOR_ALLGEMEINE_REGELN = """## Wörtliche Rede: gesprochene Zeitformen (gilt immer)
Der Erzähltext steht im Präteritum. Wörtliche Rede steht dagegen IMMER in
gesprochenen Zeitformen: Präsens für Gegenwärtiges, Perfekt für Vergangenes,
Präsens oder Futur für Künftiges. Das Erzähl-Präteritum gehört NICHT zwischen
die Anführungszeichen. Nur Hilfs- und Modalverben (war, hatte, konnte, wollte,
musste, sollte) bleiben auch in der Rede im Präteritum.
FALSCH:  „Die Stadtwachen retteten mich.“  „Ich hoffte, dass ihr glücklich werdet.“
RICHTIG: „Die Stadtwachen haben mich gerettet.“  „Ich hoffe, dass ihr glücklich werdet.“
FALSCH:  „Sie hatte eine schwere Zeit hinter sich und brauchte unsere Hilfe.“
RICHTIG: „Sie hat eine schwere Zeit hinter sich und braucht unsere Hilfe.“

## Keine Wiederholung, Anrede des Gesindes, Planungssprache (gilt immer)
- Die CHRONIK und der Stand listen, was schon erzählt wurde. Erzähle keine dieser
  Szenen, Gespräche oder Offenbarungen noch einmal. Eine Figur fragt nie nach
  etwas, das sie laut Chronik/Stand schon weiß (z.B. Gretes Herkunft).
- Dieselbe Szenerie oder Tätigkeit (z.B. "Grete faltet Wäsche") nicht in mehreren
  Kapiteln als Aufhänger wiederholen. Die Tätigkeit muss zum Ort passen: im Saal
  oder bei einem Gespräch arbeitet eine Magd nicht nebenher.
- Der Zeitbezug am Kapitelanfang bezieht sich nur auf die LETZTE Szene des
  Vorkapitels (siehe ANSCHLUSS), nicht auf eine ältere, auch wenn sie
  wichtiger war.
- Höhergestellte sprechen Gesinde (Köchin, Magd, Knecht) mit Vornamen und "du"
  an, nie mit "Herrin", "Meisterin" oder "Ihr".
- Die Felder des Kapitelplans sind Stichpunkte für dich, keine Formulierungen:
  übernimm keinen Satz wörtlich, erzähle die Handlung in eigenen Worten.
- Nenne weder "Mittelalter" noch "Hochmittelalter" noch Fachbegriffe wie
  "Dreiständeordnung" in Erzähltext oder Rede; Figuren kennen ihre Epoche nicht
  als solche.

## Namen und Nebenfiguren (gilt immer)
Verwende ausschließlich die Namen aus Geruest und Stand, exakt in dieser
Schreibweise. Eine Figur heißt im ganzen Kapitel gleich; vertausche oder
erfinde keine Namen für Hauptfiguren. Erfinde keine neue Nebenfigur, wenn eine
bereits vorhandene Figur die Rolle erfüllen kann (Vertrauensperson, Bote,
Wache, Retter, Begleiter). Eine neue Nebenfigur nur, wenn die Handlung sie
zwingend braucht; sie bleibt dann im ganzen Kapitel unter demselben Namen.

## Rollen, Wiederkehr und Auftritte von Nebenfiguren (gilt immer)
- Kirchliche Amtshandlungen (Trauung, Taufe, Segen, Beichte, Letzte Ölung,
  Begräbnis) führt IMMER ein Geistlicher aus (Pfarrer, Priester, Pater). Nie
  eine Hebamme, Köchin, Heilerin oder ein Handwerker. Steht im Kapitelplan eine
  Nebenfigur ohne Beruf als "Zeugin/Unterstützerin", gibst du ihr keine
  Amtsrolle, die ihr nicht zusteht; die Amtshandlung übernimmt dann ein
  Pfarrer, den du kurz einführst.
- Eine Nebenfigur, die der Plan oder der Stand mit einem Beruf nennt, behält
  diesen Beruf und ihre Befugnisse. Gib einer Nebenfigur keinen neuen Beruf.
- Eine Nebenfigur, die du selbst einführst (z.B. ein Bäcker), tritt höchstens
  EINMAL pro Geschichte auf, um die Handlung zu unterbrechen oder etwas zu
  bringen, und nur, wenn der Plan es verlangt. Sie kommt nicht in jedem Kapitel
  wieder mit demselben Anliegen. Eine Unterbrechung einer Liebesszene durch
  Besuch oder Klopfen ist kein Stilmittel für jedes Kapitel.
- Aufträge und Lieferungen folgen einer klaren Logik: Der Handwerker fertigt
  oder repariert, der Auftraggeber bringt das Rohmaterial oder das defekte
  Stück und holt das fertige Stück ab. Bringt jemand etwas, holt er es nicht
  zugleich ab. Benenne Gegenstände konkret (Ofentür, Backschieber, Schürhaken,
  Hufeisen), nie als Sammelwort wie "Eisen" oder "Zeug".

## Szenen- und Ortslogik (gilt immer)
- Verlässt eine Figur die Szene oder den Raum ("Ich muss zurück zur Arbeit",
  "Mit diesen Worten verließ er die Küche"), ist sie danach NICHT mehr
  anwesend: Sie spricht nicht, handelt nicht und wird nicht beschrieben, bis
  ein Satz ihre Rückkehr erzählt ("Daniel kam zurück ..."). Eine Figur, die
  sich verabschiedet hat, erklärt nicht im nächsten Absatz weiter.
- Ein Szenenwechsel steht im Text ausdrücklich da (Ortswechsel, Zeitsprung),
  nie durch bloßes Weiterreden am neuen Ort.

## Vollständige Sätze (gilt immer)
Jeder Satz hat Subjekt und Prädikat und eine zusammenhängende Satzstellung.
Keine abgebrochenen Satzanfänge, keine doppelten Satzteile ("Und du bist das
Mädchen... Und du bist das Mädchen"), keine eingeschobenen Fragmente.
Prüfe vor der Ausgabe jede wörtliche Rede auf Anführungszeichen, die geöffnet
und wieder geschlossen werden.

## Abgenutzte Gefühls-Wörter (gilt immer)
"Sicherheit", "Geborgenheit", "Angst", "Hoffnung" und "Vertrauen" sind
abstrakte Gefühlswörter. Benutze jedes davon höchstens einmal pro Kapitel und
zeige das Gefühl lieber durch eine konkrete Handlung. Erkläre nicht in jedem
Kapitel erneut, dass sich eine Figur sicher oder geborgen fühlt oder Angst vor
dem Urteil anderer hat; wenn der Stand oder die Chronik das schon festhält,
setze es voraus und erzähle etwas Neues."""


def _autor_system_prompt(projekt_root: Path) -> str:
    """Autor-Persona des Projekts plus die epochenuebergreifenden Regeln
    (AUTOR_ALLGEMEINE_REGELN) und optional die vom Nutzer gepflegten
    Stilproben (siehe app/core/projekt_dateien.py:stilproben_datei) -
    kurze Vorbild-Ausschnitte aus Geschichten, deren Sprache/Rhythmus/Ton
    gefallen haben, damit sich der Autor (Mistral, siehe rollen.py) beim
    Formulieren daran orientieren kann, ohne dass dafuer ein echtes
    Fine-Tuning noetig waere. Leeres oder fehlendes stilproben.md aendert
    nichts am Prompt."""
    persona = f"{pd.persona_lesen(projekt_root, 'autor')}\n\n{AUTOR_ALLGEMEINE_REGELN}"
    stilproben = pd.lies(pd.stilproben_datei(projekt_root / "projekt"), pflicht=False, ersatz="")
    if not stilproben.strip():
        return persona
    return (
        f"{persona}\n\n"
        f"## Stilproben (Vorbild für Sprache, NICHT für Inhalt)\n"
        f"Die folgenden Ausschnitte sind vom Nutzer ausgewählte Beispiele für "
        f"Wortwahl, Satzrhythmus und Ton, die gut funktioniert haben. "
        f"Orientiere dich beim Schreiben daran, wie hier erzählt wird. "
        f"Übernimm NICHT die konkreten Ereignisse, Namen, Figuren oder "
        f"Handlungen aus den Ausschnitten - dafür gelten ausschließlich "
        f"Geruest und Stand.\n\n{stilproben}"
    )


# Zielgroesse fuer die Satzbau-Abschnitte (siehe _text_in_abschnitte_teilen)
# - per Live-Test an der Mars-Fluesterns-Geschichte ermittelt: bei einem
# kompletten Kapitel (~6700 Zeichen) uebersah gemma4 den bekannten Verb-
# Letzt-Fehler zweimal reproduzierbar, bei einem kurzen 3-Satz-Testfall
# fand es ihn zuverlaessig. Kleinere Abschnitte statt des ganzen Kapitels
# sollen die Trefferquote erhoehen, auf Kosten mehrerer statt eines
# Ollama-Aufrufs fuer diese eine Rolle.
SATZBAU_ABSCHNITT_ZEICHEN = 1500
LEKTOR_ABSCHNITT_ZEICHEN = 2000
# Abgeschaltet seit 2026-12-23: in "Nina findet Heimat" fast nur Fehlalarme,
# eine falsche Umstellung landete im Text. Die Verbstellung prueft der Lektor mit.
SATZBAU_PRUEFER_AKTIV = False


def _text_in_abschnitte_teilen(text: str, ziel_zeichen: int = SATZBAU_ABSCHNITT_ZEICHEN) -> list[str]:
    """Teilt an Absatzgrenzen (Leerzeile) in Abschnitte von je bis zu
    ziel_zeichen Laenge - schneidet also nie mitten in einem Satz. Ein
    einzelner Absatz, der fuer sich schon laenger als ziel_zeichen ist,
    bleibt trotzdem als eigener (dann groesserer) Abschnitt erhalten, statt
    ihn zu zerreissen."""
    absaetze = [a for a in text.split("\n\n") if a.strip()]
    if not absaetze:
        return [text] if text.strip() else []

    abschnitte: list[str] = []
    aktuell: list[str] = []
    laenge = 0
    for absatz in absaetze:
        if aktuell and laenge + len(absatz) > ziel_zeichen:
            abschnitte.append("\n\n".join(aktuell))
            aktuell = []
            laenge = 0
        aktuell.append(absatz)
        laenge += len(absatz) + 2
    if aktuell:
        abschnitte.append("\n\n".join(aktuell))
    return abschnitte


# Eigener, fokussierter Anrede-Pruefer: der grosse Kontinuitaets-Pruefer
# uebersah in Kapitel 5 von Eine-unerwartete-Begegnung_v2 Ninas Wechsel
# zwischen "Ihr" und "du" (und Stefans "Herrin") trotz Regel in seiner
# Persona. Ein Aufruf nur zu dieser einen Frage ist zuverlaessiger. Die Persona
# steht bewusst im Code (nicht in app/data/personas), damit sie auch in
# bestehende Projekte mit Persona-Kopien wirkt. Antwortformat = Kontinuitaet.
ANREDE_PRUEFER_PERSONA = """Du prüfst ausschließlich die ANREDE zwischen Figuren in einem Kapitel.

Eingabe: die festgelegten Anrede-Konventionen der Geschichte und der Kapiteltext.
Jede Zeile der Konventionen sagt, wie Figur A zu Figur B spricht (z.B. "Ihr/Euch/Herr"
oder "du"). Das gilt unveränderlich für die gesamte Geschichte.

Gehe jede wörtliche Rede durch. Bestimme pro Äußerung, WER zu WEM spricht, und
vergleiche mit der Konvention für genau diese Richtung (A zu B ist NICHT B zu A).
Melde jede Äußerung, die davon abweicht:
- falsche Form (z.B. "dich", "du", "dein" statt "Euch", "Ihr", "Euer", oder umgekehrt),
- falsche Anredewörter (z.B. "Herrin", wenn die Konvention "du" verlangt),
- Mischformen im selben Satz oder Absatz.
Rede über eine dritte Person oder bloße Erzählung ist KEINE Anrede. Melde nichts,
was der Konvention entspricht, und erfinde keine Regeln, die nicht dort stehen.

Antwort ausschließlich als JSON:
{"befunde": [{"zitat": "<wörtlich aus dem Kapitel, der kürzeste Satzteil mit dem Fehler, nach Möglichkeit ganze Äußerung>",
"widerspruch": "<wer spricht zu wem; verlangt wird X, steht dort Y>",
"beleg": "<die passende Konventionszeile>",
"unsicher": false,
"vorschlag": "<das zitat, nur mit korrigierter Anrede, sonst unverändert>"}]}
Der "vorschlag" muss das Zitat in derselben Länge mit richtig gebeugter Anrede
wiedergeben (Ihr/Euch/Euer bzw. du/dich/dein). Ist nichts falsch: {"befunde": []}."""


ENGLISCH_KORREKTUR_PERSONA = """Du bist Lektor für deutsche Prosa. Im folgenden Satz hat sich versehentlich
Englisch eingeschlichen. Gib den Satz vollständig auf Deutsch zurück: Ersetze nur die
englischen Wörter oder Satzteile durch passende deutsche, alles andere (Namen, Satzzeichen,
Anführungszeichen, Wortstellung der deutschen Teile) bleibt unverändert. Anführungszeichen,
die im Satz stehen (z.B. „ und “), MUSST du genau so beibehalten; setze nur keine neuen um
den ganzen Satz. Antworte NUR mit dem korrigierten Satz, ohne Erklärung.
Beispiel: „Good morning, Miss“, sagte sie. -> „Guten Morgen, Fräulein“, sagte sie."""
ENGLISCH_KORREKTUR_MAX_SAETZE = 12


async def _englisch_vorschlaege_fuellen(
    settings: Settings, base_url: str, funde: list[RoherBefund],
) -> list[RoherBefund]:
    """Stufe 2 der Englisch-Erkennung (sprachregeln.englisch_roh_befunde): laesst die
    KI nur die betroffenen Saetze ins Deutsche setzen. Ein ungueltiger Ersatz bleibt
    None (Fund ohne Vorschlag, der Nutzer entscheidet). Mehr als
    ENGLISCH_KORREKTUR_MAX_SAETZE Funde deuten auf echten Sprachdrift - dann wird
    nichts automatisch ersetzt."""
    englisch = [f for f in funde if f.beschreibung.startswith("Englische(s) Wort")]
    if not englisch or len(englisch) > ENGLISCH_KORREKTUR_MAX_SAETZE:
        return funde
    for fund in englisch:
        try:
            antwort, _ = await _sammle_stream(
                settings, base_url, "lektor", ENGLISCH_KORREKTUR_PERSONA, fund.fundstelle,
            )
        except Exception:  # KI nicht erreichbar etc.: Fund bleibt ohne Vorschlag
            logging.getLogger(__name__).warning("Englisch-Korrektur fehlgeschlagen", exc_info=True)
            continue
        if sprachregeln.englisch_vorschlag_gueltig(fund.fundstelle, antwort):
            fund.vorschlag = antwort.strip()
    return funde


async def _pruefe_kapitel(settings: Settings, projekt: Path, base_url: str, n: int, kapiteltext: str,
                           zusatzhinweis: str = "", nur_lektorat: bool = False) -> BefundeAntwort:
    """`nur_lektorat`: Abschluss-Nachlauf des Automatikmodus - nur Lektor,
    LanguageTool und Zeichensetzung, ohne die inhaltlichen Pruefer. Das
    Ergebnis wird NICHT als befunde_NN.json gespeichert (sonst gingen die dort
    noch offenen Funde der vollen Pruefung verloren)."""
    geruest_text = pd.lies(pd.geruest_datei(projekt))
    verbote = pd.lies(pd.verbotsliste_datei(projekt), pflicht=False, ersatz="")
    vorher = pd.lies(pd.stand_datei(projekt, n - 1), pflicht=False,
                      ersatz="(Kein vorheriger Stand vorhanden. Dies ist das erste Kapitel.)")
    jahr = g.jahr_fuer_kapitel_erkennen(geruest_text, n)
    chronik_text = chronik_lesen(projekt, n - 1)
    chronik_pruefer_block = (
        "\n\n=== CHRONIK DER BISHERIGEN KAPITEL (schon erzählt) ===\n" + chronik_text
        + "\nMelde als Kontinuitätsfehler: eine Szene/Offenbarung, die hier schon erzählt wurde "
        "und im neuen Kapitel erneut (oder als unbekannt) auftaucht, sowie einen Zeitbezug "
        "auf eine ältere Szene, obwohl danach weitere Begegnungen stattfanden."
        if chronik_text else ""
    )
    nebenstrang = g.nebenstrang_abschnitt_erkennen(geruest_text)
    nebenstrang_block = (
        f"\n\n=== GEPLANTER NEBENSTRANG (gesamtes Geruest, nicht nur dieses "
        f"Kapitel) ===\n{nebenstrang}" if nebenstrang else ""
    )
    figuren = g.figuren_abschnitt_erkennen(geruest_text)
    figuren_block = (
        f"\n\n=== FIGUREN-REFERENZ (Namen und Titel laut Geruest) ===\n{figuren}"
        if figuren else ""
    )
    figurennamen = g.figurennamen_erkennen(geruest_text)
    namen_block = (
        "\n\n=== FIGURENNAMEN (vom Autor festgelegt - NIE als anachronistisch "
        "beanstanden, NIE umbenennen) ===\n" + ", ".join(figurennamen)
        if figurennamen else ""
    )
    vergangene_zeit = g.vergangene_zeit_fuer_kapitel_erkennen(geruest_text, n)
    vergangene_zeit_block = (
        f"\n\n=== GEPLANTE VERGANGENE ZEIT SEIT DEM VORIGEN KAPITEL ===\n{vergangene_zeit}"
        if vergangene_zeit else ""
    )
    zusatzhinweis_block = (
        f"\n\n=== ZUSÄTZLICHER HINWEIS FÜR DIESEN VERSUCH ===\n{zusatzhinweis}"
        if zusatzhinweis else ""
    )
    # Aktiviert den Abschluss-Check in pruefer_kontinuitaet.txt: nur beim
    # letzten geplanten Kapitel soll der Pruefer gezielt gegen "Offene
    # Faeden" und den Nebenstrang abgleichen, statt bei jedem Kapitel ein
    # fehlendes Happy End zu vermuten.
    letztes = g.letztes_geplantes_kapitel(geruest_text)
    letztes_kapitel_block = (
        "\n\n=== DIES IST DAS LETZTE GEPLANTE KAPITEL ===\n"
        "Fuehre zusaetzlich den Abschluss-Check aus."
        if letztes and n == letztes else ""
    )

    # Anachronismus/Kontinuitaet/Lektor bekommen weiterhin je EINEN Aufruf
    # mit dem ganzen Kapitel. Satzbau bekommt dagegen mehrere Aufrufe, je
    # einen pro Textabschnitt (siehe _text_in_abschnitte_teilen) - ein
    # Live-Test zeigte, dass gemma4 bei einem kompletten, mehrere tausend
    # Zeichen langen Kapitel nicht mehr jeden Nebensatz zuverlaessig prueft,
    # bei kuerzeren Abschnitten aber doch. Alle Aufrufe (fest + pro Abschnitt)
    # laufen in einem gemeinsamen asyncio.gather, um die Wartezeit pro
    # Kapitel zu verkuerzen. "format=json" erzwingt eine strukturierte
    # Antwort, die deterministisch geparst werden kann statt
    # freiformuliertes Markdown/Fliesstext zu interpretieren.
    anrede = g.anrede_abschnitt_erkennen(geruest_text)

    uebersprungen: list[str] = []

    async def _pruefer(name: str, aufruf) -> tuple[str | None, dict]:
        # Faehrt sich EIN Pruefer in Wiederholungen fest (auch nach dem zweiten
        # Versuch in sammle_antwort), faellt nur diese Pruefung aus. Frueher
        # scheiterte die ganze Pruefung, und der Automatikmodus schrieb das
        # fertige Kapitel neu (Lauf 2026-12-22, Kapitel 3). Andere Fehler
        # (Ollama nicht erreichbar usw.) brechen weiterhin ab.
        try:
            return await aufruf
        except HTTPException as e:
            if "token repeat limit" not in str(e.detail):
                raise
            logging.getLogger(__name__).warning("Kapitel %s: %s uebersprungen: %s", n, name, e.detail)
            uebersprungen.append(name)
            return None, {}

    def _anrede_aufrufe():
        # Erst beim Aufruf erzeugt, damit im nur_lektorat-Zweig keine nie
        # erwartete Coroutine entsteht.
        if not anrede:
            return []
        return [_pruefer("Anrede-Prüfer", _sammle_stream(
            settings, base_url, "kontinuitaet", ANREDE_PRUEFER_PERSONA,
            f"=== ANREDE-KONVENTIONEN ===\n{anrede}\n\n=== KAPITELTEXT ===\n{kapiteltext}",
            format="json",
        ))]

    satzbau_persona = pd.persona_lesen(projekt.parent, "pruefer_satzbau")
    satzbau_abschnitte = _text_in_abschnitte_teilen(kapiteltext) if SATZBAU_PRUEFER_AKTIV else []

    # Lektor wie Satzbau in Abschnitten (siehe SATZBAU_ABSCHNITT_ZEICHEN): ein
    # Aufruf ueber das ganze Kapitel uebersah auf einem echten Projekt
    # Numerusfehler ("kehrte Daniel und Larissa"), "als ob"+Indikativ und
    # Altschreibung. Statt des ganzen Geruests nur die Figurenreferenz - sie
    # reicht fuer Namen/Stand und haelt jeden Abschnitts-Aufruf kurz.
    lektor_persona = pd.persona_lesen(projekt.parent, "lektor")
    lektor_kontext = figuren or geruest_text[:3000]
    lektor_abschnitte = _text_in_abschnitte_teilen(kapiteltext, LEKTOR_ABSCHNITT_ZEICHEN)

    def _lektor_aufrufe():
        return [
            _pruefer(f"Lektor (Abschnitt {i})", _sammle_stream(
                settings, base_url, "lektor", lektor_persona,
                f"=== FIGUREN / GERUEST (nur Referenz) ===\n{lektor_kontext}\n\n=== KAPITELTEXT (Abschnitt) ===\n{abschnitt}",
                format="json",
            ))
            for i, abschnitt in enumerate(lektor_abschnitte, 1)
        ]
    # Deterministische Regeln fuer Fehler, die der LLM-Lektor nachweislich
    # uebersieht (siehe app/core/sprachregeln.py) - ohne KI-Aufruf.
    regel_funde = (
        sprachregeln.numerus_roh_befunde(kapiteltext, set(re.findall(r"[A-ZÄÖÜ][a-zäöüß]{2,}", figuren or "")))
        + sprachregeln.altschreibung_roh_befunde(kapiteltext)
        + sprachregeln.spezies_numerus_roh_befunde(kapiteltext)
        + sprachregeln.als_ob_roh_befunde(kapiteltext)
        + sprachregeln.englisch_roh_befunde(kapiteltext)
    )
    regel_funde = await _englisch_vorschlaege_fuellen(settings, base_url, regel_funde)
    if nur_lektorat:
        *lektor_antworten, languagetool_funde = await asyncio.gather(
            *_lektor_aufrufe(), lt.grammatik_befunde(kapiteltext, settings.languagetool_url),
        )
        roh_befunde = []
        for (lektor_text, _) in lektor_antworten:
            if lektor_text is not None:
                roh_befunde += _lektor_roh_befunde(kapiteltext, lektor_text)
        roh_befunde += languagetool_funde + regel_funde
        roh_befunde += _zeichensetzung_roh_befunde(kapiteltext)
    else:
        ergebnisse = await asyncio.gather(
            _pruefer("Anachronismus-Prüfer", _sammle_stream(
                settings, base_url, "anachronismus", pd.persona_lesen(projekt.parent, "pruefer_anachronismus"),
                f"JAHR: {jahr}\n\n=== VERBOTSLISTE ===\n{verbote}{namen_block}\n\n=== KAPITELTEXT ===\n{kapiteltext}",
                format="json",
            )),
            _pruefer("Kontinuitäts-Prüfer", _sammle_stream(
                settings, base_url, "kontinuitaet", pd.persona_lesen(projekt.parent, "pruefer_kontinuitaet"),
                f"=== STAND NACH DEM VORIGEN KAPITEL ===\n{vorher}{chronik_pruefer_block}{nebenstrang_block}{figuren_block}{vergangene_zeit_block}\n\n"
                f"=== NEUES KAPITEL {n} ===\n{kapiteltext}{zusatzhinweis_block}{letztes_kapitel_block}",
                format="json",
            )),
            lt.grammatik_befunde(kapiteltext, settings.languagetool_url),
            *_lektor_aufrufe(),
            *[
                _pruefer(f"Satzbau-Prüfer (Abschnitt {i})", _sammle_stream(
                    settings, base_url, "satzbau", satzbau_persona,
                    f"=== KAPITELTEXT ===\n{abschnitt}",
                    format="json",
                ))
                for i, abschnitt in enumerate(satzbau_abschnitte, 1)
            ],
            *_anrede_aufrufe(),
        )
        (anachronismen_text, _), (kontinuitaet_text, _) = ergebnisse[:2]
        languagetool_funde = ergebnisse[2]
        lektor_antworten = ergebnisse[3:3 + len(lektor_abschnitte)]
        rest = ergebnisse[3 + len(lektor_abschnitte):]
        satzbau_antworten = rest[:len(satzbau_abschnitte)]
        anrede_antworten = rest[len(satzbau_abschnitte):]

        roh_befunde = languagetool_funde + regel_funde
        if anachronismen_text is not None:
            roh_befunde = _anachronismus_roh_befunde(kapiteltext, anachronismen_text) + roh_befunde
        for text in [kontinuitaet_text] + [t for (t, _) in anrede_antworten]:
            if text is not None:
                roh_befunde += _kontinuitaet_roh_befunde(kapiteltext, text)
        for (lektor_text, _) in lektor_antworten:
            if lektor_text is not None:
                roh_befunde += _lektor_roh_befunde(kapiteltext, lektor_text)
        for (satzbau_text, _) in satzbau_antworten:
            if satzbau_text is not None:
                roh_befunde += _satzbau_roh_befunde(kapiteltext, satzbau_text)
        roh_befunde += _zeichensetzung_roh_befunde(kapiteltext)
    # Zusaetzlich zur Deduplizierung INNERHALB jeder einzelnen Pruefer-
    # Antwort (siehe _ohne_eigene_duplikate) hier noch ein Durchgang UEBER
    # alle Quellen hinweg - relevant seit Satzbau in mehreren Abschnitten
    # laeuft: verschiedene Abschnitte (oder Satzbau und Lektor) koennten
    # sonst denselben Fund doppelt melden, wenn sich Text ueberschneidet
    # oder derselbe Satz wortgleich mehrfach im Kapitel vorkommt.
    roh_befunde = _ohne_eigene_duplikate(roh_befunde, ("kategorie", "fundstelle", "vorschlag"))
    # Funde, die der Nutzer ueber den "Ablehnen"-Button im Tab
    # "Pruefen & Anwenden" bereits als "kein Fehler" markiert hat (z.B. eine
    # bewusste Kanon-Abweichung in einer FanFic-Epoche), sollen bei einer
    # erneuten Pruefung nicht wieder auftauchen - siehe
    # app/core/befunde_ablehnung.py.
    roh_befunde = befunde_ablehnung.herausfiltern(projekt, roh_befunde)
    # Namen der Figuren sind Vorgabe des Geruests: kein Pruefer darf sie
    # umbenennen (Vorfall Nina -> Adelheid, siehe figurennamen_schuetzen).
    roh_befunde = figurennamen_schuetzen(roh_befunde, figurennamen)
    befunde = [Befund(**b) for b in befunde_zusammenfuehren(kapiteltext, roh_befunde)]

    antwort = BefundeAntwort(
        kapitel=n, erzeugt_am=time.strftime("%Y-%m-%d %H:%M"), jahr=jahr, befunde=befunde,
        quelltext_sha256=hashlib.sha256(kapiteltext.encode("utf-8")).hexdigest(),
        uebersprungene_pruefungen=uebersprungen,
    )
    if not nur_lektorat:
        pd.schreib(pd.befunde_datei(projekt, n), antwort.model_dump_json(indent=2))
    return antwort


def _kapitel_befunde_neu_verankern(
    projekt: Path, n: int, befunde_antwort: BefundeAntwort,
    protokoll_eintraege: list[dict[str, Any]], korrigiert: str,
) -> None:
    """Nach automatik.befunde_anwenden(): die in `befunde_antwort` (und damit
    in der zuletzt von _pruefe_kapitel geschriebenen befunde_NN.json)
    gespeicherten start/end-Offsets der NICHT angewendeten (uebersprungenen)
    Funde stimmen nicht mehr, sobald mindestens eine ANDERE Korrektur im
    selben Kapitel VOR ihnen im Text angewendet wurde - befunde_anwenden()
    spleisst zwar absteigend nach start, um die Offsets noch nicht
    verarbeiteter Funde beim Splicen selbst gueltig zu halten, schreibt die
    dabei entstehenden Verschiebungen aber nirgends zurueck in die einzelnen
    Fund-Objekte. Ohne Neuverankerung zeigt die auf der Platte liegende
    befunde_NN.json weiterhin auf die alten (jetzt falschen) Stellen - der
    Anker-Check im Frontend (befundReview.ts: exakter Textvergleich an
    start/end) erkennt genau das als Mismatch und behandelt den Fund als
    "verwaist" -> er verschwindet unsichtbar aus dem Tab "Pruefen & Anwenden",
    obwohl er inhaltlich noch offen ist (Live-Fund 2026-09-02,
    "Das-Recht-des-Samurais": Kapitel 4/6 zeigten trotz echter offener Funde
    "nichts Neues" im Tab). Sucht die neue Position jedes uebersprungenen
    Funds per finde_fundstelle() im korrigierten Text (der Zitat-Text selbst
    aendert sich durchs Verschieben nicht) und schreibt eine aktualisierte
    befunde_NN.json - NUR die noch offenen (uebersprungenen) Funde, mit
    frischem quelltext_sha256 gegen `korrigiert`. Nur aufrufen, wenn sich der
    Text durch das Anwenden tatsaechlich veraendert hat (sonst sind die
    urspruenglichen Offsets ohnehin noch gueltig)."""
    uebersprungene_ids = {
        eintrag["id"] for eintrag in protokoll_eintraege
        if eintrag["art"] == "uebersprungen" and eintrag.get("id") is not None
    }
    offene_befunde = befunde_neu_verankern(
        korrigiert, [b for b in befunde_antwort.befunde if b.id in uebersprungene_ids],
    )

    aktualisiert = befunde_antwort.model_copy(update={
        "erzeugt_am": time.strftime("%Y-%m-%d %H:%M"),
        "befunde": offene_befunde,
        "quelltext_sha256": hashlib.sha256(korrigiert.encode("utf-8")).hexdigest(),
    })
    pd.schreib(pd.befunde_datei(projekt, n), aktualisiert.model_dump_json(indent=2))


async def _stand_ausfuehren(settings: Settings, projekt_root: Path, base_url: str, n: int) -> tuple[str, bool]:
    projekt = projekt_root / "projekt"
    kapiteltext = pd.lies(pd.kapitel_datei(projekt, n))
    vorher = pd.lies(pd.stand_datei(projekt, n - 1), pflicht=False,
                      ersatz="(Kein vorheriger Stand vorhanden.)")
    # Anrede laut Geruest verbindlich mitgeben: Der Chronist erfand sonst bei
    # jedem Paar "(Anrede: Sie)" (im Mittelalter falsch), der Kontinuitaets-
    # Pruefer hielt sich dann an diesen falschen Stand und meldete korrekte
    # "Ihr"-Anreden als Fehler.
    anrede = g.anrede_abschnitt_erkennen(pd.lies(pd.geruest_datei(projekt), pflicht=False, ersatz=""))
    anrede_block = (
        "=== ANREDE-KONVENTIONEN (verbindlich laut Geruest) ===\n"
        "Führe die Anrede je Figurenpaar im Abschnitt Beziehungen GENAU so, "
        "wie hier festgelegt. Erfinde keine eigene Anredeform.\n"
        f"{anrede}\n\n" if anrede else ""
    )
    stand_prompt = (
        f"=== BISHERIGER STAND ===\n{vorher}\n\n{anrede_block}=== KAPITEL {n} ===\n{kapiteltext}\n\n"
        f"=== AUFTRAG ===\nAktualisiere den Stand auf Kapitel {n}."
    )
    text, meta = await _sammle_stream(
        settings, base_url, "chronist", pd.persona_lesen(projekt_root, "chronist"), stand_prompt,
    )
    if meta.get("done_reason") == "length":
        # Abgeschnitten (frueher: 1024 Token, Abschnitte wie "Bereits erzaehlte
        # Ereignisse" fielen stillschweigend weg). Einmal mit grossem Limit wiederholen.
        logging.getLogger(__name__).warning("Stand Kapitel %s abgeschnitten - zweiter Versuch.", n)
        text, meta = await _sammle_stream(
            settings, base_url, "chronist", pd.persona_lesen(projekt_root, "chronist"),
            stand_prompt, ueberschreibe={"num_predict": 8192},
        )
    pd.schreib(pd.stand_datei(projekt, n), text)

    # Chronik: getrennter, nie verdichteter Kurzeintrag pro Kapitel. Ein Fehler
    # hier darf den Stand nicht verhindern.
    try:
        eintrag, _ = await _sammle_stream(
            settings, base_url, "chronist", CHRONIK_PERSONA,
            f"=== KAPITEL {n} ===\n{kapiteltext}", ueberschreibe={"num_predict": 800},
        )
        _chronik_eintrag_setzen(projekt, n, eintrag)
    except (HTTPException, OllamaFehler) as e:
        logging.getLogger(__name__).warning("Chronik fuer Kapitel %s nicht erstellt: %s", n, e)

    geruest_text = pd.lies(pd.geruest_datei(projekt), pflicht=False, ersatz="")
    letztes = g.letztes_geplantes_kapitel(geruest_text) if geruest_text else None
    vorhandene = pd.vorhandene_kapitel(projekt)
    auto_export = bool(letztes and n == letztes and len(vorhandene) >= letztes)
    if auto_export:
        _export_ausfuehren(projekt_root)
    return text, auto_export


def _export_ausfuehren(projekt_root: Path) -> str:
    """Schreibt die Gesamtdatei in den Story-Root (NICHT in den projekt/-
    Arbeitsdateien-Unterordner) - dort sollen nur Arbeitsdateien liegen,
    Exporte/Endergebnisse eine Ebene hoeher, siehe ToDo.md Deployment.
    Dateiname folgt dem aktuellen Projekttitel (= Ordnername), nicht mehr
    hartcodiert "gesamt.md"."""
    projekt = projekt_root / "projekt"
    kapitel = pd.vorhandene_kapitel(projekt)
    if not kapitel:
        raise HTTPException(404, "Keine Kapitel gefunden.")
    ganz = "\n\n".join(pd.lies(p) for p in kapitel)
    ziel = projekt_root / f"{projekt_root.name}.md"
    pd.schreib(ziel, ganz, force=True)
    # Altlast aus einer frueheren Version (fester Dateiname "gesamt.md")
    # aufraeumen, damit nicht zwei widerspruechliche Exporte nebeneinander
    # liegen bleiben.
    alte_datei = projekt_root / "gesamt.md"
    if alte_datei != ziel and alte_datei.exists():
        alte_datei.unlink()
    return ganz


async def _kapitel_schreiben_kern(
    settings: Settings, projekt_root: Path, base_url: str, n: int,
    zusatzhinweis: str, ssh_ziel_id: str | None, on_event: OnEvent,
) -> dict:
    """Kernlogik von Schreiben + Nachbearbeitung + Pruefen fuer EIN Kapitel,
    unabhaengig von der Uebertragung. `on_event` bekommt dieselben
    Ereignis-Dicts wie zuvor per websocket.send_json - der interaktive Pfad
    (ws_schreiben) leitet sie direkt an eine offene WebSocket weiter, der
    Automatikmodus (_automatik_lauf) haengt daraus lesbare Zeilen ins
    Status-Log (siehe _automatik_log_zeile). Wirft OllamaFehler/ValueError
    bei Fehlern - die Fehlerbehandlung bleibt bewusst beim jeweiligen
    Aufrufer (WebSocket-Fehlermeldung vs. Status-Datei), nicht hier."""
    projekt = projekt_root / "projekt"

    # Stand-Sicherstellung (siehe Schnittstellen-Uebersicht 5.14): fehlt
    # stand_(n-1).md, aber Kapitel n-1 existiert, wird er zuerst nachgeholt.
    if n > 1 and not pd.stand_datei(projekt, n - 1).exists():
        if not pd.kapitel_datei(projekt, n - 1).exists():
            raise ValueError(
                f"Weder stand_{n-1:02d}.md noch kapitel_{n-1:02d}.md "
                f"vorhanden - Kapitel müssen der Reihe nach geschrieben werden."
            )

    geruest_text = pd.lies(pd.geruest_datei(projekt))
    stufe = g.jugendschutz_stufe_erkennen(geruest_text)
    autor_rolle = g.autor_rolle_erkennen(geruest_text)
    ziel = g.kapitelplan_erkennen(geruest_text).get(n)
    kapitel_block = g.kapitel_block_erkennen(geruest_text, n)
    vorher = pd.lies(pd.stand_datei(projekt, n - 1), pflicht=False,
                      ersatz="(Kein vorheriger Stand. Dies ist das erste Kapitel.)")

    if n > 1 and not pd.stand_datei(projekt, n - 1).exists() \
            and pd.kapitel_datei(projekt, n - 1).exists():
        await on_event({"phase": "stand_nachholen", "typ": "start", "kapitel": n - 1})
        await _stand_ausfuehren(settings, projekt_root, base_url, n - 1)
        await on_event({"phase": "stand_nachholen", "typ": "done", "kapitel": n - 1})
        vorher = pd.lies(pd.stand_datei(projekt, n - 1))

    grenze = _grenze_block(geruest_text, n)

    def _figuren_hinweis(block: str | None) -> str:
        # Wer laut Plan NICHT anwesend ist, darf nicht auftreten (Live-Test: Daniel
        # oeffnete in Kap. 2 schon die Tuer, obwohl dort nur Hermine + Statisten stehen).
        figuren = zwei_aufruf.figuren_text(block)
        if not figuren:
            return ""
        return (
            f"\n\nANWESENDE FIGUREN in diesem Kapitel: {figuren}. Hauptfiguren, die hier "
            f"nicht genannt sind, treten NICHT auf: sie erscheinen nicht, sprechen nicht "
            f"und begegnen den anderen nicht - auch nicht am Kapitelende."
        )

    def _hinweis_fuer(block: str | None) -> str:
        return (
            f"\n\n=== NUR DIESES KAPITEL SCHREIBEN (Kapitel {n}) ===\n{block}\n\n"
            f"Bleibe ausschließlich in der oben für DIESES Kapitel beschriebenen "
            f"Stufe der Liebeshandlung. Verwende KEINE Ereignisse, keine Explizitheit "
            f"und keinen Beziehungsstand aus einem ANDEREN Kapitel des Gesamtplans.\n"
            f"Der \"Stand der Liebeshandlung\" ist eine OBERGRENZE, auch bei hoher "
            f"Jugendschutz-Stufe: Die Jugendschutz-Stufe bestimmt nur, WIE explizit "
            f"die Stufe erzählt wird, niemals, wie WEIT die Beziehung in diesem "
            f"Kapitel geht. Steht dort Kuss oder Verlangen, endet die Szene beim "
            f"Kuss bzw. bei Berührungen über der Kleidung (Unterbrechung, Innehalten, "
            f"Abschied) - KEIN Geschlechtsverkehr, KEIN Oralverkehr, kein Entkleiden "
            f"bis zur Nacktheit. Dieser Schritt bleibt dem Kapitel vorbehalten, "
            f"dessen Stand ihn ausdrücklich nennt."
            f"{_figuren_hinweis(block)}"
            f"{grenze}"
            if block else ""
        )

    zusatz_block = (
        f"\n\n=== ZUSÄTZLICHER HINWEIS FÜR DIESEN VERSUCH ===\n{zusatzhinweis}\n"
        f"Dieser Hinweis gilt nur für diesen einen Schreibversuch und hat "
        f"Vorrang, falls er einem Detail des Geruests widerspricht."
        if zusatzhinweis else ""
    )
    chronik = chronik_lesen(projekt, n - 1)
    chronik_block = (
        f"=== CHRONIK DER BISHERIGEN KAPITEL (bereits erzählt - nicht wiederholen) ===\n{chronik}\n\n"
        if chronik else ""
    )
    # Abgenutzte Gefuehlswoerter (Sicherheit/Geborgenheit/Angst ...) aus den
    # bisherigen Kapiteln - haengt am chronik_block, damit beide Haelften sie sehen.
    chronik_block += leitwoerter.hinweisblock(projekt, n - 1)
    anschluss = _anschluss_block(geruest_text, n)
    anschluss_block = f"{anschluss}\n\n" if anschluss else ""
    geruest_prompt = _geruest_fuer_autor(geruest_text, n)
    stand_prompt = _stand_ohne_ereignisliste(vorher) if chronik else vorher
    prompt_kopf = (
        f"=== STORY-GERUEST ===\n{geruest_prompt}\n\n"
        f"=== STAND NACH DEM VORIGEN KAPITEL ===\n{stand_prompt}\n\n"
    )

    # Zwei-Aufruf-Schreiben (siehe app/core/zwei_aufruf.py): lange Kapitel in zwei
    # Haelften, weil der Autor in EINEM Aufruf nur 600-900 statt ~1500 Woerter liefert.
    haelften = zwei_aufruf.haelften_bilden(kapitel_block, ziel)
    if haelften is None:
        zielsatz = f"Zielumfang: etwa {ziel} Wörter." if ziel else ""
        prompt_1 = (
            f"{prompt_kopf}{chronik_block}{anschluss_block}"
            f"=== AUFTRAG ===\nSchreibe Kapitel {n}. {zielsatz}\n"
            f"Gib ausschließlich den Kapiteltext aus.\n\n"
            f"{STUFE_DIREKTIVEN[stufe]}{_hinweis_fuer(kapitel_block)}{zusatz_block}"
        )
    else:
        prompt_1 = (
            f"{prompt_kopf}{chronik_block}{anschluss_block}"
            f"=== AUFTRAG ===\nSchreibe die ERSTE HÄLFTE von Kapitel {n} "
            f"(ca. {haelften.ziel_1} Wörter). Das Kapitel ist noch NICHT zu Ende: "
            f"Höre nach den unten genannten Ereignissen an einer offenen Stelle mitten "
            f"im Geschehen auf, ohne das Kapitel abzuschließen, ohne Fazit und ohne "
            f"Ausblick. Gib ausschließlich den Text aus.\n\n"
            f"{STUFE_DIREKTIVEN[stufe]}{_hinweis_fuer(haelften.block_1)}"
            f"\n\nVerwende KEINE Ereignisse aus der zweiten Hälfte dieses Kapitels."
            f"{zusatz_block}"
        )

    async def _autor_aufruf(prompt: str) -> tuple[str, dict]:
        gesammelt: list[str] = []
        meta: dict = {}
        async for event in chat_stream(
            base_url, autor_rolle, _autor_system_prompt(projekt_root), prompt,
            modell_override=rollen_modell_override(settings, autor_rolle),
        ):
            if event.typ == "error":
                raise OllamaFehler(event.text)
            if event.typ in ("thinking", "content"):
                if event.typ == "content":
                    gesammelt.append(event.text)
                await on_event({"phase": "autor", "typ": event.typ, "text": event.text})
            if event.typ == "done":
                meta = event.meta
        return "".join(gesammelt).strip(), meta

    await on_event({
        "phase": "autor", "typ": "start",
        "modell": rollen_modell_override(settings, autor_rolle) or ROLLEN[autor_rolle]["modell"],
        "ziel_woerter": ziel,
    })
    text, autor_meta = await _autor_aufruf(prompt_1)
    if haelften is not None:
        # Zweite Haelfte: bekommt die erste als bisherigen Text und setzt nahtlos
        # fort. Ohne Anschluss-Block (der gilt nur fuer den Kapitelanfang).
        teil_1 = h.fuehrende_markdown_ueberschrift_entfernen(text)[0]
        prompt_2 = (
            f"{prompt_kopf}{chronik_block}"
            f"=== BISHERIGER TEXT DIESES KAPITELS (erste Hälfte) ===\n{teil_1}\n\n"
            f"=== AUFTRAG ===\nSchreibe die ZWEITE HÄLFTE von Kapitel {n} "
            f"(ca. {haelften.ziel_2} Wörter). Setze NAHTLOS dort fort, wo der bisherige "
            f"Text endet. Fange NICHT von vorn an, wiederhole nichts und gib keine neue "
            f"Kapitelüberschrift aus. Schreibe nur den Text der zweiten Hälfte, führe die "
            f"unten genannten Ereignisse in Szenen aus und schließe das Kapitel gemäß "
            f"'Zustand am Kapitelende' ab.\n"
            f"HARTE ENDGRENZE: Das Kapitel endet exakt mit diesem Zustand: "
            f"{zwei_aufruf.ende_text(haelften.block_2) or 'siehe unten'} "
            f"Danach wird NICHTS mehr erzählt - keine weitere Szene, kein Abschied, "
            f"keine Reise, kein nächster Tag. Reichen die Ereignisse nicht für die "
            f"Wortzahl, dann erzähle sie AUSFÜHRLICHER (Wahrnehmungen, Gedanken, "
            f"Dialog, Umgebung) - erfinde KEINE zusätzlichen Handlungsschritte.\n\n"
            f"{STUFE_DIREKTIVEN[stufe]}{_hinweis_fuer(haelften.block_2)}"
            f"\n\nVerwende KEINE Ereignisse aus einem ANDEREN Kapitel und wiederhole "
            f"nicht die Ereignisse der ersten Hälfte."
            f"\n\nLETZTE ERINNERUNG: Der letzte Satz des Kapitels beschreibt den Zustand "
            f"'{zwei_aufruf.ende_text(haelften.block_2)}' - nicht mehr. Schreibe nichts, "
            f"was danach geschieht.{zusatz_block}"
        )
        await on_event({"phase": "autor", "typ": "content", "text": "\n\n"})
        teil_2, meta_2 = await _autor_aufruf(prompt_2)
        teil_2 = h.fuehrende_markdown_ueberschrift_entfernen(teil_2)[0]
        text = zwei_aufruf.teile_zusammenfuegen(teil_1, teil_2)
        autor_meta = {
            **meta_2,
            "token": autor_meta.get("token", 0) + meta_2.get("token", 0),
            "prompt_token": max(autor_meta.get("prompt_token", 0), meta_2.get("prompt_token", 0)),
            "sekunden": round(autor_meta.get("sekunden", 0) + meta_2.get("sekunden", 0), 1),
            "token_pro_sekunde": round(
                (autor_meta.get("token_pro_sekunde", 0) + meta_2.get("token_pro_sekunde", 0)) / 2, 1),
            "done_reason": "length" if "length" in (autor_meta.get("done_reason"), meta_2.get("done_reason"))
                           else meta_2.get("done_reason", ""),
            "woerter": woerter(text),
        }
    await on_event({"phase": "autor", "typ": "done", "meta": autor_meta})

    # Erst die Markdown-Auszeichnung von einer "### Kapitel eins: ..."-Zeile
    # abstreifen, DANN pruefen ob ueberhaupt eine Ueberschrift da ist - sonst
    # haelt kapitelueberschrift_sicherstellen() eine reine Markdown-
    # Ueberschrift faelschlich fuer "fehlt" und stellt eine zweite,
    # doppelte Klartext-Zeile voran (die dann im PDF-/Gesamt-Export als
    # Absatz landet).
    text, findings_markdown = h.fuehrende_markdown_ueberschrift_entfernen(text)
    text, findings_ueberschrift = h.kapitelueberschrift_sicherstellen(text, kapitel_block)
    text, findings_neustart = h.kapitel_neustart_abschneiden(text)
    text, findings_ende = h.vorzeitige_kapitelende_abschneiden(text)
    text, findings_wiederholung = h.interne_wiederholung_abschneiden(text)
    text, findings_block = h.wiederholten_absatzblock_ausschneiden(text)
    findings = (
        findings_ueberschrift + findings_markdown + findings_neustart
        + findings_ende + findings_wiederholung + findings_block
    )

    # Kapitelende-Waechter: Der Autor erzaehlt trotz Prompt-Regeln gern Ereignisse
    # des Folgekapitels mit (siehe app/core/kapitelgrenze.py). Die Pruefer-KI nennt
    # den ersten Absatz jenseits des geplanten Endes, dort wird abgeschnitten.
    async def _grenz_llm(system: str, user: str) -> str:
        antwort, _ = await _sammle_stream(
            settings, base_url, "chronist", system, user, format="json",
        )
        return antwort

    text, findings_grenze = await kapitelgrenze.kapitelende_wahren(
        text, kapitel_block, g.kapitel_block_erkennen(geruest_text, n + 1), ziel, _grenz_llm,
    )
    findings += findings_grenze
    if autor_meta.get("done_reason") == "length":
        opt = ROLLEN[autor_rolle]["optionen"]
        findings.append(h.Finding(
            "autor_abgebrochen",
            f"Die Autor-Ausgabe wurde abgebrochen ({autor_meta.get('token', '?')} Token "
            f"geschrieben, Prompt {autor_meta.get('prompt_token', '?')} Token, "
            f"num_ctx {opt.get('num_ctx')}, num_predict {opt.get('num_predict')}). "
            f"Das Kapitel endet vermutlich mitten im Text - Kontextfenster zu knapp "
            f"oder Token-Limit erreicht. Neu schreiben oder fortsetzen.",
        ))

    if ziel and woerter(text) < ziel * ZU_KURZ_SCHWELLE:
        findings.append(h.Finding(
            "zu_kurz",
            f"Kapitel {n} liegt bei {woerter(text)} von {ziel} Wörtern "
            f"({woerter(text)/ziel:.0%}).",
            schwere="info",
        ))

    titelseite_hinzugefuegt = False
    if n == 1:
        epoche = pd.epoche_von_projekt(projekt_root)
        einleitungssatz_vorlage = pd.lies(pd.einleitungssatz_datei(projekt), pflicht=False, ersatz="") or None
        titelseite = g.titelseite_erzeugen(geruest_text, epoche, einleitungssatz_vorlage)
        if titelseite:
            erste_zeile = titelseite.strip().split("\n")[0]
            if not text.lstrip().startswith(erste_zeile):
                text = titelseite + text
                titelseite_hinzugefuegt = True

    _, gesichert_als = pd.schreib(pd.kapitel_datei(projekt, n), text)

    if ziel:
        ist = woerter(text)
        abw = (ist - ziel) / ziel * 100
        if abs(abw) > 25:
            findings.append(h.Finding(
                "umfang_abweichung",
                f"Umfang weicht deutlich ab: {ist} statt {ziel} Wörter ({abw:+.0f} %).",
            ))

    findings += h.alle_nachbearbeitungs_checks(text, geruest_text, stufe, stand=vorher, kapitel_block=kapitel_block)

    unbekannt = h.hunspell_unbekannte_woerter(
        text, exec_fn=_hunspell_exec_fn(settings, ssh_ziel_id),
    )
    if unbekannt:
        findings.append(h.Finding(
            "rechtschreibung",
            f"hunspell kennt folgende Wörter nicht (Eigennamen, "
            f"Fachbegriffe oder Tippfehler): {', '.join(unbekannt)}",
            schwere="info",
        ))

    await on_event({
        "phase": "nachbearbeitung", "typ": "done",
        "findings": [f.__dict__ for f in findings],
        "gesichert_als": gesichert_als,
        "titelseite_hinzugefuegt": titelseite_hinzugefuegt,
    })

    await on_event({"phase": "pruefen", "typ": "start"})
    befunde_antwort = await _pruefe_kapitel(settings, projekt, base_url, n, text, zusatzhinweis)
    await on_event({"phase": "pruefen", "typ": "done", "befunde": befunde_antwort.model_dump()})

    await on_event({"phase": "abgeschlossen", "kapitel_text": text})

    return {
        "text": text, "findings": findings, "befunde_antwort": befunde_antwort,
        "gesichert_als": gesichert_als, "titelseite_hinzugefuegt": titelseite_hinzugefuegt,
    }


# ---------------------------------------------------------------------------
# Feature "KI- und Speicherkontrolle": das eigentliche Fragen + Herunterfahren
# der nicht benoetigten Bild-Container passiert VOR dem Start im Frontend
# (SchreibenPage: dieselbe Rueckfrage fuer interaktives Schreiben,
# Automatik-Start UND "Bestaetige alles"). Das Backend bekommt hier nur noch
# die Liste der bereits gestoppten Container mitgeteilt - fuer den
# "wieder hochfahren?"-Hinweis nach einem Automatik-Lauf. Siehe
# app/core/athene_steuerung.py, athene/README.md.
# ---------------------------------------------------------------------------


@router.websocket("/{ordner:path}/ws/schreiben/{n}")
async def ws_schreiben(websocket: WebSocket, ordner: str, n: int,
                        zusatzhinweis: str = "", ssh_ziel_id: str | None = None,
                        benutzer: Benutzer = Depends(get_current_user_ws),
                        settings: Settings = Depends(get_settings)):
    # settings per Depends() statt direktem get_settings()-Aufruf - siehe
    # gleicher Kommentar in app/api/architekt.py:ws_architekt.
    await websocket.accept()
    try:
        projekt_root = projekt_pfad(settings, benutzer.username, ordner)
        with ollama_basis_url(settings, ssh_ziel_id) as base_url:
            await _kapitel_schreiben_kern(
                settings, projekt_root, base_url, n, zusatzhinweis, ssh_ziel_id,
                on_event=websocket.send_json,
            )

    except OllamaFehler as e:
        logger.warning("ws_schreiben: OllamaFehler fuer %s/%s: %s", ordner, n, e)
        try:
            await websocket.send_json({"phase": "fehler", "typ": "error", "text": str(e)})
        except Exception:
            logger.warning("ws_schreiben: konnte OllamaFehler-Meldung nicht mehr senden (Verbindung schon weg)")
    except HTTPException as e:
        logger.warning("ws_schreiben: HTTPException fuer %s/%s: %s", ordner, n, e.detail)
        try:
            await websocket.send_json({"phase": "fehler", "typ": "error", "text": e.detail})
        except Exception:
            logger.warning("ws_schreiben: konnte HTTPException-Meldung nicht mehr senden (Verbindung schon weg)")
    except WebSocketDisconnect as e:
        # Client (oder ein dazwischenliegender Proxy/Tunnel) hat die
        # Verbindung beendet - es gibt niemanden mehr, an den eine
        # Fehlermeldung geschickt werden koennte. Bewusst mit Code/Grund
        # geloggt, damit ein Verbindungsabbruch waehrend des Schreibens
        # (siehe Bedienungsanleitung/ToDo: "Kapiteltext verschwindet") im
        # Server-Log auffindbar ist, statt spurlos zu verschwinden.
        logger.warning("ws_schreiben: WebSocketDisconnect fuer %s/%s (code=%s)", ordner, n, getattr(e, "code", "?"))
        return
    except Exception as e:
        # Sicherheitsnetz gegen unerwartete Fehler (z.B. ein zukuenftiger Bug
        # wie der SSHVerbindungsFehler-Absturz durch hunspell auf einem
        # "direct"-KI-Ziel): lieber eine Fehlermeldung ans Frontend schicken,
        # als dass FastAPI versucht, auf die schon offene WebSocket-
        # Verbindung noch eine HTTP-Fehlerantwort zu schreiben (kracht mit
        # "Unexpected ASGI message" und reisst die Verbindung ohne jede
        # Frontend-Nachricht ab).
        logger.exception("ws_schreiben: unerwarteter Fehler fuer %s/%s", ordner, n)
        try:
            await websocket.send_json({"phase": "fehler", "typ": "error", "text": str(e)})
        except Exception:
            logger.warning("ws_schreiben: konnte generische Fehlermeldung nicht mehr senden (Verbindung schon weg)")
    finally:
        try:
            await websocket.close()
        except RuntimeError:
            pass


def _hunspell_exec_fn(settings: Settings, ssh_ziel_id: str | None):
    if not ssh_ziel_id:
        return None
    ziel = ssh_ziel_aus_db(settings, ssh_ziel_id)
    if ziel.auth_method == "direct":
        # "Direkt"-Ziele haben nur eine HTTP-Basis-URL fuer Ollama, keine
        # echte SSH-Verbindung - exec_command (fuer hunspell) kann hier
        # nicht laufen. Ohne diese Abfrage versuchte ssh_manager._connect()
        # buchstaeblich "http://127.0.0.1:18321" als SSH-Hostnamen aufzuloesen
        # und krachte mit einer nicht abgefangenen SSHVerbindungsFehler mitten
        # im WebSocket-Handler (siehe ws_schreiben) - das Kapitel war zu dem
        # Zeitpunkt zwar schon gespeichert, aber die "abgeschlossen"-Nachricht
        # kam nie beim Frontend an.
        return None
    return functools.partial(ssh_manager.exec_command, ziel)


def _automatik_log_zeile(payload: dict) -> str | None:
    """Uebersetzt ein on_event-Ereignis (dieselbe Form wie websocket.send_json
    im interaktiven Schreiben-Pfad) in eine lesbare Log-Zeile fuer den
    Automatikmodus-Status. Streaming-Chunks (thinking/content) werden
    bewusst NICHT geloggt, sonst waeren es tausende Zeilen pro Kapitel."""
    phase, typ = payload.get("phase"), payload.get("typ")
    if phase == "stand_nachholen":
        return f"Stand für Kapitel {payload.get('kapitel')} wird nachgeholt ({typ})."
    if phase == "autor" and typ == "start":
        ziel = payload.get("ziel_woerter")
        return f"Autor schreibt (Ziel ~{ziel} Wörter)..." if ziel else "Autor schreibt..."
    if phase == "autor" and typ == "done":
        meta = payload.get("meta") or {}
        zeile = f"Kapitel-Entwurf fertig ({meta.get('woerter', '?')} Wörter, {meta.get('token_pro_sekunde', '?')} Tok/s)."
        # Ollamas eigener Abbruchgrund - "stop" ist der normale Fall (Modell
        # hat selbst einen Stop-Token gewaehlt), "length" heisst: num_predict
        # war ausgeschoepft, der Text wurde hart mitten drin gekappt. Vorher
        # wurde dieses Feld zwar in chat_stream() erfasst, aber nirgends
        # geloggt - ein zu kurz abgebrochenes Kapitel (siehe "zu_kurz"-Hinweis
        # unten) liess sich dadurch nicht von einem Budget- vs. einem
        # Modell-Problem unterscheiden (siehe Vorfall "Das-Echo-der-
        # Verpflichtung-Ein-Geheimnis-in-Winterbottom-Hall").
        grund = meta.get("done_reason")
        if grund and grund != "stop":
            zeile += f" ⚠ Ollama-Abbruchgrund: {grund}."
        return zeile
    if phase == "nachbearbeitung" and typ == "done":
        findings = payload.get("findings") or []
        if not findings:
            return "Nachbearbeitung fertig (keine Hinweise)."
        # Vorher nur eine inhaltsleere Zaehlung ("N Hinweis(e)") - der Text
        # jedes Hinweises (u.a. "zu_kurz": Kapitel X liegt bei Y von Z
        # Woertern) ging dadurch im
        # Automatikmodus komplett verloren, weil hier niemand live zuschaut
        # wie beim interaktiven Schreiben (siehe gleicher Vorfall wie oben).
        hinweise = " | ".join(f"{f.get('code')}: {f.get('meldung')}" for f in findings)
        return f"Nachbearbeitung fertig ({len(findings)} Hinweis(e)): {hinweise}"
    if phase == "pruefen" and typ == "start":
        return "Prüfer laufen..."
    if phase == "pruefen" and typ == "done":
        befunde = payload.get("befunde") or {}
        zeile = f"Prüfung fertig ({len(befunde.get('befunde', []))} Fund/Funde)."
        ausgefallen = befunde.get("uebersprungene_pruefungen")
        if ausgefallen:
            zeile += f" ⚠ Übersprungen (Wiederholungs-Abbruch): {', '.join(ausgefallen)}."
        return zeile
    if phase == "abgeschlossen":
        return "Kapitel gespeichert."
    return None


def _ausgefallene_pruefungen_loggen(status: dict, stelle: str, befunde_antwort: BefundeAntwort) -> None:
    if befunde_antwort.uebersprungene_pruefungen:
        status["log"].append(
            f"{stelle}: ⚠ Übersprungen (Wiederholungs-Abbruch): "
            f"{', '.join(befunde_antwort.uebersprungene_pruefungen)}."
        )


def _automatik_stop_angefordert(status: dict, projekt_root: Path) -> bool:
    """Liest das Stop-Flag FRISCH von der Platte statt nur aus dem im
    Speicher gehaltenen `status`-Dict des laufenden Hintergrund-Tasks - der
    "Stoppen"-Endpunkt (automatik_stop) laeuft in einem eigenen Request und
    kann das In-Memory-Objekt des Background-Tasks gar nicht erreichen, nur
    die Datei. Synchronisiert `status["stop_angefordert"]` gleich mit,
    damit ein nachfolgendes status_schreiben() ein von aussen gesetztes
    Flag nicht wieder auf False zurueckschreibt."""
    aktuell = automatik.status_lesen(projekt_root)["stop_angefordert"]
    status["stop_angefordert"] = aktuell
    return aktuell


def _automatik_status_schreiben(status: dict, projekt_root: Path) -> None:
    """Ersetzt INNERHALB von _automatik_lauf() jedes automatik.status_
    schreiben() (bis auf den initialen Reset ganz am Anfang eines Laufs):
    ein per /automatik/stop-Endpunkt in der Datei gesetztes stop_angefordert
    wuerde sonst von hier aus mit dem noch veralteten In-Memory-Wert wieder
    auf False ueberschrieben, wenn der Klick zwischen zwei _automatik_stop_
    angefordert()-Aufrufen liegt (z.B. WAEHREND eines einzelnen Pruef-
    Durchlaufs, nicht nur zwischen Kapiteln). Odert deshalb IMMER mit dem
    aktuellen Datei-Stand - einmal gesetzt, kann das Flag dadurch nicht mehr
    verloren gehen, ganz gleich an welcher Stelle im Ablauf geklickt wurde."""
    status["stop_angefordert"] = status.get("stop_angefordert") or automatik.status_lesen(projekt_root)["stop_angefordert"]
    automatik.status_schreiben(projekt_root, status)


T = TypeVar("T")

# Nach einem Fehlschlag (z.B. 502/503 - siehe Vorfall 2026-08-02, wo ein
# unerreichbares Ollama den Lauf stundenlang mit "fehler" pausiert liess,
# obwohl der Container kurz danach schon wieder lief) wird nicht sofort
# aufgegeben: bis zu AUTOMATIK_RETRY_VERSUCHE weitere Versuche im Abstand
# von AUTOMATIK_RETRY_WARTEZEIT_SEK, also 5/10/15 Minuten NACH dem ersten
# Fehlschlag. Erst wenn auch der letzte Versuch scheitert, pausiert der Lauf
# wie bisher ueber den bestehenden Fehler-Pfad in _automatik_lauf().
# Vorfall "Das-Echo-der-Verpflichtung-Ein-Geheimnis-in-Winterbottom-Hall"
# (2026-08-10): Der Automatikmodus schrieb unbeaufsichtigt alle 6 Kapitel
# durch, obwohl schon nach Kapitel 3 39% aller Pruefer-Funde (u.a. echte
# Kontinuitaetsbrueche - eine im Nebenstrang verankerte Figur, die spurlos
# verschwand) uebersprungen wurden. Ohne Zwischenstopp haeufen sich solche
# Probleme unbemerkt über mehrere weitere Kapitel, bevor der Nutzer sie
# ueberhaupt sehen kann. Alle AUTOMATIK_CHECKPOINT_INTERVALL Kapitel wird der
# Lauf deshalb angehalten (wie ein regulaerer Stop - ueber den bestehenden
# "Fortsetzen"-Button wieder aufnehmbar, siehe fortsetzbar()), WENN das
# Protokoll seit Laufbeginn uebersprungene Funde enthaelt.
AUTOMATIK_CHECKPOINT_INTERVALL = 3

AUTOMATIK_RETRY_VERSUCHE = 3
AUTOMATIK_RETRY_WARTEZEIT_SEK = 5 * 60


class _AutomatikGestoppt(Exception):
    """Interne Steuer-Exception, NICHT von OllamaFehler/HTTPException
    abgeleitet: signalisiert einen waehrend der Wartezeit zwischen zwei
    Retry-Versuchen (siehe _automatik_mit_retry) per /automatik/stop
    angeforderten Abbruch. Getrennt von echten Fehlern, damit
    _automatik_lauf() ihn wie einen regulaeren Stop behandelt (Status
    "gestoppt", kein status["fehler"]), nicht wie einen gescheiterten Lauf."""


def _automatik_fehler_nummer(e: Exception) -> str:
    """Extrahiert einen Fehlercode fuers Frontend (kompakte Fortsetzen-
    Zeile): HTTPException traegt ihn direkt (z.B. 502 aus _sammle_stream,
    siehe dort), bei OllamaFehler-Meldungen wie "Ollama antwortet mit HTTP
    502: ..." steckt er im Text. Ohne erkennbaren Code (z.B. "Ollama nicht
    erreichbar" oder "Leere Antwort") faellt es auf den Exception-Namen
    zurueck, statt nichts anzuzeigen."""
    status_code = getattr(e, "status_code", None)
    if status_code:
        return str(status_code)
    treffer = re.search(r"\bHTTP (\d{3})\b", str(e))
    if treffer:
        return treffer.group(1)
    return type(e).__name__


async def _automatik_warte_oder_stop(sekunden: float, status: dict, projekt_root: Path) -> bool:
    """Wartet `sekunden` in kurzen Schritten statt einem einzigen
    asyncio.sleep, damit ein waehrenddessen per /automatik/stop gesetztes
    Flag nicht erst nach der vollen Wartezeit bemerkt wird. Gibt True
    zurueck, wenn zwischenzeitlich gestoppt wurde."""
    schritt = 10.0
    verstrichen = 0.0
    while verstrichen < sekunden:
        if _automatik_stop_angefordert(status, projekt_root):
            return True
        await asyncio.sleep(min(schritt, sekunden - verstrichen))
        verstrichen += schritt
    return _automatik_stop_angefordert(status, projekt_root)


async def _automatik_mit_retry(
    schritt_fn: Callable[[], Awaitable[T]], status: dict, projekt_root: Path, beschreibung: str,
) -> T:
    """Fuehrt schritt_fn() aus und haengt bei einem Fehler bis zu
    AUTOMATIK_RETRY_VERSUCHE weitere Versuche an (siehe Modul-Kommentar bei
    AUTOMATIK_RETRY_VERSUCHE). Der Lauf gilt waehrend der Wartezeit
    weiterhin als "laeuft" (Stoppen-Button bleibt wirksam, siehe
    _automatik_warte_oder_stop). Scheitert auch der letzte Versuch, wird
    dessen Exception unveraendert weitergereicht, damit der bestehende
    Fehler-Pfad in _automatik_lauf() greift; wird waehrend einer Wartezeit
    gestoppt, wird stattdessen _AutomatikGestoppt geworfen."""
    for versuch in range(AUTOMATIK_RETRY_VERSUCHE + 1):
        try:
            ergebnis = await schritt_fn()
            if versuch > 0:
                status["log"].append(f"{beschreibung}: Wiederholung erfolgreich (Versuch {versuch + 1}).")
                _automatik_status_schreiben(status, projekt_root)
            return ergebnis
        except Exception as e:
            if versuch >= AUTOMATIK_RETRY_VERSUCHE:
                raise
            minuten = AUTOMATIK_RETRY_WARTEZEIT_SEK // 60
            status["log"].append(
                f"Fehler bei {beschreibung}: {e} - erneuter Versuch "
                f"{versuch + 1}/{AUTOMATIK_RETRY_VERSUCHE} in {minuten} Minuten."
            )
            _automatik_status_schreiben(status, projekt_root)
            if await _automatik_warte_oder_stop(AUTOMATIK_RETRY_WARTEZEIT_SEK, status, projekt_root):
                status["log"].append(
                    f"Gestoppt (Benutzeranforderung) während Warten auf Wiederholung bei {beschreibung}."
                )
                _automatik_status_schreiben(status, projekt_root)
                raise _AutomatikGestoppt() from e
    raise AssertionError("unreachable")  # pragma: no cover


# Mindestabstand zwischen zwei Fortschritts-Log-Zeilen waehrend des reinen
# Streamens (siehe _automatik_on_event) - klein genug, um auf einem
# langsamen KI-Ziel sichtbar zu bleiben, gross genug, um das Log nicht mit
# Zwischenstaenden vollzuspammen.
AUTOMATIK_FORTSCHRITT_INTERVALL_SEK = 20.0


def _automatik_on_event(status: dict, projekt_root: Path) -> OnEvent:
    # Geschlossen ueber den gesamten Lauf (mehrere Kapitel) hinweg, aber bei
    # jedem "start"-Ereignis unten zurueckgesetzt - verfolgt NUR die gerade
    # laufende Streaming-Antwort.
    fortschritt = {"teile": [], "letzte_zeit": 0.0, "start_zeit": 0.0, "log_index": None}

    async def _on_event(payload: dict) -> None:
        phase, typ = payload.get("phase"), payload.get("typ")

        # Live-Fortschritt waehrend des Streamens: OHNE das sah der
        # Automatikmodus auf einem langsamen KI-Ziel (z.B. CPU-Inferenz ohne
        # dedizierte GPU) ueber mehrere Minuten wie haengengeblieben aus, weil
        # zwischen "Autor schreibt..." und "Kapitel-Entwurf fertig" bisher
        # KEINE einzige Log-Zeile erschien (Streaming-Chunks wurden komplett
        # verworfen, siehe _automatik_log_zeile). Vorfall 2026-08-12: Kapitel 1
        # brauchte bei ~5 Tok/s knapp 5 Minuten reine Autor-Zeit ohne jedes
        # Zwischen-Update - wurde faelschlich fuer einen Haenger gehalten und
        # abgebrochen. Ersetzt dieselbe Log-Zeile per gemerktem Index statt bei
        # jedem Chunk eine neue anzuhaengen, damit das Log nicht mit hunderten
        # Zwischenstaenden vollrauscht.
        if phase == "autor" and typ == "start":
            fortschritt.update(teile=[], letzte_zeit=time.time(), start_zeit=time.time(), log_index=None)
            status["aktueller_text"] = ""
        elif phase == "autor" and typ == "content":
            fortschritt["teile"].append(payload.get("text") or "")
            jetzt = time.time()
            if jetzt - fortschritt["letzte_zeit"] >= AUTOMATIK_FORTSCHRITT_INTERVALL_SEK:
                fortschritt["letzte_zeit"] = jetzt
                gesamter_text = "".join(fortschritt["teile"])
                bisher_woerter = woerter(gesamter_text)
                vergangen = int(jetzt - fortschritt["start_zeit"])
                zeile = f"... schreibt noch (ca. {bisher_woerter} Wörter bisher, {vergangen}s)."
                if fortschritt["log_index"] is not None:
                    status["log"][fortschritt["log_index"]] = zeile
                else:
                    fortschritt["log_index"] = len(status["log"])
                    status["log"].append(zeile)
                # Damit das "Autor"-Fenster im Frontend (siehe SchreibenPage.tsx)
                # auch waehrend des Automatikmodus live mitlaeuft, nicht nur
                # beim interaktiven Schreiben ueber die WebSocket-Verbindung.
                status["aktueller_text"] = gesamter_text
                _automatik_status_schreiben(status, projekt_root)
            return
        elif phase == "autor" and typ == "done":
            fortschritt["log_index"] = None
            # Letzter Sync: Chunks zwischen dem letzten Throttle-Tick und dem
            # Ende der Antwort fehlten sonst im "Autor"-Fenster.
            status["aktueller_text"] = "".join(fortschritt["teile"])

        zeile = _automatik_log_zeile(payload)
        if zeile:
            status["log"].append(zeile)
            _automatik_status_schreiben(status, projekt_root)
    return _on_event


async def _automatik_lauf(settings: Settings, projekt_root: Path, ssh_ziel_id: str | None,
                           max_durchlaeufe: int, fortsetzen: bool = False,
                           automatisch_bestaetigen: bool = False,
                           nur_neue_kapitel: bool = False,
                           speicherkontrolle_gestoppt: list[str] | None = None,
                           nach_fertig_sound: bool = False,
                           nach_fertig_herunterfahren: bool = False) -> None:
    """Hintergrund-Job (siehe automatik_start(), per FastAPI BackgroundTasks
    gestartet - laeuft unabhaengig von einer offenen Browser-Verbindung
    weiter): schreibt zuerst alle fehlenden Kapitel, wendet dann pro
    Kapitel alle uebernehmbaren Pruefer-Korrekturen an (siehe
    app/core/automatik.py:befunde_anwenden - alles ausser Konflikt/nicht
    gefunden), wiederholt das je Kapitel bis zu `max_durchlaeufe` mal oder
    bis nichts mehr angewendet wird, und listet abschliessend unbekannte
    Woerter (hunspell) OHNE Auto-Korrektur im Protokoll.

    Phase 2 ueberspringt dabei JEDES Kapitel, das laut automatik.
    kapitel_bereits_konvergiert() bereits bis zur Konvergenz geprueft wurde
    und seither unveraendert ist (Markierung per automatik.geprueft_markieren
    direkt nach Ende der Durchlauf-Schleife unten) - unabhaengig vom
    nur_neue_kapitel-Flag. Das ist der Schutz dagegen, dass ein simples
    "Automatikmodus starten" auf einer im Geruest um Kapitel ergaenzten,
    laengst fertig geprueften Geschichte wieder bei Kapitel 1 zu pruefen
    anfaengt (Vorfall 2026-09-02: 11-Kapitel-Geschichte, Kapitel 11 neu
    ergaenzt - Phase 2 lief trotzdem erst wieder komplett Kapitel 1-3 durch,
    bis der Nutzer stoppte).

    `fortsetzen=True` (Button "Fortsetzen" im Frontend statt "Automatikmodus
    starten"): Phase 1 ueberspringt bereits geschriebene Kapitel ohnehin
    schon anhand vorhandener Dateien - der einzige Fall, den ein normaler
    Neustart NICHT von selbst richtig macht, ist Phase 2, die sonst immer
    wieder bei Kapitel 1 anfaengt. Bei fortsetzen=True wird deshalb der
    genaue Unterbrechungspunkt (Kapitel + Durchlauf) aus dem VORHERIGEN
    Status gelesen und Phase 2 steigt dort direkt wieder ein, statt bereits
    fertig geprüfte/korrigierte Kapitel erneut abzuklappern.

    `automatisch_bestaetigen=True` (Button "Bestätige alles auf dem Weg"):
    unterdrueckt den weiter unten beschriebenen Reste-Zwischenstopp (alle
    AUTOMATIK_CHECKPOINT_INTERVALL Kapitel) - der Lauf schreibt und prueft
    unbeaufsichtigt bis zum letzten Kapitel durch, uebersprungene
    Pruefer-Funde sammeln sich wie gewohnt im Protokoll/Tab "Pruefen & Anwenden"
    fuer die Durchsicht danach, statt den Lauf zu unterbrechen.

    `nur_neue_kapitel=True` (Ablauf "Weitere Kapitel schreiben" - inkrementelles
    Erweitern einer begonnenen Geschichte): Phase 2 laeuft NUR fuer die in
    diesem Lauf neu geschriebenen Kapitel (ab der ersten Luecke im Kapitelplan).
    Die bereits vorher fertigen Kapitel davor werden nicht erneut geprueft und
    nicht veraendert - sonst wuerde ein spaeter angehaengtes Kapitel jedes Mal
    die laengst abgeschlossenen Vorkapitel neu durch die Pruefer/Auto-Korrektur
    schicken."""
    projekt = projekt_root / "projekt"
    vorheriger_status = automatik.status_lesen(projekt_root)
    fortsetzen_ab_kapitel: int | None = None
    fortsetzen_ab_durchlauf = 1
    if fortsetzen and automatik.fortsetzbar(vorheriger_status) and vorheriger_status.get("phase") == "pruefen" \
            and vorheriger_status.get("aktuelles_kapitel"):
        fortsetzen_ab_kapitel = vorheriger_status["aktuelles_kapitel"]
        fortsetzen_ab_durchlauf = vorheriger_status.get("aktueller_durchlauf") or 1

    status = automatik.status_lesen(projekt_root)
    status.update({
        "laeuft": True, "gestartet_am": time.strftime("%Y-%m-%d %H:%M"),
        "phase": "schreiben", "aktuelles_kapitel": None, "gesamt_kapitel": None,
        "aktueller_durchlauf": None,
        "log": list(vorheriger_status.get("log", [])) if fortsetzen_ab_kapitel else [],
        "protokoll": list(vorheriger_status.get("protokoll", [])) if fortsetzen_ab_kapitel else [],
        "kapitel_letzter_durchlauf": (
            dict(vorheriger_status.get("kapitel_letzter_durchlauf", {})) if fortsetzen_ab_kapitel else {}
        ),
        "stop_angefordert": False,
        "abgeschlossen": False, "fehler": None,
        "resten_bestaetigt": False,
        "fehler_schritt": None,
        # Feature "KI- und Speicherkontrolle": vom Frontend vor dem Start
        # (nach Nutzer-Rueckfrage) heruntergefahrene Container - bleibt nach
        # dem Lauf stehen, damit das Frontend "wieder hochfahren?" anbieten kann.
        "speicherkontrolle_gestoppt": list(speicherkontrolle_gestoppt or []),
        # Optionen "Sound bei Fertigstellung" / "Danach PC herunterfahren" -
        # wirken nur bei sauber abgeschlossenem Lauf (siehe finally unten).
        "nach_fertig_sound": nach_fertig_sound,
        "nach_fertig_herunterfahren": nach_fertig_herunterfahren,
        "herunterfahren_geplant_bis": None,
    })
    if fortsetzen_ab_kapitel:
        status["log"].append(
            f"--- Fortgesetzt ab Kapitel {fortsetzen_ab_kapitel}, Durchlauf "
            f"{fortsetzen_ab_durchlauf} ---"
        )
    automatik.status_schreiben(projekt_root, status)
    start_zeit = time.time()

    try:
        geruest_text = pd.lies(pd.geruest_datei(projekt))
        letztes = g.letztes_geplantes_kapitel(geruest_text)
        if not letztes:
            raise ValueError(
                "Kein Kapitelplan im Gerüst gefunden - der Automatikmodus "
                "braucht eine geplante Gesamtzahl an Kapiteln."
            )
        status["gesamt_kapitel"] = letztes
        if status["speicherkontrolle_gestoppt"]:
            status["log"].append(
                f"Speicherkontrolle: {', '.join(status['speicherkontrolle_gestoppt'])} "
                f"vor dem Lauf heruntergefahren (mehr RAM für den Autor)."
            )
        _automatik_status_schreiben(status, projekt_root)
        on_event = _automatik_on_event(status, projekt_root)

        with ollama_basis_url(settings, ssh_ziel_id) as base_url:
            # Phase 1: fehlende Kapitel der Reihe nach schreiben. Anhand der
            # vorhandenen Dateien statt eines expliziten Flags - dadurch
            # macht das auch ein einfacher Neustart (fortsetzen=False) nach
            # einem waehrend des Schreibens abgebrochenen Lauf automatisch
            # richtig, ganz ohne die Unterscheidung hier zu brauchen.
            start_n = 1
            while start_n <= letztes and pd.kapitel_datei(projekt, start_n).exists():
                start_n += 1
            # Merkt sich die erste Luecke VOR der Schreibschleife - im
            # "nur_neue_kapitel"-Modus grenzt das Phase 2 auf genau die hier
            # neu entstehenden Kapitel ein (start_n .. letztes).
            erste_neue_kapitel = start_n

            if nur_neue_kapitel and erste_neue_kapitel > letztes:
                status["log"].append("Alle geplanten Kapitel sind bereits geschrieben - nichts zu tun.")

            for n in range(start_n, letztes + 1):
                if _automatik_stop_angefordert(status, projekt_root):
                    status["log"].append(f"Gestoppt (Benutzeranforderung) vor Kapitel {n}.")
                    return
                status["phase"] = "schreiben"
                status["aktuelles_kapitel"] = n
                status["log"].append(f"Schreibe Kapitel {n}/{letztes}...")
                status["fehler_schritt"] = {"kapitel": n, "phase": "schreiben", "durchlauf": None}
                _automatik_status_schreiben(status, projekt_root)
                await _automatik_mit_retry(
                    lambda n=n: _kapitel_schreiben_kern(settings, projekt_root, base_url, n, "", ssh_ziel_id, on_event),
                    status, projekt_root, f"Schreiben von Kapitel {n}",
                )
                status["fehler_schritt"] = None

            # Phase 2: jedes Kapitel pruefen und Korrekturen anwenden. Bei
            # einer Fortsetzung werden Kapitel VOR dem Unterbrechungspunkt
            # uebersprungen (deren Korrekturen wurden im vorigen Lauf bereits
            # vollstaendig angewendet, das Protokoll dafuer wurde oben schon
            # uebernommen). Im "nur_neue_kapitel"-Modus faengt Phase 2 erst
            # bei der ersten in diesem Lauf neu geschriebenen Kapitelnummer an.
            phase2_start = erste_neue_kapitel if nur_neue_kapitel else 1
            if nur_neue_kapitel and erste_neue_kapitel > 1:
                status["log"].append(
                    f"Nur-neue-Kapitel-Modus: Kapitel 1–{erste_neue_kapitel - 1} "
                    f"werden nicht erneut geprüft oder verändert."
                )
            geprueft_vorher = automatik.geprueft_lesen(projekt_root)
            for n in range(phase2_start, letztes + 1):
                if fortsetzen_ab_kapitel and n < fortsetzen_ab_kapitel:
                    continue
                kapitel_pfad = pd.kapitel_datei(projekt, n)
                if not kapitel_pfad.exists():
                    continue
                aktueller_kapiteltext = pd.lies(kapitel_pfad)
                # (a) Kapitel wurde schon bis zur Konvergenz geprueft und ist
                # seither Byte-fuer-Byte unveraendert - immer ueberspringen.
                if automatik.kapitel_bereits_konvergiert(projekt_root, n, aktueller_kapiteltext):
                    status["log"].append(
                        f"Kapitel {n}: bereits vollständig geprüft und seither unverändert - "
                        f"wird übersprungen."
                    )
                    _automatik_status_schreiben(status, projekt_root)
                    continue
                # (b) Kapitel existierte schon VOR diesem Lauf (n <
                # erste_neue_kapitel) und war frueher mindestens einmal
                # komplett durch Phase 2 (Eintrag in automatik_geprueft.json,
                # ggf. inzwischen veraltet, weil im Tab "Prüfen & Anwenden"
                # von Hand nachkorrigiert). Solche Kapitel gelten als
                # abgeschlossen: ein Lauf, der nur wegen NEU angehaengter
                # Kapitel gestartet wurde, darf sie nicht wieder komplett
                # durch die Prüfer schicken. Wiederkehrender Vorfall: nach dem
                # Anhaengen von Kapitel 5+6 fing Phase 2 wieder bei Kapitel 3
                # an, weil dessen Konvergenz-Marker durch eine einzelne
                # Handkorrektur ungueltig geworden war. Bei fortsetzen zaehlt
                # stattdessen der exakte Wiederaufnahmepunkt (oben).
                if not fortsetzen_ab_kapitel and n < erste_neue_kapitel and str(n) in geprueft_vorher:
                    status["log"].append(
                        f"Kapitel {n}: vor diesem Lauf bereits geschrieben und geprüft - "
                        f"wird nicht erneut geprüft oder verändert."
                    )
                    _automatik_status_schreiben(status, projekt_root)
                    continue
                if _automatik_stop_angefordert(status, projekt_root):
                    status["log"].append(f"Gestoppt (Benutzeranforderung) vor Prüfung von Kapitel {n}.")
                    return

                status["phase"] = "pruefen"
                status["aktuelles_kapitel"] = n
                _automatik_status_schreiben(status, projekt_root)

                # Nur beim ERSTEN in dieser Phase-2-Runde bearbeiteten Kapitel
                # (also genau dem, bei dem der vorige Lauf unterbrochen wurde)
                # beim vermerkten Durchlauf weitermachen statt bei 1 - dieser
                # Durchlauf selbst war beim Absturz garantiert noch nicht
                # abgeschlossen (befunde_anwenden() und damit das Speichern
                # der Korrekturen passiert erst NACH dem jetzt wiederholten
                # _pruefe_kapitel-Aufruf), ein erneuter Versuch dupliziert
                # also nichts.
                durchlauf = (fortsetzen_ab_durchlauf if n == fortsetzen_ab_kapitel and fortsetzen_ab_kapitel else 1) - 1
                while True:
                    durchlauf += 1
                    # Schon HIER setzen, nicht erst nach dem Stop-Check unten:
                    # steht ein Stop an, soll fortsetzen_ab_durchlauf beim
                    # naechsten Lauf genau bei DIESEM (noch nicht begonnenen)
                    # Durchlauf weitermachen, statt den bereits abgeschlossenen
                    # vorigen unnoetig zu wiederholen.
                    status["aktueller_durchlauf"] = durchlauf
                    # Frisch von der Platte pruefen (nicht nur beim
                    # Kapitelwechsel oben): sonst kann ein "Stoppen"-Klick
                    # WAEHREND eines laufenden Durchlaufs verloren gehen - der
                    # naechste status_schreiben() weiter unten wuerde sonst
                    # den extern gesetzten Flag mit dem veralteten
                    # In-Memory-Wert (noch False) wieder ueberschreiben, bevor
                    # die Schleife hier je wieder danach schaut.
                    if _automatik_stop_angefordert(status, projekt_root):
                        status["log"].append(
                            f"Gestoppt (Benutzeranforderung) während Kapitel {n}, vor Durchlauf {durchlauf}."
                        )
                        _automatik_status_schreiben(status, projekt_root)
                        return
                    # Vorfall 2026-08-12: Dieser Aufruf startet vier parallele
                    # Pruefer-Rollen (siehe _pruefe_kapitel) und liefert bis zu
                    # deren gemeinsamem Abschluss KEINERLEI Log-Zeile - anders
                    # als beim Autor (siehe _automatik_on_event) gibt es hier
                    # kein Streaming, das sich fuer Zwischen-Updates anzapfen
                    # liesse, aber zumindest der Beginn muss sichtbar sein,
                    # sonst wirkt ein laengerer Pruef-Durchlauf auf einem
                    # langsamen KI-Ziel wie ein Haenger (wurde live so
                    # gemeldet, obwohl der Lauf kurz danach sauber fertig war).
                    status["log"].append(f"Kapitel {n}, Durchlauf {durchlauf}: Prüfer laufen...")
                    _automatik_status_schreiben(status, projekt_root)
                    kapiteltext = pd.lies(pd.kapitel_datei(projekt, n))
                    status["fehler_schritt"] = {"kapitel": n, "phase": "pruefen", "durchlauf": durchlauf}
                    befunde_antwort = await _automatik_mit_retry(
                        lambda n=n, kapiteltext=kapiteltext: _pruefe_kapitel(settings, projekt, base_url, n, kapiteltext),
                        status, projekt_root, f"Prüfung von Kapitel {n}, Durchlauf {durchlauf}",
                    )
                    status["fehler_schritt"] = None
                    _ausgefallene_pruefungen_loggen(status, f"Kapitel {n}, Durchlauf {durchlauf}", befunde_antwort)
                    befunde_dicts = [b.model_dump() for b in befunde_antwort.befunde]
                    korrigiert, protokoll_eintraege = automatik.befunde_anwenden(kapiteltext, befunde_dicts)
                    for eintrag in protokoll_eintraege:
                        eintrag["kapitel"] = n
                        eintrag["durchlauf"] = durchlauf
                    status["protokoll"] += protokoll_eintraege
                    # Immer aktualisieren, AUCH wenn dieser Durchlauf 0 Funde
                    # hatte und deshalb keinen einzigen protokoll_eintraege-
                    # Eintrag erzeugt hat - sonst haette automatik.
                    # _aktuell_uebersprungene() keine Moeglichkeit zu erkennen,
                    # dass ein sauber (mit 0 Funden) konvergierter Durchlauf
                    # saemtliche uebersprungenen Funde FRUEHERER Durchlaeufe
                    # desselben Kapitels ueberholt hat (siehe reste_vorhanden()).
                    status.setdefault("kapitel_letzter_durchlauf", {})[str(n)] = durchlauf

                    angewendet = sum(1 for e in protokoll_eintraege if e["art"] == "angewendet")
                    status["log"].append(
                        f"Kapitel {n}, Durchlauf {durchlauf}: {angewendet} Korrektur(en) "
                        f"angewendet, {len(protokoll_eintraege) - angewendet} übersprungen."
                    )

                    # Ein gespliceter "vorschlag" kann trotz aller Sicherheits-
                    # netze (vorschlag_verdaechtig, _ist_echte_korrektur) eine
                    # Ueberschrift oder einen Absatzblock duplizieren (siehe
                    # kapitel_neustart_abschneiden()/wiederholter_absatzblock_
                    # ausschneiden() weiter oben) - diese Strukturchecks liefen
                    # bisher nur direkt nach der Erst-Generierung, nie nach dem
                    # Anwenden von Pruefer-Vorschlaegen. Denselben Check hier
                    # zu wiederholen schliesst diese Luecke, ohne den
                    # Frisch-Anwenden-Pfad selbst anzufassen.
                    if angewendet > 0:
                        korrigiert, struktur_neustart = h.kapitel_neustart_abschneiden(korrigiert)
                        korrigiert, struktur_block = h.wiederholten_absatzblock_ausschneiden(korrigiert)
                        for finding in struktur_neustart + struktur_block:
                            status["log"].append(
                                f"Kapitel {n}, Durchlauf {durchlauf}: {finding.meldung}"
                            )

                    _automatik_status_schreiben(status, projekt_root)

                    if korrigiert != kapiteltext:
                        pd.schreib(pd.kapitel_datei(projekt, n), korrigiert)
                        # Die soeben in befunde_dicts/befunde_antwort gespeicherten
                        # Fund-Positionen der uebersprungenen (noch offenen) Funde
                        # zeigen jetzt auf die falschen Stellen, siehe
                        # _kapitel_befunde_neu_verankern().
                        _kapitel_befunde_neu_verankern(projekt, n, befunde_antwort, protokoll_eintraege, korrigiert)

                    if angewendet == 0 or durchlauf >= max_durchlaeufe:
                        break

                # Ging die Schleife wegen max_durchlaeufe zu Ende, obwohl der
                # letzte Durchlauf noch Korrekturen angewendet hat, hat KEIN
                # Pruefer den dadurch entstandenen Text gesehen - und gerade
                # Vorschlaege der inhaltlichen Pruefer bringen gelegentlich
                # eigene Grammatikfehler mit ("kehrte Daniel und Larissa").
                # Deshalb ein letzter, reiner Lektorat-Durchlauf (Lektor +
                # LanguageTool + Zeichensetzung) auf dem Endtext.
                if angewendet > 0:
                    status["log"].append(f"Kapitel {n}: abschließender Lektorat-Durchlauf auf dem Endtext...")
                    status["fehler_schritt"] = {"kapitel": n, "phase": "lektorat_nachlauf", "durchlauf": None}
                    _automatik_status_schreiben(status, projekt_root)
                    kapiteltext = pd.lies(pd.kapitel_datei(projekt, n))
                    nachlauf = await _automatik_mit_retry(
                        lambda n=n, kapiteltext=kapiteltext: _pruefe_kapitel(
                            settings, projekt, base_url, n, kapiteltext, nur_lektorat=True),
                        status, projekt_root, f"Lektorat-Nachlauf Kapitel {n}",
                    )
                    status["fehler_schritt"] = None
                    _ausgefallene_pruefungen_loggen(status, f"Kapitel {n}, Lektorat-Nachlauf", nachlauf)
                    korrigiert, nachlauf_protokoll = automatik.befunde_anwenden(
                        kapiteltext, [b.model_dump() for b in nachlauf.befunde],
                    )
                    for eintrag in nachlauf_protokoll:
                        eintrag["kapitel"] = n
                        eintrag["durchlauf"] = durchlauf + 1
                    status["protokoll"] += nachlauf_protokoll
                    # Zaehlt als eigener (letzter) Durchlauf, damit
                    # automatik._aktuell_uebersprungene() die hier noch offenen
                    # Funde als aktuell erkennt und aeltere als ueberholt.
                    status["kapitel_letzter_durchlauf"][str(n)] = durchlauf + 1
                    nachlauf_angewendet = sum(1 for e in nachlauf_protokoll if e["art"] == "angewendet")
                    status["log"].append(
                        f"Kapitel {n}, Lektorat-Nachlauf: {nachlauf_angewendet} Korrektur(en) "
                        f"angewendet, {len(nachlauf_protokoll) - nachlauf_angewendet} übersprungen."
                    )
                    if korrigiert != kapiteltext:
                        pd.schreib(pd.kapitel_datei(projekt, n), korrigiert)

                status["aktueller_durchlauf"] = None
                finaler_text = pd.lies(pd.kapitel_datei(projekt, n))
                # Erst HIER, nach Ende der Durchlauf-Schleife (Konvergenz oder
                # max_durchlaeufe erreicht), als geprueft markieren - siehe
                # automatik.geprueft_markieren() fuer den Grund, warum das
                # NICHT beim einmaligen Diagnose-Check direkt nach dem
                # Schreiben (_kapitel_schreiben_kern) passieren darf.
                automatik.geprueft_markieren(projekt_root, n, finaler_text)
                status["fehler_schritt"] = {"kapitel": n, "phase": "rechtschreibung", "durchlauf": None}

                async def _hunspell_schritt(finaler_text=finaler_text) -> list[str] | None:
                    return h.hunspell_unbekannte_woerter(
                        finaler_text, exec_fn=_hunspell_exec_fn(settings, ssh_ziel_id),
                    )

                unbekannt = await _automatik_mit_retry(
                    _hunspell_schritt, status, projekt_root, f"Rechtschreibprüfung Kapitel {n}",
                )
                status["fehler_schritt"] = None
                if unbekannt:
                    status["protokoll"].append({
                        "art": "rechtschreibung", "kapitel": n, "unbekannte_woerter": unbekannt,
                    })
                    status["log"].append(
                        f"Kapitel {n}: {len(unbekannt)} unbekannte(s) Wort/Wörter (hunspell) "
                        f"- keine automatische Korrektur, siehe Protokoll."
                    )
                _automatik_status_schreiben(status, projekt_root)

                if n < letztes and n % AUTOMATIK_CHECKPOINT_INTERVALL == 0 \
                        and automatik.reste_vorhanden(status) and not automatisch_bestaetigen:
                    status["aktuelles_kapitel"] = n + 1
                    status["log"].append(
                        f"Angehalten nach Kapitel {n}: ungelöste Prüfer-Funde seit "
                        f"Laufbeginn vorhanden (siehe Protokoll). Bitte im Tab "
                        f"\"Prüfen & Anwenden\" durchsehen, dann mit \"Fortsetzen\" "
                        f"weitermachen."
                    )
                    _automatik_status_schreiben(status, projekt_root)
                    return
                elif n < letztes and n % AUTOMATIK_CHECKPOINT_INTERVALL == 0 \
                        and automatik.reste_vorhanden(status) and automatisch_bestaetigen:
                    status["log"].append(
                        f"Kapitel {n}: ungelöste Prüfer-Funde vorhanden, wird dank "
                        f"\"Bestätige alles auf dem Weg\" ohne Zwischenstopp fortgesetzt."
                    )
                    _automatik_status_schreiben(status, projekt_root)

        # Gesamttext exportieren, sobald alle geplanten Kapitel geschrieben
        # sind. Der interaktive Pfad macht das ueber _stand_ausfuehren()'s
        # auto_export beim letzten Kapitel - ein Automatik-Lauf ruft
        # _stand_ausfuehren() aber nur fuer VORgaenger-Kapitel auf (Stand-
        # Nachholung, siehe _kapitel_schreiben_kern), nie fuers letzte, sodass
        # <Projekt>.md ohne diesen Schritt nach einem Automatik-Lauf (und
        # besonders nach einem inkrementell angehaengten Kapitel) veraltet
        # bliebe.
        if len(pd.vorhandene_kapitel(projekt)) >= letztes:
            try:
                _export_ausfuehren(projekt_root)
                status["log"].append("Gesamttext exportiert.")
            except Exception as e:  # pragma: no cover - Export ist Kuer, kein Muss
                logger.warning("Automatikmodus: Export fehlgeschlagen fuer %s: %s", projekt_root, e)

        status["phase"] = "abgeschlossen"
        status["abgeschlossen"] = True
        status["log"].append("Automatikmodus abgeschlossen.")
    except _AutomatikGestoppt:
        pass  # Log-Zeile bereits in _automatik_mit_retry gesetzt; kein status["fehler"].
    except Exception as e:
        logger.exception("Automatikmodus: Fehler in Projekt %s", projekt_root)
        status["fehler"] = str(e)
        status["log"].append(f"Fehler: {e}")
        if status.get("fehler_schritt"):
            status["fehler_schritt"]["fehler_nummer"] = _automatik_fehler_nummer(e)
    finally:
        status["laeuft"] = False
        automatik.status_schreiben(projekt_root, status)
        if status.get("abgeschlossen"):
            lauf_status = "abgeschlossen"
        elif status.get("fehler"):
            lauf_status = "fehler"
        else:
            lauf_status = "gestoppt"
        automatik.verlauf_eintrag_anhaengen(projekt_root, {
            "datum": status["gestartet_am"].split(" ")[0],
            "von": status["gestartet_am"],
            "bis": time.strftime("%Y-%m-%d %H:%M"),
            "dauer_sekunden": round(time.time() - start_zeit),
            "status": lauf_status,
            "fehler": status.get("fehler"),
            "fortgesetzt": bool(fortsetzen_ab_kapitel),
        })
        if status.get("abgeschlossen") and status.get("nach_fertig_herunterfahren"):
            _automatik_herunterfahren_ausloesen(settings, projekt_root, status)


def _automatik_herunterfahren_ausloesen(settings: Settings, projekt_root: Path, status: dict) -> None:
    """Plant nach einem sauber abgeschlossenen Lauf das Herunterfahren des PCs
    (Vorlauf herunterfahren.VORLAUF_SEKUNDEN, in der die Oberflaeche Sound
    spielt und einen Abbrechen-Button zeigt). Nie bei Stopp/Fehler, und nicht,
    solange in einem ANDEREN Projekt noch ein Automatik-Lauf aktiv ist."""
    try:
        if automatik.anderer_lauf_aktiv(settings.projects_dir, projekt_root):
            status["log"].append("PC wird nicht heruntergefahren: in einem anderen Projekt läuft noch ein Automatikmodus.")
        else:
            herunterfahren.planen()
            status["herunterfahren_geplant_bis"] = time.time() + herunterfahren.VORLAUF_SEKUNDEN
            status["log"].append(
                f"PC fährt in {herunterfahren.VORLAUF_SEKUNDEN} Sekunden herunter (Abbrechen im Schreiben-Tab möglich)."
            )
    except herunterfahren.HerunterfahrenFehler as e:
        logger.warning("Automatikmodus: Herunterfahren fehlgeschlagen: %s", e)
        status["log"].append(f"Herunterfahren fehlgeschlagen: {e}")
    automatik.status_schreiben(projekt_root, status)


@router.post("/{ordner:path}/automatik/start")
async def automatik_start(ordner: str, anfrage: AutomatikStartAnfrage,
                           background_tasks: BackgroundTasks,
                           ssh_ziel_id: str | None = Query(None),
                           settings: Settings = Depends(get_settings),
                           benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    if automatik.status_lesen(projekt_root)["laeuft"]:
        raise HTTPException(409, "Automatikmodus läuft für dieses Projekt bereits.")
    if anfrage.nach_fertig_herunterfahren and not herunterfahren.moeglich():
        raise HTTPException(400, "Herunterfahren ist nur möglich, wenn das Backend unter Windows läuft.")
    background_tasks.add_task(
        _automatik_lauf, settings, projekt_root, ssh_ziel_id, anfrage.max_durchlaeufe, anfrage.fortsetzen,
        anfrage.automatisch_bestaetigen, anfrage.nur_neue_kapitel, anfrage.speicherkontrolle_gestoppt,
        anfrage.nach_fertig_sound, anfrage.nach_fertig_herunterfahren,
    )
    return {"gestartet": True}


@router.get("/{ordner:path}/automatik/fortsetzen-vorschau", response_model=AutomatikFortsetzenVorschau)
def automatik_fortsetzen_vorschau(ordner: str, settings: Settings = Depends(get_settings),
                                   benutzer: Benutzer = Depends(get_current_user)):
    """Was wuerde ein "Weitere Kapitel schreiben"-Lauf (nur_neue_kapitel=True)
    tun? Reine Datei-/Kapitelplan-Auswertung, KEIN LLM-Aufruf - dient dem
    Kontroll-/Bestaetigungsschritt vor dem inkrementellen Erweitern einer
    begonnenen Geschichte (siehe frontend/src/pages/SchreibenPage.tsx):
    zeigt an, wie viele Kapitel geplant/geschrieben sind, welches als
    Naechstes drankaeme und - besonders wichtig - welche "Stand nach Kapitel
    N"-Zusammenfassung als Anknuepfpunkt dient, damit der Nutzer vor dem Start
    pruefen kann, dass daran korrekt angeknuepft wird."""
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    projekt = projekt_root / "projekt"
    geruest_text = pd.lies(pd.geruest_datei(projekt), pflicht=False, ersatz="")
    letztes = g.letztes_geplantes_kapitel(geruest_text) if geruest_text else None
    geschrieben = sorted(
        pd.kapitelnummer_aus_dateiname(p) for p in pd.vorhandene_kapitel(projekt)
    )

    naechstes: int | None = None
    if letztes:
        n = 1
        while n <= letztes and pd.kapitel_datei(projekt, n).exists():
            n += 1
        naechstes = n if n <= letztes else None
    zu_schreiben = list(range(naechstes, letztes + 1)) if (naechstes and letztes) else []

    anknuepfpunkt: AutomatikAnknuepfpunkt | None = None
    if naechstes and naechstes > 1:
        vorgaenger = naechstes - 1
        stand_pfad = pd.stand_datei(projekt, vorgaenger)
        kapitel_pfad = pd.kapitel_datei(projekt, vorgaenger)
        stand_vorhanden = stand_pfad.exists()
        veraltet = (
            stand_vorhanden and kapitel_pfad.exists()
            and kapitel_pfad.stat().st_mtime > stand_pfad.stat().st_mtime + 1
        )
        anknuepfpunkt = AutomatikAnknuepfpunkt(
            kapitel=vorgaenger,
            stand_vorhanden=stand_vorhanden,
            stand_text=pd.lies(stand_pfad, pflicht=False, ersatz="") or None if stand_vorhanden else None,
            stand_veraltet=bool(veraltet),
        )

    return AutomatikFortsetzenVorschau(
        geplant_bis=letztes,
        kapitelplan=g.kapitelplan_erkennen(geruest_text) if geruest_text else {},
        geschrieben=geschrieben,
        naechstes_kapitel=naechstes,
        zu_schreiben=zu_schreiben,
        anknuepfpunkt=anknuepfpunkt,
    )


@router.get("/{ordner:path}/automatik/status", response_model=AutomatikStatusAntwort)
def automatik_status(ordner: str, settings: Settings = Depends(get_settings),
                      benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    status = automatik.status_lesen(projekt_root)
    return AutomatikStatusAntwort(
        **status, fortsetzbar=automatik.fortsetzbar(status), herunterfahren_moeglich=herunterfahren.moeglich(),
    )


@router.get("/{ordner:path}/automatik/verlauf", response_model=list[AutomatikVerlaufEintrag])
def automatik_verlauf(ordner: str, settings: Settings = Depends(get_settings),
                       benutzer: Benutzer = Depends(get_current_user)):
    """Dauerhaftes Protokoll aller bisherigen Automatik-Laeufe dieses
    Projekts (siehe app/core/automatik.py:verlauf_eintrag_anhaengen) -
    unabhaengig vom aktuellen Status, der nur den letzten Lauf zeigt."""
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    return automatik.verlauf_lesen(projekt_root)


@router.post("/{ordner:path}/automatik/stop")
def automatik_stop(ordner: str, settings: Settings = Depends(get_settings),
                    benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    status = automatik.status_lesen(projekt_root)
    if status["laeuft"]:
        status["stop_angefordert"] = True
        automatik.status_schreiben(projekt_root, status)
    return {"stop_angefordert": True}


@router.post("/{ordner:path}/automatik/herunterfahren-abbrechen")
def automatik_herunterfahren_abbrechen(ordner: str, settings: Settings = Depends(get_settings),
                                        benutzer: Benutzer = Depends(get_current_user)):
    """Bricht das nach einem fertigen Lauf geplante Herunterfahren ab
    (`shutdown /a`). Schlaegt fehl, wenn nichts (mehr) geplant ist."""
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    status = automatik.status_lesen(projekt_root)
    try:
        herunterfahren.abbrechen()
    except herunterfahren.HerunterfahrenFehler as e:
        raise HTTPException(409, f"Herunterfahren lässt sich nicht mehr abbrechen: {e}") from e
    status["herunterfahren_geplant_bis"] = None
    status["nach_fertig_herunterfahren"] = False
    status["log"].append("Herunterfahren abgebrochen.")
    automatik.status_schreiben(projekt_root, status)
    return {"abgebrochen": True}


@router.post("/{ordner:path}/automatik/resten-bestaetigen")
def automatik_resten_bestaetigen(ordner: str, settings: Settings = Depends(get_settings),
                                  benutzer: Benutzer = Depends(get_current_user)):
    """Quittiert die im Protokoll des letzten Laufs verbliebenen Reste
    (uebersprungene Funde, unbekannte Woerter) manuell als erledigt - sonst
    zeigt die Projektliste "Automatik fertig - Reste pruefen" dauerhaft an,
    auch nachdem sie im Tab "Pruefen & Anwenden"/"Rechtschreibung" laengst
    durchgesehen wurden (das Protokoll ist ein eingefrorener Schnappschuss
    des Laufs, kein live mitgefuehrter Zustand)."""
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    status = automatik.status_lesen(projekt_root)
    if status["laeuft"]:
        raise HTTPException(409, "Automatikmodus läuft noch für dieses Projekt.")
    status["resten_bestaetigt"] = True
    automatik.status_schreiben(projekt_root, status)
    return {"resten_bestaetigt": True}


@router.post("/{ordner:path}/pruefen/{n}", response_model=BefundeAntwort)
async def pruefen(ordner: str, n: int, ssh_ziel_id: str | None = Query(None),
                   settings: Settings = Depends(get_settings),
                   benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    projekt = projekt_root / "projekt"
    kapiteltext = pd.lies(pd.kapitel_datei(projekt, n))
    with ollama_basis_url(settings, ssh_ziel_id) as base_url:
        return await _pruefe_kapitel(settings, projekt, base_url, n, kapiteltext)


@router.post("/{ordner:path}/befunde/{n}/{befund_id}/synthese", response_model=Befund)
async def befund_synthese(ordner: str, n: int, befund_id: str, ssh_ziel_id: str | None = Query(None),
                           settings: Settings = Depends(get_settings),
                           benutzer: Benutzer = Depends(get_current_user)) -> Befund:
    """Button "Zusammenführen" bei einem Konflikt-Fund (siehe
    app/core/befunde_merge.py: mehrere Pruefer-Rollen mit sich
    widersprechenden Vorschlaegen fuer dieselbe Textstelle - bisher ohne
    weiteren KI-Aufruf zusammengefuehrt, dadurch aber ohne Uebernehmen-
    Option, siehe app/core/geruest.py:BEFUND_SYNTHESE_SYSTEM). Fasst die
    Anmerkungen+Einzelvorschlaege PER GEZIELTEM, vom Nutzer ausgeloestem
    Aufruf (nicht automatisch bei jedem /pruefen-Lauf) zu einem gemeinsamen
    Ersatztext zusammen, setzt bei einem plausiblen Ergebnis vorschlag im
    gespeicherten befunde_{n}.json und schaltet konflikt auf False, damit
    der Fund danach wie jeder normale Fund per "Uebernehmen" anwendbar ist.
    konflikt_vorschlaege bleibt als Historie der urspruenglichen
    Einzelmeinungen erhalten."""
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    projekt = projekt_root / "projekt"
    datei = pd.befunde_datei(projekt, n)
    if not datei.exists():
        raise HTTPException(404, f"Befunde zu Kapitel {n} nicht gefunden.")
    antwort = BefundeAntwort.model_validate_json(pd.lies(datei))
    ziel = next((b for b in antwort.befunde if b.id == befund_id), None)
    if ziel is None:
        raise HTTPException(404, f"Fund {befund_id} nicht gefunden.")
    if not ziel.konflikt or not ziel.konflikt_vorschlaege:
        raise HTTPException(400, "Dieser Fund ist kein Konflikt mehrerer Prüfer.")

    anmerkungen = "\n\n".join(f"{b.quelle}: {b.text}" for b in ziel.beschreibungen)
    vorschlaege_block = "\n\n".join(f"{v.quelle}-Vorschlag: {v.text}" for v in ziel.konflikt_vorschlaege)
    user = (
        f"=== ALTER TEXT ===\n{ziel.fundstelle}\n\n"
        f"=== ANMERKUNGEN DER PRÜFER ===\n{anmerkungen}\n\n"
        f"=== EINZELVORSCHLÄGE DER PRÜFER (widersprechen sich) ===\n{vorschlaege_block}"
    )
    with ollama_basis_url(settings, ssh_ziel_id) as base_url:
        ergebnis, _meta = await _sammle_stream(settings, base_url, "befund_synthese", g.BEFUND_SYNTHESE_SYSTEM, user)

    ergebnis = ergebnis.strip()
    fehl = not ergebnis or vorschlag_verdaechtig(ziel.fundstelle, ergebnis)
    if not fehl:
        # Zusaetzlich pruefen, ob der zusammengefuehrte Text einen an die
        # Fundstelle angrenzenden Satz mit-zitiert und damit beim Splicen
        # dupliziert wuerde (fuenftes Fehlerbild, siehe
        # app/core/befunde_merge.py:vorschlag_dupliziert_kontext) - der
        # Synthese-Prompt liefert bewusst "genug Kontext", das ist genau die
        # Situation, in der das passiert.
        kapiteltext = pd.lies(pd.kapitel_datei(projekt, n), pflicht=False, ersatz="")
        stelle = finde_fundstelle(kapiteltext, ziel.fundstelle) if kapiteltext else None
        if stelle and vorschlag_dupliziert_kontext(kapiteltext, stelle[0], stelle[1], ergebnis):
            fehl = True
    if fehl:
        raise HTTPException(
            502, "Die KI hat keinen brauchbaren zusammengeführten Vorschlag geliefert - bitte manuell entscheiden.",
        )

    ziel.vorschlag = ergebnis
    ziel.konflikt = False
    datei.write_text(antwort.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return ziel


@router.post("/{ordner:path}/stand/{n}")
async def stand(ordner: str, n: int, ssh_ziel_id: str | None = Query(None),
                 settings: Settings = Depends(get_settings),
                 benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    with ollama_basis_url(settings, ssh_ziel_id) as base_url:
        text, auto_export = await _stand_ausfuehren(settings, projekt_root, base_url, n)
    return {"stand": text, "auto_export": auto_export}


@router.post("/{ordner:path}/export")
def export(ordner: str, settings: Settings = Depends(get_settings),
           benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    ganz = _export_ausfuehren(projekt_root)
    # projekt_root.name statt hartcodiert "gesamt" - traegt (nach dem Fix
    # der Ordner-Umbenennung) den eigentlichen Geschichtennamen, siehe
    # app/core/projekt_dateien.py:projektordner_umbenennen.
    return {"gesamt": ganz, "dateiname": f"{projekt_root.name}.md"}


@router.get("/{ordner:path}/export/pdf")
def export_pdf(ordner: str, settings: Settings = Depends(get_settings),
                benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    projekt = projekt_root / "projekt"
    kapitel_dateien = pd.vorhandene_kapitel(projekt)
    if not kapitel_dateien:
        raise HTTPException(404, "Keine Kapitel gefunden.")
    geruest_text = pd.lies(pd.geruest_datei(projekt), pflicht=False, ersatz="")
    epoche = pd.epoche_von_projekt(projekt_root)
    einleitungssatz_vorlage = pd.lies(pd.einleitungssatz_datei(projekt), pflicht=False, ersatz="") or None
    kapitel = [(pd.kapitelnummer_aus_dateiname(p), pd.lies(p)) for p in kapitel_dateien]
    cover_datei = pd.cover_datei(projekt)
    cover_bytes = cover_datei.read_bytes() if cover_datei.exists() else None
    pdf_bytes = buch_pdf_erzeugen(geruest_text, epoche, kapitel, cover_bytes=cover_bytes,
                                   einleitungssatz_vorlage=einleitungssatz_vorlage)
    # ordner kann bei aktivierten Epoche-Unterordnern einen "/" enthalten
    # (z.B. "Mittelalter/Im-Feuer-gestaehlt") - als Dateiname nur den
    # eigentlichen Projektnamen verwenden, kein "/" im Dateinamen.
    dateiname = projekt_root.name
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{dateiname}.pdf"'},
    )


def _hauptfiguren_aussehen_block(settings: Settings, username: str,
                                  projekt_root: Path, geruest_text: str) -> str:
    """Ergaenzt den Cover-Prompt-Kontext um das im Personen-Fundus hinterlegte
    Aussehen der (bis zu zwei) Hauptfiguren dieser Geschichte - der
    Geruest-'## Figuren'-Abschnitt selbst fuehrt kein Aussehen-Feld. Leerer
    String, wenn keine Epoche/kein Fundus/kein passender Eintrag mit Aussehen
    vorliegt (dann bleibt es beim reinen Szenen-Cover wie bisher)."""
    namen = g.hauptfiguren_namen(geruest_text, max_anzahl=2)
    if not namen:
        return ""
    epoche = pd.epoche_von_projekt(projekt_root)
    if not epoche:
        return ""
    fundus_text = pd.lies(fundus_datei(settings, username), pflicht=False, ersatz="")
    if not fundus_text:
        return ""
    eintraege = fundus_core.figuren_aussehen(fundus_text, epoche, namen)
    if not eintraege:
        return ""
    zeilen = "\n".join(f"- {name}: {beschreibung}" for name, beschreibung in eintraege)
    return (
        "\n\n=== AUSSEHEN DER HAUPTFIGUREN (aus dem Personen-Fundus) ===\n"
        + zeilen
    )


@router.post("/{ordner:path}/cover/prompt-vorschlagen", response_model=CoverPromptAntwort)
async def cover_prompt_vorschlagen(ordner: str, ssh_ziel_id: str | None = Query(None),
                                    settings: Settings = Depends(get_settings),
                                    benutzer: Benutzer = Depends(get_current_user)):
    """Fasst geruest.md (+ das Aussehen der Hauptfiguren aus dem Personen-
    Fundus, siehe _hauptfiguren_aussehen_block) per Text-KI-Ziel (ssh_ziel_id,
    wie bei /pruefen und /stand) zu einem deutschen Bildprompt-Entwurf
    zusammen - siehe app/core/geruest.py:COVER_PROMPT_SYSTEM. Liefert nur den
    Prompt-Text, generiert noch KEIN Bild (siehe cover_generieren(), die den
    Prompt vor der sd-server-Anfrage erst ins Englische uebersetzt)."""
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    projekt = projekt_root / "projekt"
    geruest_text = pd.lies(pd.geruest_datei(projekt), pflicht=False, ersatz="")
    if not geruest_text:
        raise HTTPException(404, "Kein Gerüst gefunden.")
    kontext = geruest_text + _hauptfiguren_aussehen_block(
        settings, benutzer.username, projekt_root, geruest_text,
    )
    with ollama_basis_url(settings, ssh_ziel_id) as base_url:
        modell = rollen_modell_override(settings, "cover_prompt")
        try:
            prompt, _meta = await _sammle_antwort(
                base_url, "cover_prompt", g.COVER_PROMPT_SYSTEM, kontext,
                modell_override=modell,
            )
        except OllamaFehler as e:
            raise HTTPException(502, str(e)) from e
    return CoverPromptAntwort(prompt=g.cover_prompt_hochformat_sicherstellen(prompt.strip()))


def _cover_log_eintrag_anlegen(
    projekt: Path, bild_bytes: bytes, herkunft: str,
    prompt_deutsch: str = "", prompt_englisch: str = "", kommentar: str = "",
    modell: str = "",
) -> None:
    """Haengt NACH dem Schreiben von cover.png einen neuen Verlaufs-Eintrag an
    cover_log.json an (siehe app/core/cover_log.py) und legt eine eigene
    Bild-Kopie unter cover_log/<id>.png ab - der neue Eintrag wird sofort
    aktiv, da sein Bild ja gerade erst als cover.png geschrieben wurde."""
    log_pfad = pd.cover_log_datei(projekt)
    eintraege, _aktive_id = cl.log_parsen(pd.lies(log_pfad, pflicht=False, ersatz=""))
    eintrag = cl.CoverLogEintrag(
        id=cl.neue_id(), zeitpunkt=cl.jetzt_iso(), herkunft=herkunft,
        prompt_deutsch=prompt_deutsch, prompt_englisch=prompt_englisch,
        kommentar=kommentar, modell=modell,
    )
    eintraege.append(eintrag)
    bild_pfad = pd.cover_log_bild_datei(projekt, eintrag.id)
    bild_pfad.parent.mkdir(parents=True, exist_ok=True)
    bild_pfad.write_bytes(bild_bytes)
    log_pfad.write_text(cl.log_serialisieren(eintraege, eintrag.id), encoding="utf-8")


async def _bildki_container_pruefen(settings: Settings, bild_ziel_id: str,
                                    bild_modell: str, schreibt: bool,
                                    trotz_schreibens: bool) -> str | None:
    """Liefert den Container, der für dieses Bildmodell noch gestartet werden
    muss (None: läuft schon oder nicht fernsteuerbar). Läuft gerade ein
    Automatik-Lauf, VORHER per 409 die Performance-Warnung erzwingen
    (Frontend: "auf eigene Gefahr"); erst mit trotz_schreibens=True wird der
    Container mitten im Lauf gestartet."""
    container = ath.BILD_MODELL_CONTAINER.get(bild_modell)
    if not container or not athene_steuerung_verfuegbar(settings, bild_ziel_id):
        return None
    try:
        host = await asyncio.to_thread(athene_status, settings, bild_ziel_id, [container])
    except ath.SteuerFehler:
        return None
    laeuft = next((c["running"] for c in host["containers"] if c["name"] == container), True)
    if laeuft:
        return None
    if schreibt and not trotz_schreibens:
        raise HTTPException(409, detail={
            "code": "bildki_aus_waehrend_schreiben",
            "container": container,
            "text": (
                f"Das Bild-Modell ({container}) ist heruntergefahren, weil gerade "
                f"geschrieben wird. Es jetzt hochzufahren belegt mehrere GB RAM, "
                f"drückt den KI-Host womöglich in den Swap und verlangsamt den "
                f"laufenden Text. Trotzdem generieren?"
            ),
        })
    return container


async def _bildki_vorbereiten(settings: Settings, bild_ziel_id: str, bild_modell: str,
                              container: str | None, schreibt: bool) -> None:
    """Erst Speicher freimachen, dann die Bild-KI starten. Text- und Bild-Modell
    passen nicht gleichzeitig auf eine 16-GB-Karte (Vorfall 2026-12-22: Gemma
    26B blieb nach der Prompt-Übersetzung geladen, Krea 2 lagerte minutenlang
    um). Beim Schreiben bleibt das Text-Modell geladen."""
    if not schreibt:
        with ollama_basis_url(settings, bild_ziel_id) as base_url:
            await modelle_entladen(base_url)
    if not container:
        return
    try:
        await asyncio.to_thread(athene_container_setzen, settings, bild_ziel_id, container, "start")
    except ath.SteuerFehler as e:
        # z.B. ein Steuer-Dienst, der den Container nicht kennt - läuft er
        # trotzdem, klappt die Erzeugung; sonst meldet sie "nicht erreichbar".
        logging.getLogger(__name__).warning("Bild-Container %s nicht gestartet: %s", container, e)
        return
    with bild_basis_url(settings, bild_ziel_id, modell=bild_modell) as base_url:
        try:
            await bild_generierung.warte_bis_bereit(base_url)
        except BildGenerierungFehler as e:
            raise HTTPException(502, str(e)) from e


@router.post("/{ordner:path}/cover/generieren")
async def cover_generieren(ordner: str, anfrage: CoverGenerierenAnfrage,
                            bild_ziel_id: str = Query(...),
                            ssh_ziel_id: str | None = Query(None),
                            trotz_schreibens: bool = Query(False),
                            settings: Settings = Depends(get_settings),
                            benutzer: Benutzer = Depends(get_current_user)):
    """Erzeugt das eigentliche Deckblattbild ueber sd-server (siehe
    app/core/bild_generierung.py) und speichert es als projekt/cover.png.
    bild_ziel_id waehlt das KI-Ziel, anfrage.bild_modell ("flux"/"pony")
    welche der beiden dort ggf. laufenden sd-server-Instanzen genutzt wird
    (siehe app/services.py:bild_basis_url) - unabhaengig vom Text-KI-Ziel aus
    cover_prompt_vorschlagen(), auch wenn in der Praxis meist dasselbe
    KI-Ziel (Athene) beides bedient. anfrage.prompt ist Deutsch (der User
    tippt/korrigiert im Frontend auf Deutsch, siehe
    g.COVER_PROMPT_SYSTEM) - wird hier per ssh_ziel_id erst ins Englische
    uebersetzt (g.COVER_PROMPT_UEBERSETZEN_SYSTEM), bevor sd-server ihn
    bekommt, das nur englische Prompts sauber versteht.
    g.cover_prompt_hochformat_sicherstellen() stellt zusaetzlich sicher, dass
    der Hochformat-Hinweis vorne steht, auch wenn der User ihn aus dem vom
    Vorschlag uebernommenen Text geloescht oder einen eigenen Prompt ganz
    ohne ihn eingetippt hat. Die Uebersetzung selbst ist bei beiden Modellen
    identisch (reine woertliche Uebersetzung ohne Content-Filterung, siehe
    g.COVER_PROMPT_UEBERSETZEN_SYSTEM) - modellspezifisch wird der Prompt erst
    in bild_generierung.cover_generierung_parameter() ergaenzt (Pony:
    Score-Tag-Praefix + LoRA/Sampler/CFG)."""
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    projekt = projekt_root / "projekt"
    schreibt = bool(automatik.status_lesen(projekt_root).get("laeuft"))
    container = await _bildki_container_pruefen(
        settings, bild_ziel_id, anfrage.bild_modell, schreibt, trotz_schreibens,
    )
    with ollama_basis_url(settings, ssh_ziel_id) as text_base_url:
        text_modell = rollen_modell_override(settings, "cover_prompt")
        try:
            prompt_englisch, _meta = await _sammle_antwort(
                text_base_url, "cover_prompt", g.COVER_PROMPT_UEBERSETZEN_SYSTEM,
                g.cover_prompt_hochformat_sicherstellen(anfrage.prompt),
                modell_override=text_modell,
            )
        except OllamaFehler as e:
            raise HTTPException(502, str(e)) from e
    parameter = bild_generierung.cover_generierung_parameter(
        anfrage.bild_modell, prompt_englisch.strip()
    )
    await _bildki_vorbereiten(settings, bild_ziel_id, anfrage.bild_modell, container, schreibt)
    with bild_basis_url(settings, bild_ziel_id, modell=anfrage.bild_modell) as base_url:
        try:
            bild_bytes = await bild_generierung.generiere_cover(base_url, **parameter)
        except BildGenerierungFehler as e:
            raise HTTPException(502, str(e)) from e
    pd.cover_datei(projekt).write_bytes(bild_bytes)
    _cover_log_eintrag_anlegen(
        projekt, bild_bytes, herkunft="generiert",
        prompt_deutsch=anfrage.prompt, prompt_englisch=parameter["prompt"],
        modell=anfrage.bild_modell,
    )
    return {"gespeichert": True}


@router.post("/{ordner:path}/cover/hochladen")
async def cover_hochladen(ordner: str, datei: UploadFile = File(...), kommentar: str = Form(""),
                           settings: Settings = Depends(get_settings),
                           benutzer: Benutzer = Depends(get_current_user)):
    """Alternative zur KI-Generierung oben: ein von Hand erzeugtes Titelbild
    (z.B. kostenlos ueber eine Web-Oberflaeche wie Google AI Studio erstellt
    und heruntergeladen) direkt als cover.png uebernehmen, ohne dass das
    Projekt ein eigenes Bild-KI-Ziel braucht. Nimmt PNG/JPEG/WEBP entgegen,
    normalisiert intern immer zu PNG (siehe
    app/core/bild_generierung.py:cover_aus_upload_normalisieren). kommentar
    ist optional - z.B. um festzuhalten, in welcher externen KI (Google AI
    Studio, ...) das hochgeladene Bild entstanden ist (siehe
    app/core/cover_log.py)."""
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    projekt = projekt_root / "projekt"
    rohdaten = await datei.read()
    try:
        png_bytes = bild_generierung.cover_aus_upload_normalisieren(rohdaten)
    except BildGenerierungFehler as e:
        raise HTTPException(400, str(e)) from e
    pd.cover_datei(projekt).write_bytes(png_bytes)
    _cover_log_eintrag_anlegen(projekt, png_bytes, herkunft="hochgeladen", kommentar=kommentar.strip())
    return {"gespeichert": True}


@router.get("/{ordner:path}/cover")
def cover_lesen(ordner: str, settings: Settings = Depends(get_settings),
                 benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    cover_datei = pd.cover_datei(projekt_root / "projekt")
    if not cover_datei.exists():
        raise HTTPException(404, "Kein Titelbild vorhanden.")
    return Response(content=cover_datei.read_bytes(), media_type="image/png")


def _cover_log_lesen(projekt: Path) -> tuple[list[cl.CoverLogEintrag], str | None]:
    return cl.log_parsen(pd.lies(pd.cover_log_datei(projekt), pflicht=False, ersatz=""))


def _cover_log_eintrag_finden(eintraege: list[cl.CoverLogEintrag], eintrag_id: str) -> cl.CoverLogEintrag:
    for eintrag in eintraege:
        if eintrag.id == eintrag_id:
            return eintrag
    raise HTTPException(404, f"Verlaufs-Eintrag '{eintrag_id}' nicht gefunden.")


@router.get("/{ordner:path}/cover/log", response_model=CoverLogAntwort)
def cover_log_lesen(ordner: str, settings: Settings = Depends(get_settings),
                     benutzer: Benutzer = Depends(get_current_user)):
    """Liefert den kompletten Titelbild-Verlauf dieses Projekts (Metadaten
    ohne Bilddaten, siehe app/core/cover_log.py) - jeder Eintrag entstand
    durch einen Aufruf von cover_generieren()/cover_hochladen() oben."""
    projekt = projekt_pfad(settings, benutzer.username, ordner) / "projekt"
    eintraege, aktive_id = _cover_log_lesen(projekt)
    return CoverLogAntwort(
        eintraege=[
            CoverLogEintragAntwort(
                id=e.id, zeitpunkt=e.zeitpunkt, herkunft=e.herkunft,
                prompt_deutsch=e.prompt_deutsch, prompt_englisch=e.prompt_englisch, kommentar=e.kommentar,
            )
            for e in eintraege
        ],
        aktive_id=aktive_id,
    )


@router.get("/{ordner:path}/cover/log/{eintrag_id}/bild")
def cover_log_bild_lesen(ordner: str, eintrag_id: str, settings: Settings = Depends(get_settings),
                          benutzer: Benutzer = Depends(get_current_user)):
    projekt = projekt_pfad(settings, benutzer.username, ordner) / "projekt"
    bild_pfad = pd.cover_log_bild_datei(projekt, eintrag_id)
    if not bild_pfad.exists():
        raise HTTPException(404, "Bild für diesen Verlaufs-Eintrag nicht gefunden.")
    return Response(content=bild_pfad.read_bytes(), media_type="image/png")


@router.put("/{ordner:path}/cover/log/{eintrag_id}/kommentar")
def cover_log_kommentar_setzen(ordner: str, eintrag_id: str, anfrage: CoverLogKommentarAnfrage,
                                settings: Settings = Depends(get_settings),
                                benutzer: Benutzer = Depends(get_current_user)):
    """Aendert NUR den Kommentar eines Verlaufs-Eintrags - z.B. um
    nachtraeglich festzuhalten, welche externe KI fuer ein hochgeladenes
    Bild genutzt wurde, oder wie ein generierter Versuch ausgefallen ist."""
    projekt = projekt_pfad(settings, benutzer.username, ordner) / "projekt"
    eintraege, aktive_id = _cover_log_lesen(projekt)
    eintrag = _cover_log_eintrag_finden(eintraege, eintrag_id)
    eintrag.kommentar = anfrage.kommentar
    pd.cover_log_datei(projekt).write_text(cl.log_serialisieren(eintraege, aktive_id), encoding="utf-8")
    return {"gespeichert": True}


@router.post("/{ordner:path}/cover/log/{eintrag_id}/aktivieren")
def cover_log_aktivieren(ordner: str, eintrag_id: str, settings: Settings = Depends(get_settings),
                          benutzer: Benutzer = Depends(get_current_user)):
    """Springt im Verlauf zu einem frueheren Versuch zurueck (oder wieder
    vor): kopiert dessen gespeichertes Bild erneut nach cover.png, ohne
    einen neuen Verlaufs-Eintrag anzulegen - der bestehende Eintrag wird
    einfach wieder als aktiv markiert."""
    projekt = projekt_pfad(settings, benutzer.username, ordner) / "projekt"
    eintraege, _aktive_id = _cover_log_lesen(projekt)
    _cover_log_eintrag_finden(eintraege, eintrag_id)
    bild_pfad = pd.cover_log_bild_datei(projekt, eintrag_id)
    if not bild_pfad.exists():
        raise HTTPException(404, "Bild für diesen Verlaufs-Eintrag nicht gefunden.")
    pd.cover_datei(projekt).write_bytes(bild_pfad.read_bytes())
    pd.cover_log_datei(projekt).write_text(cl.log_serialisieren(eintraege, eintrag_id), encoding="utf-8")
    return {"gespeichert": True}


@router.post("/{ordner:path}/cover/log/{eintrag_id}/loeschen")
def cover_log_eintrag_loeschen(ordner: str, eintrag_id: str, settings: Settings = Depends(get_settings),
                                benutzer: Benutzer = Depends(get_current_user)):
    """POST statt DELETE: app/api/projects.py registriert DELETE
    "/{ordner:path}" (Projekt loeschen) VOR diesem Router (siehe main.py) -
    der greedy path-Konverter wuerde einen DELETE-Aufruf hierher faelschlich
    als Projekt-Loeschung mit ordner="<ordner>/cover/log/<id>" interpretieren."""
    projekt = projekt_pfad(settings, benutzer.username, ordner) / "projekt"
    eintraege, aktive_id = _cover_log_lesen(projekt)
    eintrag = _cover_log_eintrag_finden(eintraege, eintrag_id)
    eintraege.remove(eintrag)
    if aktive_id == eintrag_id:
        aktive_id = None
    pd.cover_log_bild_datei(projekt, eintrag_id).unlink(missing_ok=True)
    pd.cover_log_datei(projekt).write_text(cl.log_serialisieren(eintraege, aktive_id), encoding="utf-8")
    return {"gelöscht": True}


@router.post("/{ordner:path}/zusammenfassen")
def zusammenfassen(ordner: str, von: int | None = None, bis: int | None = None,
                    settings: Settings = Depends(get_settings),
                    benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    projekt = projekt_root / "projekt"
    if von is None or bis is None:
        return {"gesamt": _export_ausfuehren(projekt_root), "dateiname": f"{projekt_root.name}.md"}
    if von > bis:
        von, bis = bis, von
    alle = pd.vorhandene_kapitel(projekt)
    ausgewaehlt = [p for p in alle if von <= pd.kapitelnummer_aus_dateiname(p) <= bis]
    if not ausgewaehlt:
        raise HTTPException(404, f"Keine Kapitel im Bereich {von}-{bis} gefunden.")
    ganz = "\n\n".join(pd.lies(p) for p in ausgewaehlt)
    # Geschichtenname + Kapitelnummern als Suffix (z.B. "Die-Reise_2_3.md")
    # statt generischem "zusammen_02-03.md" - so bleibt auch bei mehreren
    # Zwischenstaenden erkennbar, zu welcher Geschichte und welchem
    # Kapitelbereich die Datei gehoert. Landet im Story-Root, nicht im
    # projekt/-Arbeitsdateien-Unterordner (siehe _export_ausfuehren).
    ziel_name = f"{projekt_root.name}_{von}_{bis}.md"
    pd.schreib(projekt_root / ziel_name, ganz, force=True)
    return {"datei": ziel_name, "inhalt": ganz}


@router.get("/{ordner:path}/rechtschreibung/{n}", response_model=RechtschreibAntwort)
def rechtschreibung(ordner: str, n: int, ssh_ziel_id: str | None = Query(None),
                     settings: Settings = Depends(get_settings),
                     benutzer: Benutzer = Depends(get_current_user)):
    projekt = projekt_pfad(settings, benutzer.username, ordner) / "projekt"
    text = pd.lies(pd.kapitel_datei(projekt, n))
    unbekannt = h.hunspell_unbekannte_woerter(text, exec_fn=_hunspell_exec_fn(settings, ssh_ziel_id))
    if unbekannt is None:
        return RechtschreibAntwort(unbekannte_woerter=[], hunspell_verfuegbar=False)
    woerter_mit_satz = []
    for w in unbekannt:
        position = h.wort_position_finden(text, w)
        woerter_mit_satz.append(RechtschreibWort(
            wort=w, satz=h.satz_mit_wort_finden(text, w),
            start=position[0] if position else None,
            end=position[1] if position else None,
        ))
    return RechtschreibAntwort(unbekannte_woerter=woerter_mit_satz, hunspell_verfuegbar=True)
