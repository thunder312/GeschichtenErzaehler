"""Austauschformat fuer das Gerüst: Export/Import als JSON-Datei.

Zweck: Das Gerüst (Rahmen, Figuren, Konflikt, Kapitelplan ...) laesst sich als
EINE JSON-Datei aus einem Projekt exportieren, extern (von Hand oder von einer
fremden KI) ausfuellen/erweitern und wieder als NEUES Projekt importieren -
inklusive Personen (die zusaetzlich in den Personen-Fundus der Epoche wandern).

JSON kennt keine Kommentare. Die Anleitung steht deshalb im Feld
"_anleitung" ganz oben in der Datei (siehe ANLEITUNG) - sie ist so
geschrieben, dass eine fremde KI die Datei ohne weiteren Kontext korrekt
befuellen kann. Beim Import wird "_anleitung" ignoriert.

Aufbau analog app/core/geruest_ki.py: reine Funktionen ohne I/O, die
Orchestrierung (Projekt anlegen, Fundus fuettern) liegt in
app/api/geruest_austausch.py. Das erzeugte geruest.md nutzt exakt das
Kapitelplan-Bullet-Format von frontend/src/utils/kapitelplan.ts bzw.
app/core/geruest_ki.py:_kapitel_block, damit der Gerüst-Editor es normal
als Kapitel-Karten und Personen-Karten oeffnet.
"""
from __future__ import annotations

import re
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, ValidationError

from app.core import analysator as an
from app.core import architekt as arch
from app.core import geruest as g

FORMAT_KENNUNG = "geschichtenerzaehler-geruest"
FORMAT_VERSION = 1

FUNKTIONEN = (
    "Exposition",
    "Erregendes Moment",
    "Steigende Handlung",
    "Höhepunkt/Peripetie",
    "Fallende Handlung",
    "Auflösung/Lösung",
)
JUGENDSCHUTZ_STUFEN = ("Voll", "Angedeutet", "Jugendfrei")
TEMPUS_WERTE = ("Vergangenheitsform", "Präsens")

