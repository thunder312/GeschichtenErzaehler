"""FastAPI-Einstiegspunkt. Start (Entwicklung):

    cd backend
    python -m venv .venv && .venv\\Scripts\\activate   (Windows)
    pip install -r requirements.txt
    uvicorn app.main:app --reload --port 8000

Das Frontend (siehe /frontend) laeuft im Dev-Betrieb separat unter Vite
(Port 5173) und spricht dieses Backend unter http://localhost:8000 an
(CORS ist dafuer in app/config.py freigeschaltet). Fuer einen gebauten
Produktions-Build kann das Vite-dist/-Verzeichnis spaeter zusaetzlich hier
gemountet werden.
"""
import logging

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import analysator, architekt, auth, benutzer, dokumentation, einstellungen, epochen, fundus, geruest_austausch, geruest_ki, orte, persona_modelle, pipeline, projects, ssh_targets, sync, wissen
from app.auth import get_current_admin, get_current_user
from app.config import get_settings
from app.core import analysator as an
from app.core import automatik
from app.core import geruest_ki as gk
from app.core import uebersetzer as uebs
from app.core.ollama_client import OllamaFehler
from app.core.projekt_dateien import DateiFehlt
from app.core.ssh_manager import SSHVerbindungsFehler
from app.core.wissen import csv_einlesen
from app.db import init_db, wissen_anzahl, wissen_einfuegen
from app.migration import layout_migrieren
from app.services import projekte_wurzel_unskopiert

settings = get_settings()
init_db(settings.database_path)
layout_migrieren(settings)

# Verwaiste "laeuft: true"-Zustaende aus einem VORHERIGEN Prozess aufraeumen
# (Deploy, Absturz, Server-Neustart mitten in einem Automatik-Lauf) - siehe
# app/core/automatik.py:verwaiste_laeufe_zuruecksetzen fuer den Vorfall, der
# das ausgeloest hat. Muss vor dem ersten Request laufen, deshalb hier auf
# Modulebene statt als FastAPI-Startup-Hook (analog zu init_db/
# layout_migrieren oben).
_verwaiste_laeufe = automatik.verwaiste_laeufe_zuruecksetzen(projekte_wurzel_unskopiert(settings))
if _verwaiste_laeufe:
    logging.getLogger(__name__).warning(
        "%d verwaiste(n) Automatik-Lauf/Läufe beim Start zurückgesetzt (laeuft: true ohne "
        "lebenden Hintergrund-Task, vermutlich durch einen vorherigen Neustart).",
        _verwaiste_laeufe,
    )

# Dasselbe fuer verwaiste Analysator-Laeufe (siehe app/core/analysator.py:
# verwaiste_laeufe_zuruecksetzen) - gleicher Grund, gleiches Muster.
_verwaiste_analysen = an.verwaiste_laeufe_zuruecksetzen(projekte_wurzel_unskopiert(settings))
if _verwaiste_analysen:
    logging.getLogger(__name__).warning(
        "%d verwaiste(n) Analysator-Lauf/Läufe beim Start zurückgesetzt (laeuft: true ohne "
        "lebenden Hintergrund-Task, vermutlich durch einen vorherigen Neustart).",
        _verwaiste_analysen,
    )

# Dasselbe fuer verwaiste Uebersetzungen im Analysator (siehe app/core/uebersetzer.py).
uebs.verwaiste_laeufe_zuruecksetzen(projekte_wurzel_unskopiert(settings))

# Dasselbe fuer verwaiste KI-Geruest-Entwuerfe (siehe app/core/geruest_ki.py:
# verwaiste_laeufe_zuruecksetzen) - gleicher Grund, gleiches Muster.
_verwaiste_geruest_ki = gk.verwaiste_laeufe_zuruecksetzen(projekte_wurzel_unskopiert(settings))
if _verwaiste_geruest_ki:
    logging.getLogger(__name__).warning(
        "%d verwaiste(n) KI-Gerüst-Entwurf/Entwürfe beim Start zurückgesetzt (laeuft: true ohne "
        "lebenden Hintergrund-Task, vermutlich durch einen vorherigen Neustart).",
        _verwaiste_geruest_ki,
    )

