"""Gerüst-Austausch: Vorlage/Export/Import als JSON-Datei (siehe
app/core/geruest_austausch.py fuer Format und Anleitung).

- GET  /api/projects/geruest-vorlage?epoche=  leere, ausfuellbare Vorlage
- GET  /api/projects/{ordner}/geruest-export  Gerüst eines Projekts als JSON
- POST /api/projects/geruest-import           NEUES Projekt aus der JSON-Datei

Der Import legt immer ein neues Projekt an (nie ein bestehendes ueberschreiben)
und fuettert die Figuren zusaetzlich in den Personen-Fundus der Epoche.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from app.auth import get_current_user
from app.config import Settings, get_settings
from app.core import architekt as arch
from app.core import fundus as fu
from app.core import geruest as g
from app.core import geruest_austausch as ga
from app.core import projekt_dateien as pd
from app.schemas import Benutzer
from app.services import (
    epoche_vollstaendig_pruefen,
    fundus_datei,
    neuer_projekt_pfad,
    projekt_pfad,
    projekte_wurzel,
)

router = APIRouter(prefix="/api/projects", tags=["geruest-austausch"])


class GeruestImportAnfrage(BaseModel):
    daten: dict
    # Ziel-Epoche (Ordnername); leer -> Wert aus der Datei.
    epoche: str | None = None


class GeruestImportAntwort(BaseModel):
    ordner: str
    titel: str
    kapitel: int
    figuren_im_fundus: int
    hinweise: list[str]


def _json_antwort(daten: dict, dateiname: str) -> Response:
    return Response(
        content=json.dumps(daten, ensure_ascii=False, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{dateiname}"'},
    )


def _epoche_finden(settings: Settings, name: str) -> str | None:
    """Ordnername der Epoche zu 'name' - exakt, sonst ohne Gross-/Kleinschreibung,
    sonst mit '-' und ' ' gleichgesetzt (Anzeigename statt Ordnername)."""
    name = name.strip()
    if not name or not settings.epochen_dir.is_dir():
        return None
    ordner = [p.name for p in settings.epochen_dir.iterdir() if p.is_dir()]
    if name in ordner:
        return name
    ziel = name.lower().replace("-", " ")
    return next((o for o in ordner if o.lower().replace("-", " ") == ziel), None)


@router.get("/geruest-vorlage")
def geruest_vorlage(epoche: str = "", settings: Settings = Depends(get_settings),
                    benutzer: Benutzer = Depends(get_current_user)):
    gefunden = _epoche_finden(settings, epoche) if epoche else None
    return _json_antwort(ga.vorlage_daten(gefunden or epoche), "geruest-vorlage.json")


@router.get("/{ordner:path}/geruest-export")
def geruest_export(ordner: str, settings: Settings = Depends(get_settings),
                   benutzer: Benutzer = Depends(get_current_user)):
    projekt_root = projekt_pfad(settings, benutzer.username, ordner)
    unter = projekt_root / "projekt"
    geruest = pd.lies(pd.geruest_datei(unter), pflicht=False, ersatz="")
    if not geruest.strip():
        raise HTTPException(404, "Dieses Projekt hat noch kein Gerüst.")
    daten = ga.geruest_zu_daten(
        geruest,
        epoche=pd.epoche_von_projekt(projekt_root) or "",
        verbotsliste=pd.lies(pd.verbotsliste_datei(unter), pflicht=False, ersatz=""),
        stilproben=pd.lies(pd.stilproben_datei(unter), pflicht=False, ersatz=""),
    )
    name = (g.ordnername_aus_titel(g.titel_erkennen(geruest) or projekt_root.name)) + "-geruest.json"
    return _json_antwort(daten, name)


def _fundus_fuettern(settings: Settings, username: str, epoche: str, titel: str,
                      d: ga.AustauschGeruest) -> int:
    """Figuren in den Personen-Fundus der Epoche eintragen (rein additiv,
    bestehende Figuren bekommen nur die Geschichte angehaengt). Nicht-fatal:
    das Projekt ist zu diesem Zeitpunkt bereits angelegt."""
    figuren = [
        fu.FigurEintrag(
            name=f.name.strip(), alter=f.alter, stand=f.stand_rolle, eigenschaften=f.eigenschaften,
            aussehen=f.aussehen, ziel=f.ziel, angst=f.angst, geheimnis=f.geheimnis,
        )
        for f in d.figuren if f.name.strip() and fu.ist_plausibler_figurenname(f.name)
    ]
    if not figuren:
        return 0
    try:
        ziel = fundus_datei(settings, username)
        text = pd.lies(ziel, pflicht=False, ersatz=fu.leere_vorlage())
        pd.schreib(ziel, fu.figuren_zusammenfuehren(text, epoche, titel, figuren), force=True)
    except OSError:
        return 0
    return len(figuren)


@router.post("/geruest-import", response_model=GeruestImportAntwort, status_code=201)
def geruest_import(anfrage: GeruestImportAnfrage, settings: Settings = Depends(get_settings),
                   benutzer: Benutzer = Depends(get_current_user)):
    d, fehler, hinweise = ga.pruefen(anfrage.daten)
    if d is None:
        raise HTTPException(422, "Die Datei ist nicht importierbar:\n- " + "\n- ".join(fehler))

    gewuenscht = (anfrage.epoche or d.epoche).strip()
    epoche = _epoche_finden(settings, gewuenscht)
    if not epoche:
        vorhanden = sorted(p.name for p in settings.epochen_dir.iterdir() if p.is_dir()) \
            if settings.epochen_dir.is_dir() else []
        raise HTTPException(
            422,
            f"Epoche '{gewuenscht}' nicht gefunden - bitte eine vorhandene Epoche wählen "
            f"({', '.join(vorhanden) or 'keine vorhanden'}).",
        )
    epoche_ordner = settings.epochen_dir / epoche
    epoche_vollstaendig_pruefen(epoche_ordner, epoche)

    geruest_text = ga.geruest_bauen(d)
    titel = g.titel_erkennen(geruest_text) or d.titel.strip()

    # Mit dem Titel direkt anlegen (statt Platzhalter "neu" + Umbenennen): so
    # entfaellt der Ordner-Rename direkt nach dem Schreiben (Dropbox-Sperre).
    ziel = neuer_projekt_pfad(settings, benutzer.username, titel, epoche)
    pd.projekt_anlegen(ziel, epoche_ordner, settings.shared_personas_dir, epoche, None, None)
    unter = ziel / "projekt"
    pd.schreib(pd.geruest_datei(unter), geruest_text, force=True)

    ausgangslage = arch.ausgangslage_erkennen(geruest_text)
    if ausgangslage:
        pd.schreib(pd.stand_datei(unter, 0), "# STAND VOR KAPITEL EINS\n\n" + ausgangslage, force=True)
    if d.verbotsliste.strip():
        pd.schreib(pd.verbotsliste_datei(unter), d.verbotsliste.strip() + "\n", force=True)
    if d.stilproben.strip():
        pd.schreib(pd.stilproben_datei(unter), d.stilproben.strip() + "\n", force=True)

    anzahl = _fundus_fuettern(settings, benutzer.username, epoche, titel, d)
    if not ausgangslage:
        hinweise.append("Keine 'ausgangslage' angegeben - Kapitel 1 startet ohne festgelegte Ausgangsszene.")
    return GeruestImportAntwort(
        ordner=ziel.relative_to(projekte_wurzel(settings, benutzer.username)).as_posix(),
        titel=titel, kapitel=len(d.kapitel), figuren_im_fundus=anzahl, hinweise=hinweise,
    )