ANLEITUNG = [
    "ANLEITUNG - bitte VOLLSTÄNDIG lesen, bevor du diese Datei ausfüllst.",
    "Diese Datei beschreibt das GERÜST (den Plan) einer Geschichte für die Software 'GeschichtenErzähler'. "
    "Aus dem Gerüst schreibt eine andere KI später die eigentliche Geschichte Kapitel für Kapitel. "
    "Du schreibst hier also KEINE Prosa, keine Dialoge und keine Beispielsätze - nur den PLAN in knappen, "
    "aber konkreten Sätzen.",
    "DEINE AUFGABE: Fülle alle Felder mit Inhalt. Behalte die Struktur (Feldnamen, Klammern, Anführungszeichen) "
    "EXAKT bei. Antworte mit der vollständigen JSON-Datei, ohne Erklärung davor oder danach, ohne Markdown-Codezaun.",
    "GÜLTIGES JSON: Alle Schlüssel und Texte in doppelten Anführungszeichen. Kein Komma nach dem letzten Eintrag einer "
    "Liste oder eines Objekts. Anführungszeichen innerhalb eines Textes als \\\" schreiben. Keine Kommentare in der Datei. "
    "Zeilenumbrüche innerhalb eines Textes sind nicht nötig - schreibe jeden Text als eine Zeile.",
    "FELDNAMEN NICHT ÄNDERN und KEINE ERFUNDENEN FELDNAMEN hinzufügen: Nicht bekannte Felder werden beim Import "
    "stillschweigend verworfen. Zusätzlichen Inhalt, der in kein Feld passt, kannst du in 'weitere_abschnitte' "
    "ablegen (siehe unten).",
    "KAPITEL SIND ERWEITERBAR: Die Liste 'kapitel' darf beliebig viele Einträge haben (mindestens 1). Die Beispiel-"
    "Kapitel in der Vorlage sind nur Muster - ergänze so viele weitere Kapitel, wie die Geschichte braucht (kopiere "
    "dazu einen kompletten Kapitel-Block, setze ein Komma dazwischen und fülle ihn neu aus). Die Reihenfolge in der "
    "Liste ist die Reihenfolge der Geschichte; die Nummerierung (Kapitel 1, 2, 3 ...) vergibt der Import selbst, "
    "schreibe KEINE Kapitelnummer in den Titel. Jedes Kapitel hat IMMER alle Felder, die in der Vorlage stehen. "
    "Ein Kapitel ohne eines dieser Felder wird beim Import abgelehnt.",
    "FIGUREN SIND ERWEITERBAR: Die Liste 'figuren' darf beliebig viele Personen enthalten. Jede Figur hat alle Felder "
    "(alter, stand_rolle, eigenschaften, aussehen, ziel, angst, geheimnis, entwicklungsbogen). Was nicht bekannt ist, "
    "bleibt ein leerer Text \"\". Hauptfiguren zuerst. Zusätzliche Eigenschaften, die in kein Feld passen, kommen als Text "
    "in 'weitere_angaben' der Figur. Jeder Name, der in einem Kapitel unter 'anwesende_figuren' steht, MUSS als Figur "
    "in der Liste 'figuren' vorkommen - exakt gleich geschrieben.",
    "PFLICHTFELDER (dürfen nicht leer sein): titel, epoche (siehe unten), rahmen.jahr, konflikt, mindestens eine Figur "
    "mit name, mindestens ein Kapitel; je Kapitel: titel, ort, anwesende_figuren, ereignis, zielwortzahl, "
    "funktion_im_spannungsbogen, stand_der_liebeshandlung, zustand_am_kapitelende.",
    "FELD 'epoche': Name der Epoche/des Settings in der App, in die das Projekt importiert wird (z.B. \"Regency\"). Ist "
    "der Name der App nicht bekannt, lass den Wert unverändert - die Auswahl erfolgt dann beim Import von Hand.",
    "FELD 'rahmen.jahr': vierstellige Jahreszahl, in der die Geschichte spielt (z.B. \"1815\"). Nur Ziffern. Fiktive "
    "Welten bekommen ein passendes Jahr der Vorlage oder eine ausgedachte Jahreszahl.",
    "FELD 'rahmen.jugendschutz_stufe': genau einer der Werte \"Voll\", \"Angedeutet\", \"Jugendfrei\". 'Voll' = Intimität "
    "darf ausgeschrieben werden, 'Angedeutet' = nur romantisch angedeutet, 'Jugendfrei' = nichts Intimes über Küsse hinaus.",
    "FELD 'rahmen.tempus': genau \"Vergangenheitsform\" oder \"Präsens\". 'rahmen.erzaehlperspektive': z.B. \"Dritte Person\" "
    "oder \"Ich-Erzähler\".",
    "FELD 'kapitel[].zielwortzahl': ganze Zahl (Wörter, z.B. 1500). Übliche Spanne 1000 bis 2000. KEIN Text wie 'ca.'.",
    "FELD 'kapitel[].funktion_im_spannungsbogen': genau EINER dieser sechs Werte, sonst nichts: "
    "\"Exposition\", \"Erregendes Moment\", \"Steigende Handlung\", \"Höhepunkt/Peripetie\", \"Fallende Handlung\", "
    "\"Auflösung/Lösung\". Der Bogen läuft einmal durch: genau EIN Höhepunkt (bei ca. 75 % der Kapitel), "
    "'Auflösung/Lösung' nur im letzten Kapitel.",
    "FELD 'kapitel[].anwesende_figuren': Liste der Namen (z.B. [\"Anna\", \"Lord Byron\"]), wie in 'figuren' geschrieben.",
    "FELD 'kapitel[].ort': ein konkreter, benannter Schauplatz (kein 'ein Dorf', sondern z.B. 'Gasthaus Zum Hirschen in "
    "Rothenfeld'). Ortswechsel im Kapitel: \"A; dann B\".",
    "FELD 'kapitel[].vergangene_zeit': wie viel erzählte Zeit seit Ende des Vorkapitels vergangen ist (z.B. \"zwei Wochen "
    "später\"). Bei Kapitel 1 leer lassen (\"\"), ab Kapitel 2 ausfüllen.",
    "FELD 'kapitel[].ereignis': 3 bis 5 vollständige Sätze mit der konkreten Handlung - wer tut was, wo, warum. Kein "
    "Stichwort, keine Ein-Halbsatz-Zusammenfassung. Jedes Ereignis kommt nur EINMAL in der Geschichte vor.",
    "FELD 'kapitel[].stand_der_liebeshandlung': 1-2 Sätze, wie weit die Beziehung zwischen den Figuren in diesem Kapitel "
    "ist (entwickelt sich von Kapitel zu Kapitel). Gibt es keine Liebeshandlung, schreibe \"entfällt\".",
    "FELD 'kapitel[].zustand_am_kapitelende': 1-2 Sätze - Ort, Tageszeit, Verfassung der Figuren am Ende des Kapitels. Das ist "
    "die Ausgangslage des nächsten Kapitels; 'vergangene_zeit' und 'ort' des Folgekapitels müssen dazu passen. Das "
    "LETZTE Kapitel löst den Kernkonflikt vollständig auf - kein offener Cliffhanger.",
    "FELD 'ausgangslage': Zustand der Welt VOR Kapitel 1 (Ort, Jahreszeit, Tageszeit, wer ist wo, was liegt bereit) in "
    "wenigen Sätzen.",
    "OPTIONALE FELDER (dürfen leer bleiben, aber nicht fehlen): unerhoerte_begebenheit (das eine ungewöhnliche Ereignis, "
    "auf das die Geschichte zuläuft - ein Satz), nebenstrang, offene_punkte, anrede_konventionen (wer wen duzt/siezt, "
    "z.B. \"Anna und Lord Byron siezen sich durchgehend\"), verbotsliste, stilproben.",
    "'weitere_abschnitte': Liste von Objekten {\"ueberschrift\": \"...\", \"text\": \"...\"} für alles, was in kein anderes Feld "
    "passt (z.B. Weltregeln, Magiesystem, Glossar). Darf leer sein: [].",
    "'verbotsliste': Wörter/Wendungen, die der Autor nicht verwenden soll (z.B. anachronistische Begriffe), als Text. Leer "
    "lassen = die Vorgabe der Epoche bleibt unverändert. 'stilproben': kurze Vorbild-Ausschnitte; leer lassen ist in Ordnung.",
    "INHALTLICHE KONSISTENZ (wird beim Lesen der Datei vorausgesetzt): Eine tote Figur ist nie 'anwesend'. Namen, Titel und "
    "Anreden bleiben in allen Kapiteln gleich. Zeitangaben passen zur Epoche (keine Begriffe, die es im Jahr der Geschichte "
    "nicht gab). Explizite Intimität nur zwischen eindeutig volljährigen Figuren.",
    "FORMAT-KENNUNG: Die Felder 'format' und 'version' unverändert lassen. Dieses Feld '_anleitung' darfst du stehen "
    "lassen oder löschen.",
]


