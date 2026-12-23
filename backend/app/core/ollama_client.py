"""Ollama-HTTP-Anbindung - async Neuimplementierung von novelle.py's
ollama_chat()/ollama_get() (siehe doc/Schnittstellen-Uebersicht.md
Abschnitt 3).

Bewusster Unterschied zum Original: statt synchron auf stderr zu streamen,
liefert chat_stream() ein asyncio-Generator von ChatEvent-Objekten, die die
FastAPI-Route 1:1 in eine WebSocket-Verbindung weiterreicht (siehe
app/api/pipeline.py). base_url zeigt entweder auf ein lokales Ollama oder
auf das lokale Ende eines SSH-Tunnels (siehe app/core/ssh_manager.py) - der
Client selbst weiss nichts von SSH, er spricht immer nur HTTP gegen
base_url.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx

from app.core.rollen import KEEP_ALIVE, ROLLEN
from app.core.textutil import woerter


class OllamaFehler(Exception):
    pass


@dataclass
class ChatEvent:
    typ: str  # "thinking" | "content" | "done" | "error"
    text: str = ""
    meta: dict = field(default_factory=dict)


# Modelle, die NIE denken duerfen: gemma4:26b verbraucht dabei regelmaessig das
# komplette num_predict-Budget ohne Antwort (Messung 2026-12-22: 4 bis 17 Minuten
# je Leerlauf) und findet ohne Denken alle eingebauten Testfehler. Das kleine
# gemma4 braucht das Denken dagegen (ohne: viele Fehlalarme).
MODELLE_OHNE_DENKEN = ("gemma4:26b",)


# Obergrenze fuer Pruefer-Antworten ohne Denken. Die 12288 aus rollen.py sind
# fuer das Denken bemessen; gemma4:26b faehrt sich ohne Denken gelegentlich im
# selben Fund fest und lief dann ~4,5 Minuten bis zum Limit. Normale Antworten:
# hoechstens ~1000 Token (Messung 2026-12-22). Die vollstaendigen Eintraege
# einer abgeschnittenen Antwort rettet pruef_schema.py.
PRUEFER_ROLLEN = ("anachronismus", "kontinuitaet", "satzbau", "lektor")
PRUEFER_NUM_PREDICT_OHNE_DENKEN = 4096


def denken_an(rolle: str, modell: str, think: bool | None = None) -> bool:
    """think=None: Vorgabe der Rolle; explizit False nur fuer den Rueckfall in
    sammle_antwort()."""
    if modell.startswith(MODELLE_OHNE_DENKEN):
        return False
    return ROLLEN[rolle].get("think", False) if think is None else think


async def chat_stream(
    base_url: str,
    rolle: str,
    system: str,
    user: str,
    ueberschreibe: dict | None = None,
    timeout: float = 3600.0,
    format: dict | str | None = None,
    modell_override: str | None = None,
    think: bool | None = None,
) -> AsyncIterator[ChatEvent]:
    if rolle not in ROLLEN:
        raise OllamaFehler(f"Unbekannte Rolle: {rolle}")

    cfg = ROLLEN[rolle]
    optionen = dict(cfg["optionen"])
    if ueberschreibe:
        optionen.update(ueberschreibe)

    modell = modell_override or cfg["modell"]
    if rolle in PRUEFER_ROLLEN and modell.startswith(MODELLE_OHNE_DENKEN):
        optionen["num_predict"] = min(
            optionen.get("num_predict", PRUEFER_NUM_PREDICT_OHNE_DENKEN), PRUEFER_NUM_PREDICT_OHNE_DENKEN,
        )
    payload = {
        "model": modell,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": True,
        # Rollen duerfen ein eigenes Keep-Alive setzen (siehe rollen.py:
        # KEEP_ALIVE_INTERVIEW fuer die Architekten-Rollen) - sonst der
        # globale Default.
        "keep_alive": cfg.get("keep_alive", KEEP_ALIVE),
        "think": denken_an(rolle, modell, think),
        "options": optionen,
    }
    # Nur gesetzt, wenn explizit angefordert (z.B. "json" fuer die
    # Pruefer-Rollen, die eine strukturierte Befund-Liste statt Fliesstext
    # liefern sollen) - jede andere Rolle bleibt unveraendert im Verhalten.
    if format:
        payload["format"] = format

    start = time.time()
    teile: list[str] = []

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream(
                "POST", f"{base_url}/api/chat", json=payload,
            ) as antwort:
                if antwort.status_code == 404:
                    raise OllamaFehler(
                        f"Modell '{modell}' ist auf diesem KI-Ziel nicht "
                        f"verfügbar (gelöscht/umbenannt?). Persona-Zuordnung "
                        f"unter KI-Ziele -> Persona-Modell-Zuordnung prüfen."
                    )
                if antwort.status_code >= 400:
                    body = await antwort.aread()
                    raise OllamaFehler(
                        f"Ollama antwortet mit HTTP {antwort.status_code}: "
                        f"{body.decode(errors='replace')[:500]}"
                    )
                async for zeile in antwort.aiter_lines():
                    zeile = zeile.strip()
                    if not zeile:
                        continue
                    try:
                        stueck = json.loads(zeile)
                    except json.JSONDecodeError:
                        continue

                    if "error" in stueck:
                        yield ChatEvent("error", text=stueck["error"])
                        return

                    nachricht = stueck.get("message", {})
                    gedanke = nachricht.get("thinking")
                    if gedanke:
                        yield ChatEvent("thinking", text=gedanke)

                    inhalt = nachricht.get("content", "")
                    if inhalt:
                        teile.append(inhalt)
                        yield ChatEvent("content", text=inhalt)

                    if stueck.get("done"):
                        dauer = stueck.get("eval_duration", 0) / 1e9
                        anzahl = stueck.get("eval_count", 0)
                        rate = anzahl / dauer if dauer else 0
                        yield ChatEvent("done", text="".join(teile).strip(), meta={
                            "token": anzahl,
                            "prompt_token": stueck.get("prompt_eval_count", 0),
                            "sekunden": round(time.time() - start, 1),
                            "token_pro_sekunde": round(rate, 1),
                            "done_reason": stueck.get("done_reason", ""),
                            "woerter": woerter("".join(teile)),
                        })
                        return
    except httpx.HTTPError as e:
        raise OllamaFehler(
            f"Ollama nicht erreichbar unter {base_url}: {e}. Laeuft der "
            f"Container? Bei einem entfernten Ziel: SSH-Verbindung/Tunnel "
            f"pruefen."
        ) from e


logger = logging.getLogger(__name__)


async def modelle_entladen(base_url: str) -> list[str]:
    """Alle geladenen Modelle sofort aus dem Speicher werfen (keep_alive=0),
    z.B. bevor die Bild-KI denselben Grafikspeicher braucht. Ein Fehler hier
    verhindert nichts - es wird nur langsamer."""
    entladen: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            geladen = (await client.get(f"{base_url}/api/ps")).json().get("models", [])
            for modell in geladen:
                await client.post(f"{base_url}/api/generate", json={"model": modell["name"], "keep_alive": 0})
                entladen.append(modell["name"])
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("Modelle nicht entladen (%s): %s", base_url, e)
    return entladen


async def sammle_antwort(
    base_url: str, rolle: str, system: str, user: str, format: dict | str | None = None,
    modell_override: str | None = None, ueberschreibe: dict | None = None,
) -> tuple[str, dict]:
    """Sammelt chat_stream() zu einer fertigen (nicht-streamenden) Antwort
    auf - fuer Rollen, deren Ergebnis als Ganzes weiterverarbeitet wird
    (z.B. format="json" fuer strukturierte Antworten) statt live an ein
    Frontend gestreamt zu werden. `ueberschreibe` erlaubt einzelne Optionen
    pro Aufruf zu setzen (z.B. num_ctx/num_predict abhaengig von der
    Eingabegroesse, siehe app/api/geruest_ki.py). Raised OllamaFehler bei
    Stream-Fehler oder leerer Antwort - bewusst KEINE HTTPException hier
    (core/ darf nicht von FastAPI abhaengen; app/api/pipeline.py uebersetzt
    OllamaFehler bei Bedarf in eine HTTPException, app/api/architekt.py
    faengt sie direkt als nicht-fatalen Fehler ab, siehe dortiger
    Fundus-Auto-Save)."""
    async def _einmal(think: bool | None, optionen: dict | None = ueberschreibe) -> tuple[str, dict]:
        text = ""
        meta: dict = {}
        async for event in chat_stream(base_url, rolle, system, user, ueberschreibe=optionen,
                                       format=format, modell_override=modell_override, think=think):
            if event.typ == "error":
                raise OllamaFehler(f"Ollama-Fehler ({rolle}): {event.text}")
            if event.typ == "done":
                text, meta = event.text, event.meta
        return text, meta

    try:
        text, meta = await _einmal(None)
    except OllamaFehler as e:
        if "token repeat limit" not in str(e):
            raise
        # Ollama bricht Antworten ab, die sich in Wiederholungen festfahren
        # (gemma4:26b und Mistral im JSON-Modus, Messung 2026-12-22). Mit
        # festem Seed wuerde dasselbe wieder passieren - deshalb einmal mit
        # anderem Seed und Wiederholungsstrafe. Sonst scheitert der ganze
        # Schritt und der Automatikmodus schreibt das Kapitel neu.
        text, meta = await _einmal(None, {**(ueberschreibe or {}), "seed": 7, "repeat_penalty": 1.15})
    if not text and ROLLEN[rolle].get("think"):
        # Rueckfall: Denk-Modelle wie gemma4:26b koennen das gesamte
        # num_predict-Budget im "thinking" verbrauchen (done_reason=length)
        # und liefern dann KEINE Antwort. Statt den ganzen Lauf scheitern zu
        # lassen, einmal ohne Denken wiederholen (Live-Test 2026-12-22: Lektor-
        # Abschnitt, 12288 Denk-Tokens ohne Antwort; ohne think 3-7 s).
        text, meta = await _einmal(False)
        meta = dict(meta, think_rueckfall=True)
    if not text:
        raise OllamaFehler(f"Leere Antwort von Rolle '{rolle}' erhalten.")
    return text, meta


async def ps(base_url: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{base_url}/api/ps")
        r.raise_for_status()
        return r.json()


async def tags(base_url: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{base_url}/api/tags")
        r.raise_for_status()
        return r.json()


def tags_sync(base_url: str, timeout: float = 10.0) -> dict:
    """Synchrone Variante fuer den Verbindungstest eines 'direct'-KI-Ziels
    (siehe app/api/ssh_targets.py) - die Test-Endpunkte sind bewusst
    synchron, analog zum blockierenden paramiko-Verbindungstest fuer
    SSH-Ziele."""
    with httpx.Client(timeout=timeout) as client:
        r = client.get(f"{base_url}/api/tags")
        r.raise_for_status()
        return r.json()
