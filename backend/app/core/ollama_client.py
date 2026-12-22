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
        # think=None: Vorgabe der Rolle; explizit False nur fuer den Rueckfall
        # in sammle_antwort() (siehe dort).
        "think": cfg.get("think", False) if think is None else think,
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
    async def _einmal(think: bool | None) -> tuple[str, dict]:
        text = ""
        meta: dict = {}
        async for event in chat_stream(base_url, rolle, system, user, ueberschreibe=ueberschreibe,
                                       format=format, modell_override=modell_override, think=think):
            if event.typ == "error":
                raise OllamaFehler(f"Ollama-Fehler ({rolle}): {event.text}")
            if event.typ == "done":
                text, meta = event.text, event.meta
        return text, meta

    text, meta = await _einmal(None)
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