# --------------------------------------------------------------------------
# Eingabe-Modelle: tolerant gegenueber typischen KI-Ungenauigkeiten
# --------------------------------------------------------------------------

def _zu_text(wert: Any) -> str:
    """None -> "", Zahl -> Text, Liste -> '; '-getrennt. Alles andere roh."""
    if wert is None:
        return ""
    if isinstance(wert, bool):
        return "ja" if wert else "nein"
    if isinstance(wert, (int, float)):
        return str(wert)
    if isinstance(wert, (list, tuple)):
        return "; ".join(_zu_text(w) for w in wert if _zu_text(w))
    if isinstance(wert, dict):
        return "; ".join(f"{k}: {_zu_text(v)}" for k, v in wert.items() if _zu_text(v))
    return str(wert)


def _zu_namensliste(wert: Any) -> list[str]:
    if wert is None:
        return []
    if isinstance(wert, str):
        teile = re.split(r"\s*[,;]\s*|\s+und\s+", wert)
    elif isinstance(wert, (list, tuple)):
        teile = [_zu_text(w) for w in wert]
    else:
        teile = [_zu_text(wert)]
    return [t.strip() for t in teile if t and t.strip()]


def _zu_ganzzahl(wert: Any) -> int:
    """Auch '1.500', '1500 Wörter', 'ca. 1.200' -> Zahl; sonst 0."""
    if isinstance(wert, bool) or wert is None:
        return 0
    if isinstance(wert, (int, float)):
        return int(wert)
    treffer = re.search(r"\d[\d.,]*", str(wert))
    if not treffer:
        return 0
    try:
        return int(re.sub(r"[.,]", "", treffer.group(0)))
    except ValueError:
        return 0


Text = Annotated[str, BeforeValidator(_zu_text)]
Namen = Annotated[list[str], BeforeValidator(_zu_namensliste)]
Zahl = Annotated[int, BeforeValidator(_zu_ganzzahl)]


class _Basis(BaseModel):
    model_config = ConfigDict(extra="ignore")


class AustauschRahmen(_Basis):
    jahr: Text = ""
    zeitangabe: Text = ""
    ort: Text = ""
    jahreszeit: Text = ""
    erzaehlperspektive: Text = "Dritte Person"
    tempus: Text = "Vergangenheitsform"
    tonlage: Text = ""
    jugendschutz_stufe: Text = "Voll"
    weitere_angaben: Annotated[list[str], BeforeValidator(
        lambda w: [] if w in (None, "") else ([_zu_text(x) for x in w] if isinstance(w, list) else [_zu_text(w)]),
    )] = []


class AustauschFigur(_Basis):
    name: Text = ""
    alter: Text = ""
    stand_rolle: Text = ""
    eigenschaften: Text = ""
    aussehen: Text = ""
    ziel: Text = ""
    angst: Text = ""
    geheimnis: Text = ""
    entwicklungsbogen: Text = ""
    weitere_angaben: Text = ""


class AustauschKapitel(_Basis):
    titel: Text = ""
    vergangene_zeit: Text = ""
    ort: Text = ""
    anwesende_figuren: Namen = []
    ereignis: Text = ""
    zielwortzahl: Zahl = 0
    funktion_im_spannungsbogen: Text = ""
    stand_der_liebeshandlung: Text = ""
    zustand_am_kapitelende: Text = ""


class AustauschAbschnitt(_Basis):
    ueberschrift: Text = ""
    text: Text = ""


class AustauschGeruest(_Basis):
    format: Text = FORMAT_KENNUNG
    version: Zahl = FORMAT_VERSION
    epoche: Text = ""
    titel: Text = ""
    rahmen: AustauschRahmen = AustauschRahmen()
    unerhoerte_begebenheit: Text = ""
    figuren: list[AustauschFigur] = []
    konflikt: Text = ""
    nebenstrang: Text = ""
    offene_punkte: Text = ""
    kapitel: list[AustauschKapitel] = []
    ausgangslage: Text = ""
    anrede_konventionen: Text = ""
    weitere_abschnitte: list[AustauschAbschnitt] = []
    verbotsliste: Text = ""
    stilproben: Text = ""


# --------------------------------------------------------------------------
# Hilfen
# --------------------------------------------------------------------------

def _einzeilig(text: str) -> str:
    return " ".join(text.split())


def _titel_bereinigen(text: str) -> str:
    return re.sub(r"[*_`#]+", "", _einzeilig(text)).strip()