# Einmalig beim Start befuellen, falls die Tabelle noch leer ist (z.B. beim
# allerersten Start oder nach dem Loeschen der DB-Datei) - kein Neu-Einlesen
# bei jedem Reload, damit Aenderungen an der DB (falls je gewuenscht) nicht
# staendig ueberschrieben werden.
if wissen_anzahl(settings.database_path) == 0:
    eintraege = csv_einlesen(settings.unnuetzes_wissen_csv)
    if eintraege:
        wissen_einfuegen(settings.database_path, eintraege)

app = FastAPI(title="Geschichten Erzähler Backend", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Zentrale Fehlerbehandlung: ohne diese Handler wuerden OllamaFehler/
# DateiFehlt/SSHVerbindungsFehler, die aus tiefer verschachtelten
# Funktionen (core/*) aufsteigen, als nackte "Internal Server Error" (500,
# ohne verwertbare Meldung) beim Frontend ankommen - z.B. wenn ein
# REST-Endpunkt wie /pruefen ohne SSH-Ziel aufgerufen wird und das lokale
# Ollama nicht erreichbar ist. Die WebSocket-Endpunkte (schreiben,
# architekt) fangen dieselben Fehler bereits selbst ab, da sie eigene
# Nachrichten ueber den Socket schicken muessen statt einer HTTP-Antwort.
@app.exception_handler(OllamaFehler)
async def ollama_fehler_handler(_request: Request, exc: OllamaFehler) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(SSHVerbindungsFehler)
async def ssh_fehler_handler(_request: Request, exc: SSHVerbindungsFehler) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": f"SSH-Verbindung fehlgeschlagen: {exc}"})


@app.exception_handler(DateiFehlt)
async def datei_fehlt_handler(_request: Request, exc: DateiFehlt) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


app.include_router(auth.router)

# projects/pipeline/architekt lesen den eingeloggten Benutzer selbst per
# Depends(get_current_user) aus (siehe app/services.py - Projekt-Pfade
# werden pro Username verschachtelt), deshalb hier KEIN zusaetzliches
# router-weites dependencies=[...] noetig. Die uebrigen Router betreffen
# keine Projekt-Daten und brauchen den Benutzer selbst nicht - dort reicht
# der reine Seiteneffekt "ueberhaupt eingeloggt" (oder Dev-Bypass).
app.include_router(geruest_austausch.router)
app.include_router(projects.router)
app.include_router(pipeline.router)
app.include_router(architekt.router)
app.include_router(analysator.router)
app.include_router(geruest_ki.router)
app.include_router(sync.router)
app.include_router(ssh_targets.router, dependencies=[Depends(get_current_user)])
app.include_router(epochen.router, dependencies=[Depends(get_current_user)])
# einstellungen (Speicherort) und benutzer (Benutzerverwaltung) sind
# vollstaendig Admin-Benutzern vorbehalten (siehe ToDo.md: Tabs "KI-Ziele",
# "Einstellungen", "Benutzer" nur fuer Admins sichtbar) - bei ssh_targets ist
# nur die Liste (GET) fuer alle eingeloggten Benutzer offen, siehe dortige
# einzelne Endpunkt-Dependencies.
app.include_router(einstellungen.router, dependencies=[Depends(get_current_admin)])
app.include_router(benutzer.router, dependencies=[Depends(get_current_admin)])
app.include_router(persona_modelle.router, dependencies=[Depends(get_current_admin)])
app.include_router(wissen.router, dependencies=[Depends(get_current_user)])
app.include_router(dokumentation.router, dependencies=[Depends(get_current_user)])
# fundus/orte lesen benutzer.username selbst per Depends(get_current_user)
# aus (analog projects/pipeline/architekt), deshalb kein zusaetzliches
# router-weites dependencies=[...] noetig.
app.include_router(fundus.router)
app.include_router(orte.router)
# Catch-All-Route fuer die Projekt-Detailansicht ("/{ordner:path}", matcht
# jeden Rest-Pfad) - muss als LETZTES eingebunden werden, sonst verdeckt sie
# spezifischere Routen aus pipeline/architekt (siehe Kommentar in
# app/api/projects.py bei fallback_router).
app.include_router(projects.fallback_router)


@app.get("/api/health")
def health():
    return {"status": "ok"}