def _freitext(text: str) -> str:
    """Mehrzeiliger Abschnittstext: Zeilenenden vereinheitlichen und verhindern,
    dass eine Zeile mit '# ' oder '## ' einen neuen Gerüst-Abschnitt aufmacht."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    # "# X"/"## X" -> fett statt Ueberschrift. "### X" bleibt (Unterpunkte der
    # Ausgangslage), AUSSER es heisst "Kapitelplan": der Parser in geruest.py
    # (##\s*Kapitelplan) hielte auch "### Kapitelplan" fuer den echten Abschnitt.
    text = re.sub(r"(?m)^#{1,2}[ \t]+(.+?)[ \t]*$", r"**\1**", text)
    return re.sub(r"(?mi)^#{3,6}[ \t]*(Kapitelplan)[ \t]*$", r"\1", text)


def _norm(s: str) -> str:
    s = s.lower().strip()
    for a, b in (("ä", "a"), ("ö", "o"), ("ü", "u"), ("ß", "ss"), ("ae", "a"), ("oe", "o"), ("ue", "u")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


_RESERVIERTE_ABSCHNITTE = {
    _norm(n) for n in (
        "Rahmen", "Titel", "Unerhörte Begebenheit", "Figuren", "Konflikt", "Nebenstrang",
        "Offene Punkte", "Kapitelplan", "Ausgangslage vor Kapitel eins", "Anrede-Konventionen", "Regeln",
    )
}


def _satz(wert: str) -> str:
    wert = _einzeilig(wert).rstrip(". ")
    return wert


# --------------------------------------------------------------------------
# Daten -> geruest.md
# --------------------------------------------------------------------------

def _figur_zeile(f: AustauschFigur) -> str:
    felder = [
        ("Alter", f.alter), ("Stand/Rolle", f.stand_rolle), ("Eigenschaften", f.eigenschaften),
        ("Aussehen", f.aussehen), ("Ziel", f.ziel), ("Größte Angst", f.angst),
        ("Geheimnis", f.geheimnis), ("Entwicklungsbogen", f.entwicklungsbogen),
    ]
    teile = [f"{label}: {_satz(wert)}." for label, wert in felder if _satz(wert)]
    if _satz(f.weitere_angaben):
        teile.append(_satz(f.weitere_angaben) + ".")
    name = _titel_bereinigen(f.name).rstrip(":").strip()
    return f"*   **{name}:** {' '.join(teile)}".rstrip()


def _kapitel_block(k: AustauschKapitel, nummer: int) -> str:
    ziel = max(100, round(k.zielwortzahl / 50) * 50)
    figuren = ", ".join(k.anwesende_figuren)
    return "\n".join([
        f"*   **Kapitel {an.zahlwort(nummer)}: {_titel_bereinigen(k.titel)}**",
        f"    *   Vergangene Zeit: {_einzeilig(k.vergangene_zeit)}",
        f"    *   Ort: {_einzeilig(k.ort)}",
        f"    *   Anwesende Figuren: {_einzeilig(figuren)}",
        f"    *   Ereignis: {_einzeilig(k.ereignis)}",
        f"    *   Zielwortzahl: ca. {ziel} Wörter.",
        f"    *   Funktion im Spannungsbogen: {_einzeilig(k.funktion_im_spannungsbogen)}",
        f"    *   Stand der Liebeshandlung: {_einzeilig(k.stand_der_liebeshandlung)}",
        f"    *   Zustand am Kapitelende: {_einzeilig(k.zustand_am_kapitelende)}",
    ])


def _rahmen_body(r: AustauschRahmen) -> str:
    stufe = next((s for s in JUGENDSCHUTZ_STUFEN if s.lower() == r.jugendschutz_stufe.strip().lower()), "Voll")
    tempus = "Präsens" if re.search(r"pr[aä]sens|gegenwart", r.tempus, re.IGNORECASE) else "Vergangenheitsform"
    jahr = re.sub(r"\D", "", r.jahr)
    zeit = f"Jahr {jahr}"
    if _einzeilig(r.zeitangabe):
        zeit += f", {_einzeilig(r.zeitangabe)}"
    zeilen = [f"*   **Zeitangabe:** {zeit}", f"*   **Ort:** {_einzeilig(r.ort)}"]
    if _einzeilig(r.jahreszeit):
        zeilen.append(f"*   **Jahreszeit:** {_einzeilig(r.jahreszeit)}")
    zeilen += [
        f"*   **Erzählperspektive:** {_einzeilig(r.erzaehlperspektive) or 'Dritte Person'}",
        f"*   **Tempus:** {tempus}",
        f"*   **Tonlage:** {_einzeilig(r.tonlage)}",
        f"*   **Jugendschutz-Stufe:** Jugendschutz-Stufe: {stufe}",
        "*   **Autor-Modell:** Autor-Modell: Mistral",
    ]
    zeilen += [f"*   {_einzeilig(w)}" for w in r.weitere_angaben if _einzeilig(w)]
    return "\n".join(zeilen)


def geruest_bauen(d: AustauschGeruest) -> str:
    """Setzt aus den (validierten) Daten ein vollstaendiges geruest.md zusammen
    - gleiche Abschnitte und Reihenfolge wie der Gerüst-Editor sie erwartet."""
    abschnitte = [
        "# STORY-GERUEST",
        f"## Rahmen\n{_rahmen_body(d.rahmen)}",
        f"## Titel\n{_titel_bereinigen(d.titel)}",
    ]
    if _einzeilig(d.unerhoerte_begebenheit):
        abschnitte.append(f"## Unerhörte Begebenheit\n{_freitext(d.unerhoerte_begebenheit)}")
    abschnitte.append("## Figuren\n" + "\n".join(_figur_zeile(f) for f in d.figuren))
    abschnitte.append(f"## Konflikt\n{_freitext(d.konflikt)}")
    abschnitte.append(f"## Nebenstrang\n{_freitext(d.nebenstrang)}")
    abschnitte.append(f"## Offene Punkte\n{_freitext(d.offene_punkte)}")
    abschnitte.append(
        "## Kapitelplan\n" + "\n".join(_kapitel_block(k, i) for i, k in enumerate(d.kapitel, start=1)),
    )
    if _einzeilig(d.ausgangslage):
        abschnitte.append(f"## Ausgangslage vor Kapitel eins\n{_freitext(d.ausgangslage)}")
    if _einzeilig(d.anrede_konventionen):
        abschnitte.append(f"## Anrede-Konventionen\n{_freitext(d.anrede_konventionen)}")
    for a in d.weitere_abschnitte:
        if _einzeilig(a.ueberschrift) and _einzeilig(a.text):
            abschnitte.append(f"## {_titel_bereinigen(a.ueberschrift)}\n{_freitext(a.text)}")
    abschnitte.append(an.regeln_text_bauen().strip())
    return "\n\n".join(a.strip() for a in abschnitte) + "\n"


# --------------------------------------------------------------------------
# Validierung
# --------------------------------------------------------------------------

def _pydantic_fehler_text(e: ValidationError) -> list[str]:
    return [f"{'.'.join(str(p) for p in f['loc'])}: {f['msg']}" for f in e.errors()]


def _name_kurz(name: str) -> set[str]:
    teile = {t for t in re.split(r"\s+", _norm(name)) if len(t) >= 3}
    return teile | {_norm(name)}


def pruefen(daten: Any) -> tuple[AustauschGeruest | None, list[str], list[str]]:
    """(Modell, Fehler, Hinweise). Fehler blockieren den Import, Hinweise nicht.
    Das Modell ist nur bei leerer Fehlerliste gesetzt."""
    if not isinstance(daten, dict):
        return None, ["Die Datei muss ein JSON-Objekt (geschweifte Klammern) enthalten."], []
    kennung = daten.get("format")
    if kennung not in (None, FORMAT_KENNUNG):
        return None, [f"Unbekanntes Format '{kennung}' - erwartet wird '{FORMAT_KENNUNG}'."], []
    try:
        d = AustauschGeruest.model_validate(daten)
    except ValidationError as e:
        return None, _pydantic_fehler_text(e), []

    fehler: list[str] = []
    hinweise: list[str] = []

    if d.version > FORMAT_VERSION:
        fehler.append(f"Die Datei hat Version {d.version}, diese App kennt nur bis Version {FORMAT_VERSION}.")
    if not _titel_bereinigen(d.titel):
        fehler.append("titel fehlt.")
    if not re.fullmatch(r"\d{3,4}", re.sub(r"\s", "", d.rahmen.jahr)):
        fehler.append('rahmen.jahr fehlt oder ist keine Jahreszahl (z.B. "1815").')
    if not _einzeilig(d.konflikt):
        fehler.append("konflikt fehlt.")
    if _einzeilig(d.rahmen.jugendschutz_stufe) and d.rahmen.jugendschutz_stufe.strip().lower() not in {
        s.lower() for s in JUGENDSCHUTZ_STUFEN
    }:
        hinweise.append(
            f"rahmen.jugendschutz_stufe '{d.rahmen.jugendschutz_stufe}' unbekannt - 'Voll' verwendet.",
        )

    figuren_namen: list[str] = []
    if not d.figuren:
        fehler.append("Es ist keine Figur angegeben (Liste 'figuren').")
    for i, f in enumerate(d.figuren, start=1):
        name = _titel_bereinigen(f.name).rstrip(":").strip()
        if not name:
            fehler.append(f"figuren[{i}]: name fehlt.")
        elif name.lower() in (n.lower() for n in figuren_namen):
            fehler.append(f"figuren[{i}]: Name '{name}' kommt mehrfach vor.")
        else:
            figuren_namen.append(name)
    bekannte = [_name_kurz(n) for n in figuren_namen]

    if not d.kapitel:
        fehler.append("Es ist kein Kapitel angegeben (Liste 'kapitel').")
    for i, k in enumerate(d.kapitel, start=1):
        pflicht = {
            "titel": _titel_bereinigen(k.titel), "ort": _einzeilig(k.ort), "ereignis": _einzeilig(k.ereignis),
            "funktion_im_spannungsbogen": _einzeilig(k.funktion_im_spannungsbogen),
            "stand_der_liebeshandlung": _einzeilig(k.stand_der_liebeshandlung),
            "zustand_am_kapitelende": _einzeilig(k.zustand_am_kapitelende),
        }
        for feld, wert in pflicht.items():
            if not wert:
                fehler.append(f"kapitel[{i}]: {feld} fehlt.")
        if not k.anwesende_figuren:
            fehler.append(f"kapitel[{i}]: anwesende_figuren fehlt.")
        if k.zielwortzahl <= 0:
            fehler.append(f"kapitel[{i}]: zielwortzahl fehlt (ganze Zahl, z.B. 1500).")
        if i > 1 and not _einzeilig(k.vergangene_zeit):
            hinweise.append(f"Kapitel {i}: vergangene_zeit ist leer - der Autor wählt dann den Zeitsprung selbst.")
        funktion = _einzeilig(k.funktion_im_spannungsbogen)
        if funktion and funktion.lower() not in {f.lower() for f in FUNKTIONEN}:
            hinweise.append(f"Kapitel {i}: Funktion '{funktion}' ist keiner der sechs Standardwerte (als Freitext übernommen).")
        for n in k.anwesende_figuren:
            if bekannte and not any(_name_kurz(n) & b for b in bekannte):
                hinweise.append(f"Kapitel {i}: '{n}' steht nicht in der Figurenliste.")

    for a in d.weitere_abschnitte:
        if _norm(a.ueberschrift) in _RESERVIERTE_ABSCHNITTE:
            fehler.append(
                f"weitere_abschnitte: Überschrift '{a.ueberschrift}' ist reserviert (hat ein eigenes Feld).",
            )

    if fehler:
        return None, fehler, hinweise

    kapitelplan_fehler = g.kapitelplan_pruefen(geruest_bauen(d))
    if kapitelplan_fehler:
        return None, kapitelplan_fehler, hinweise
    return d, [], list(dict.fromkeys(hinweise))


# --------------------------------------------------------------------------
# geruest.md -> Daten (Export)
# --------------------------------------------------------------------------

_ABSCHNITT_KOPF = re.compile(r"^##(?!#)[ \t]*(.+?)[ \t]*$", re.MULTILINE)


def _abschnitte(geruest: str) -> list[tuple[str, str]]:
    geruest = geruest.replace("\r\n", "\n")
    treffer = list(_ABSCHNITT_KOPF.finditer(geruest))
    ergebnis = []
    for i, m in enumerate(treffer):
        ende = treffer[i + 1].start() if i + 1 < len(treffer) else len(geruest)
        ergebnis.append((m.group(1).strip(), geruest[m.end():ende].strip()))
    return ergebnis


_BULLET = re.compile(r"^[ \t]*[*+-][ \t]*\*{0,2}[ \t]*([^:*\n]+?)[ \t]*\*{0,2}[ \t]*:[ \t]*\*{0,2}[ \t]*(.*)$")


def _bullets(body: str) -> list[tuple[str, str]]:
    ergebnis: list[tuple[str, str]] = []
    for zeile in body.splitlines():
        m = _BULLET.match(zeile)
        if m:
            ergebnis.append((m.group(1).strip(), m.group(2).replace("**", "").strip()))
        elif ergebnis and zeile.strip():
            label, wert = ergebnis[-1]
            ergebnis[-1] = (label, f"{wert} {zeile.strip()}".strip())
    return ergebnis


# Rahmen im Architekt-Format als EIN kommagetrennter Satz ("Jahr: 1250, Ort: ...")
_KOMMA_LABEL = re.compile(r"(?:^|,)\s*([A-ZÄÖÜ][A-Za-zäöüÄÖÜß\-/ ]{1,30}?):\s*")


def _rahmen_lesen(body: str, geruest: str) -> AustauschRahmen:
    bullets = _bullets(body)
    if not bullets:
        einzeiler = " ".join(body.split())
        treffer = list(_KOMMA_LABEL.finditer(einzeiler))
        if len(treffer) >= 2:
            bullets = [
                (m.group(1).strip(),
                 einzeiler[m.end():treffer[i + 1].start() if i + 1 < len(treffer) else len(einzeiler)].strip())
                for i, m in enumerate(treffer)
            ]
    r = AustauschRahmen(jahr="", erzaehlperspektive="", tempus="Vergangenheitsform", jugendschutz_stufe="Voll")
    weitere: list[str] = []
    for label, wert in bullets:
        k = _norm(label)
        if k in ("zeitangabe", "jahr"):
            if k == "jahr" and wert.isdigit():
                continue  # reine Jahreszahl: steht ohnehin in rahmen.jahr
            r.zeitangabe = re.sub(r"^Jahre?\s*[:\-]?\s*\d{1,5}\s*[,;.]?\s*", "", wert, flags=re.IGNORECASE).strip()
        elif k in ("ort", "ort und region", "schauplatz"):
            r.ort = wert
        elif k == "jahreszeit":
            r.jahreszeit = wert
        elif k in ("erzahlperspektive", "erzaehlperspektive", "perspektive"):
            r.erzaehlperspektive = wert
        elif k == "tempus":
            r.tempus = "Präsens" if re.search(r"pr[aä]sens|gegenwart", wert, re.IGNORECASE) else "Vergangenheitsform"
        elif k in ("tonlage", "ton"):
            r.tonlage = wert
        elif "jugendschutz" in k or "autor modell" in k or "automatische fortsetzung" in k:
            continue
        else:
            weitere.append(f"{label}: {wert}")
    jahr = g.jahr_erkennen(geruest)
    r.jahr = jahr if jahr.isdigit() else ""
    r.jugendschutz_stufe = g.jugendschutz_stufe_erkennen(geruest).capitalize()
    r.erzaehlperspektive = r.erzaehlperspektive or "Dritte Person"
    r.weitere_angaben = weitere
    return r


_FIGUR_FELD_LABEL = re.compile(
    r"(?:^|(?<=[.!?;)\s]))(Alter|Stand/Rolle|Rang/Titel/Stand|Stand|Rolle|Eigenschaften|Aussehen|Ziel|"
    r"Gr[öo]ßte Angst|Groesste Angst|Angst|Geheimnis|Entwicklungsbogen)\s*:\s*",
)
_FIGUR_FELD_ZIEL = {
    "alter": "alter", "stand/rolle": "stand_rolle", "rang/titel/stand": "stand_rolle", "stand": "stand_rolle",
    "rolle": "stand_rolle", "eigenschaften": "eigenschaften", "aussehen": "aussehen", "ziel": "ziel",
    "größte angst": "angst", "groesste angst": "angst", "angst": "angst", "geheimnis": "geheimnis",
    "entwicklungsbogen": "entwicklungsbogen",
}
_FIGUR_BULLET = re.compile(r"^[ \t]*(?:[*+-][ \t]+)?\*\*[ \t]*([^*\n]+?)[ \t]*\*\*[ \t]*:?[ \t]*(.*)$")


def _figur_lesen(name: str, details: str) -> AustauschFigur:
    name = name.rstrip(":").strip()
    f = AustauschFigur(name=name)
    treffer = list(_FIGUR_FELD_LABEL.finditer(details))
    if not treffer:
        f.weitere_angaben = details.strip()
        return f
    rest = [details[:treffer[0].start()].strip()]
    for i, m in enumerate(treffer):
        ende = treffer[i + 1].start() if i + 1 < len(treffer) else len(details)
        wert = details[m.end():ende].strip().rstrip(".").strip()
        feld = _FIGUR_FELD_ZIEL[m.group(1).lower()]
        if getattr(f, feld):
            rest.append(f"{m.group(1)}: {wert}")
        else:
            setattr(f, feld, wert)
    f.weitere_angaben = " ".join(t for t in rest if t).strip()
    return f


def _figuren_lesen(body: str) -> list[AustauschFigur] | None:
    figuren: list[tuple[str, str]] = []
    for zeile in body.splitlines():
        m = _FIGUR_BULLET.match(zeile)
        if m:
            figuren.append((m.group(1), m.group(2)))
        elif figuren and zeile.strip():
            n, d = figuren[-1]
            figuren[-1] = (n, f"{d} {zeile.strip()}".strip())
    if not figuren:
        return None
    return [_figur_lesen(n, d) for n, d in figuren]


_KAPITEL_KOPF = re.compile(
    r"^[ \t]*(?:[*-][ \t]*)?\*\*[ \t]*Kapitel[ \t]+(?:\d+|[a-zA-ZäöüÄÖÜß]+)[ \t]*:[ \t]*([^\n*]*?)\*\*",
    re.IGNORECASE | re.MULTILINE,
)
_KAPITEL_FELDER = (
    "Vergangene Zeit", "Ort", "Anwesende Figuren", "Ereignis", "Zielwortzahl",
    "Funktion im Spannungsbogen", "Stand der Liebeshandlung", "Zustand am Kapitelende",
)
_KAPITEL_FELD_LABEL = re.compile(
    r"^[ \t]*[*-]?[ \t]*\*{0,2}[ \t]*(" + "|".join(_KAPITEL_FELDER) + r")[ \t]*:[ \t]*\*{0,2}[ \t]*",
    re.IGNORECASE | re.MULTILINE,
)


def _kapitel_lesen(body: str) -> list[AustauschKapitel]:
    koepfe = list(_KAPITEL_KOPF.finditer(body))
    ergebnis = []
    for i, m in enumerate(koepfe):
        ende = koepfe[i + 1].start() if i + 1 < len(koepfe) else len(body)
        block = body[m.end():ende]
        labels = list(_KAPITEL_FELD_LABEL.finditer(block))
        werte: dict[str, str] = {}
        for j, lm in enumerate(labels):
            wende = labels[j + 1].start() if j + 1 < len(labels) else len(block)
            wert = re.sub(r"\*+[ \t\n]*$", "", block[lm.end():wende]).strip()
            kanonisch = next(f for f in _KAPITEL_FELDER if f.lower() == lm.group(1).lower())
            werte[kanonisch] = " ".join(wert.split())
        zahlen = re.findall(r"(\d[\d.,]*)[ \t]*W(?:oe|ö)rter", werte.get("Zielwortzahl", ""), re.IGNORECASE)
        ergebnis.append(AustauschKapitel(
            titel=m.group(1).strip(),
            vergangene_zeit=werte.get("Vergangene Zeit", ""),
            ort=werte.get("Ort", ""),
            anwesende_figuren=werte.get("Anwesende Figuren", ""),
            ereignis=werte.get("Ereignis", ""),
            zielwortzahl=_zu_ganzzahl(zahlen[-1]) if zahlen else 0,
            funktion_im_spannungsbogen=werte.get("Funktion im Spannungsbogen", ""),
            stand_der_liebeshandlung=werte.get("Stand der Liebeshandlung", ""),
            zustand_am_kapitelende=werte.get("Zustand am Kapitelende", ""),
        ))
    return ergebnis


def geruest_zu_daten(geruest: str, epoche: str, verbotsliste: str = "", stilproben: str = "") -> dict:
    """Wandelt ein vorhandenes geruest.md in das Austauschformat. Nicht
    erkannte Abschnitte landen vollstaendig in 'weitere_abschnitte' - der
    Export verliert also keinen Text."""
    d = AustauschGeruest(
        epoche=epoche, titel=g.titel_erkennen(geruest) or "",
        verbotsliste=verbotsliste.strip(), stilproben=stilproben.strip(),
    )
    weitere: list[AustauschAbschnitt] = []
    for heading, body in _abschnitte(geruest):
        k = _norm(heading)
        if k == "rahmen":
            d.rahmen = _rahmen_lesen(body, geruest)
        elif k == "titel":
            continue
        elif k == "unerhorte begebenheit":
            d.unerhoerte_begebenheit = body
        elif k == "figuren":
            figuren = _figuren_lesen(body)
            if figuren is None:
                weitere.append(AustauschAbschnitt(ueberschrift="Figuren (Rohtext)", text=body))
            else:
                d.figuren = figuren
        elif k == "konflikt":
            d.konflikt = body
        elif k == "nebenstrang":
            d.nebenstrang = body
        elif k == "offene punkte":
            d.offene_punkte = body
        elif k == "kapitelplan":
            d.kapitel = _kapitel_lesen(body)
            if not d.kapitel and body.strip():
                weitere.append(AustauschAbschnitt(ueberschrift="Kapitelplan (Rohtext)", text=body))
        elif k.startswith("ausgangslage"):
            d.ausgangslage = arch.ausgangslage_erkennen(geruest) or body
        elif k == "anrede konventionen":
            d.anrede_konventionen = body
        elif k == "regeln":
            continue
        elif body.strip():
            weitere.append(AustauschAbschnitt(ueberschrift=heading, text=body))
    d.weitere_abschnitte = weitere
    return ausgabe_dict(d)


def ausgabe_dict(d: AustauschGeruest, mit_anleitung: bool = True) -> dict:
    """Reihenfolge der Schluessel = Reihenfolge in der Datei ('_anleitung' zuerst)."""
    daten = {"_anleitung": ANLEITUNG} if mit_anleitung else {}
    daten.update(d.model_dump())
    daten["format"] = FORMAT_KENNUNG
    daten["version"] = FORMAT_VERSION
    # format/version nach vorn, direkt hinter die Anleitung
    kopf = {k: daten.pop(k) for k in ("_anleitung", "format", "version") if k in daten}
    return {**kopf, **daten}


def vorlage_daten(epoche: str = "") -> dict:
    """Leere Vorlage MIT zwei Beispielkapiteln und einer Beispielfigur - als
    Ausfuellmuster fuer Mensch oder KI (siehe ANLEITUNG)."""
    d = AustauschGeruest(
        epoche=epoche,
        titel="[Titel der Geschichte]",
        rahmen=AustauschRahmen(
            jahr="[vierstellige Jahreszahl, z.B. 1815]", zeitangabe="[optional: Zusatz wie 'Anfang Mai']",
            ort="[Hauptschauplatz mit Eigennamen]", jahreszeit="[optional]", erzaehlperspektive="Dritte Person",
            tempus="Vergangenheitsform", tonlage="[z.B. leidenschaftlich, tragisch, leicht]",
            jugendschutz_stufe="Voll", weitere_angaben=[],
        ),
        unerhoerte_begebenheit="[Das eine ungewöhnliche Ereignis, auf das die Geschichte zuläuft - ein Satz.]",
        figuren=[AustauschFigur(
            name="[Name der Hauptfigur]", alter="[Zahl]", stand_rolle="[Rang/Titel/Stand/Beruf]",
            eigenschaften="[2-4 Charakterzüge]", aussehen="[Statur, Haare, Kleidung]", ziel="[was will die Figur]",
            angst="[größte Angst]", geheimnis="[Geheimnis]", entwicklungsbogen="[Wandlung im Verlauf, ein Satz]",
            weitere_angaben="",
        )],
        konflikt="[Was will die Hauptfigur, was steht dagegen - ein bis zwei Sätze.]",
        nebenstrang="[optional: zweiter Handlungsfaden, sonst leer lassen]",
        offene_punkte="",
        kapitel=[
            AustauschKapitel(
                titel="[Untertitel Kapitel 1]", vergangene_zeit="", ort="[konkreter Schauplatz]",
                anwesende_figuren=["[Name der Hauptfigur]"],
                ereignis="[3-5 Sätze: wer tut was, wo, warum.]", zielwortzahl=1500,
                funktion_im_spannungsbogen="Exposition",
                stand_der_liebeshandlung="[1-2 Sätze, oder entfällt]",
                zustand_am_kapitelende="[1-2 Sätze: Ort, Tageszeit, Verfassung - Haken ins nächste Kapitel]",
            ),
            AustauschKapitel(
                titel="[Untertitel Kapitel 2]", vergangene_zeit="[z.B. drei Tage später]", ort="[konkreter Schauplatz]",
                anwesende_figuren=["[Name der Hauptfigur]"],
                ereignis="[3-5 Sätze: wer tut was, wo, warum.]", zielwortzahl=1500,
                funktion_im_spannungsbogen="Auflösung/Lösung",
                stand_der_liebeshandlung="[1-2 Sätze, oder entfällt]",
                zustand_am_kapitelende="[1-2 Sätze: Ort, Tageszeit, Verfassung]",
            ),
        ],
        ausgangslage="[Zustand der Welt vor Kapitel 1: Ort, Jahreszeit, Tageszeit, wer ist wo.]",
        anrede_konventionen="[optional: wer wen duzt/siezt]",
        weitere_abschnitte=[],
        verbotsliste="",
        stilproben="",
    )
    return ausgabe_dict(d)
