"""SQLite-Persistenz fuer SSH-Ziele.

Bewusst die einzige "echte" Datenbank im System - Projektinhalte (Gerüst,
Kapitel, Befunde, ...) bleiben wie im CLI reine Markdown-Dateien (siehe
app/core/projekt_dateien.py). Nur Verbindungsdaten zu den entfernten
Ollama-Servern/Docker-Containern brauchen strukturierte, verschluesselte
Ablage.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.security import entschluesseln, verschluesseln

SCHEMA = """
CREATE TABLE IF NOT EXISTS ssh_targets (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL DEFAULT 22,
    username TEXT NOT NULL,
    auth_method TEXT NOT NULL,
    secret_encrypted BLOB,
    remote_ollama_port INTEGER NOT NULL DEFAULT 11434,
    bildki_port INTEGER,
    -- Zweiter, unabhaengiger sd-server-Port fuer ein alternatives Bildmodell
    -- auf demselben Host (Pony Diffusion + Realism-LoRA, siehe
    -- app/core/bild_generierung.py) - NULL bedeutet: kein Pony-Modell auf
    -- diesem KI-Ziel verfuegbar. bildki_port bleibt das FLUX-Modell.
    bildki_port_pony INTEGER,
    -- Dritter sd-server-Port: Krea 2 Turbo (siehe app/core/bild_generierung.py).
    bildki_port_krea2 INTEGER,
    -- Port des athene-steuerung-Dienstes (Feature "KI- und Speicherkontrolle",
    -- siehe app/core/athene_steuerung.py + athene/steuerung/). NULL = dieses
    -- KI-Ziel kann seine Container/RAM nicht fernsteuern. Der zugehoerige
    -- Bearer-Token liegt (verschluesselt) im secret_encrypted-Blob unter
    -- "steuer_token". Fuer echte SSH-Ziele wird stattdessen exec_command
    -- genutzt, dann ist steuer_port irrelevant.
    steuer_port INTEGER,
    favorit INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Gegenstelle fuer den Projekt-Abgleich (siehe app/api/sync.py): URL der
-- anderen Instanz (z.B. https://geschichten.daniel-ertl.de) plus Zugangsdaten.
-- Das Passwort liegt wie die SSH-Geheimnisse verschluesselt vor.
CREATE TABLE IF NOT EXISTS sync_partner (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    url TEXT NOT NULL,
    username TEXT NOT NULL,
    password_encrypted BLOB
);

CREATE TABLE IF NOT EXISTS einstellungen (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    projects_dir TEXT,
    unterordner_je_epoche INTEGER NOT NULL DEFAULT 0,
    bildgenerator_url TEXT,
    -- Zeit-Ueberbrueckungs-Overlay "Unnuetzes Wissen" (siehe
    -- frontend/src/components/ZeitUeberbrueckungOverlay.tsx): komplett
    -- abschaltbar, sonst konfigurierbar wann es waehrend einer KI-Wartezeit
    -- erscheint und wie schnell es zum naechsten Fakt weiterblaettert.
    unnuetzes_wissen_aktiv INTEGER NOT NULL DEFAULT 1,
    unnuetzes_wissen_start_sekunden INTEGER NOT NULL DEFAULT 20,
    unnuetzes_wissen_wechsel_sekunden INTEGER NOT NULL DEFAULT 20,
    -- Feature "KI- und Speicherkontrolle" (siehe app/core/athene_steuerung.py):
    -- beim Schreibstart anbieten, nicht benoetigte Container auf dem KI-Host
    -- herunterzufahren. speicherkontrolle_container ist eine JSON-Liste von
    -- Container-Namen.
    speicherkontrolle_aktiv INTEGER NOT NULL DEFAULT 0,
    speicherkontrolle_container TEXT NOT NULL DEFAULT '["sd-server","sd-server-pony"]'
);

-- ALT (global, ein Modell je Persona fuer ALLE KI-Ziele): wird nur noch von
-- der einmaligen Migration in init_db() gelesen und danach geleert. Gelten
-- tut persona_modelle_ziel.
CREATE TABLE IF NOT EXISTS persona_modelle (
    persona TEXT PRIMARY KEY,
    modell TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Modell-Zuordnung je KI-Ziel: verschiedene Ziele haben verschiedene Modelle
-- installiert (z.B. Athene q4, PC die kleinere IQ4_XS), eine globale
-- Zuordnung wuerde auf dem jeweils anderen Ziel mit "Modell nicht
-- verfuegbar" scheitern.
CREATE TABLE IF NOT EXISTS persona_modelle_ziel (
    ziel_id TEXT NOT NULL,
    persona TEXT NOT NULL,
    modell TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (ziel_id, persona)
);

CREATE TABLE IF NOT EXISTS unnuetzes_wissen (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kategorie TEXT NOT NULL,
    thema TEXT NOT NULL,
    kuriositaet TEXT NOT NULL,
    hintergrund TEXT NOT NULL,
    quelle TEXT
);

-- Merkt sich eine EINMAL gemischte Reihenfolge aller unnuetzes_wissen-IDs
-- (reihenfolge, als JSON-Array) plus die zuletzt gezeigte Position darin -
-- verhindert das gefuehlt "nicht zufaellige" Verhalten von purem
-- Math.random() pro Anzeige (kurzfristige Wiederholungen sind bei echtem
-- Zufall statistisch normal, wirken fuer Nutzer aber wie ein Bug). Naechster
-- Aufruf rueckt einfach eine Position weiter, bis die Liste durch ist -
-- dann wird neu gemischt.
CREATE TABLE IF NOT EXISTS wissen_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    reihenfolge TEXT NOT NULL,
    position INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS benutzer (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    ist_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    benutzer_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    FOREIGN KEY (benutzer_id) REFERENCES benutzer(id) ON DELETE CASCADE
);
"""


@contextmanager
def _verbindung(db_path: Path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path) -> None:
    with _verbindung(db_path) as conn:
        conn.executescript(SCHEMA)
        # Migration fuer vor der Favorit-Funktion angelegte Datenbanken -
        # CREATE TABLE IF NOT EXISTS legt die Spalte bei einer bereits
        # bestehenden Tabelle nicht nachtraeglich an.
        spalten = {r["name"] for r in conn.execute("PRAGMA table_info(ssh_targets)").fetchall()}
        if "favorit" not in spalten:
            conn.execute("ALTER TABLE ssh_targets ADD COLUMN favorit INTEGER NOT NULL DEFAULT 0")

        einstellungen_spalten = {r["name"] for r in conn.execute("PRAGMA table_info(einstellungen)").fetchall()}
        if "unterordner_je_epoche" not in einstellungen_spalten:
            conn.execute(
                "ALTER TABLE einstellungen ADD COLUMN unterordner_je_epoche INTEGER NOT NULL DEFAULT 0"
            )

        # Migration fuer vor der Bildgenerierung angelegte Datenbanken (siehe
        # app/core/bild_generierung.py) - NULL bedeutet: dieses KI-Ziel bietet
        # keine Bildgenerierung an (sd-server laeuft nicht/ist nicht konfiguriert).
        if "bildki_port" not in spalten:
            conn.execute("ALTER TABLE ssh_targets ADD COLUMN bildki_port INTEGER")

        # Migration fuer das zweite Bildmodell (Pony Diffusion + Realism-LoRA,
        # siehe app/core/bild_generierung.py) - eigener, unabhaengiger Port.
        if "bildki_port_pony" not in spalten:
            conn.execute("ALTER TABLE ssh_targets ADD COLUMN bildki_port_pony INTEGER")

        # Migration fuer das dritte Bildmodell (Krea 2 Turbo) - eigener Port.
        if "bildki_port_krea2" not in spalten:
            conn.execute("ALTER TABLE ssh_targets ADD COLUMN bildki_port_krea2 INTEGER")

        # Migration fuer das Feature "KI- und Speicherkontrolle" (Steuer-Dienst
        # auf dem KI-Host, siehe app/core/athene_steuerung.py).
        if "steuer_port" not in spalten:
            conn.execute("ALTER TABLE ssh_targets ADD COLUMN steuer_port INTEGER")

        if "bildgenerator_url" not in einstellungen_spalten:
            conn.execute("ALTER TABLE einstellungen ADD COLUMN bildgenerator_url TEXT")

        # Migration fuer vor dem konfigurierbaren "Unnuetzes Wissen"-Overlay
        # angelegte Datenbanken - die Defaults hier entsprechen 1:1 den zuvor
        # im Frontend fest verdrahteten Werten (20 s bis zum Erscheinen,
        # danach alle 20 s ein Wechsel).
        if "unnuetzes_wissen_aktiv" not in einstellungen_spalten:
            conn.execute("ALTER TABLE einstellungen ADD COLUMN unnuetzes_wissen_aktiv INTEGER NOT NULL DEFAULT 1")
        if "unnuetzes_wissen_start_sekunden" not in einstellungen_spalten:
            conn.execute("ALTER TABLE einstellungen ADD COLUMN unnuetzes_wissen_start_sekunden INTEGER NOT NULL DEFAULT 20")
        if "unnuetzes_wissen_wechsel_sekunden" not in einstellungen_spalten:
            conn.execute("ALTER TABLE einstellungen ADD COLUMN unnuetzes_wissen_wechsel_sekunden INTEGER NOT NULL DEFAULT 20")

        if "speicherkontrolle_aktiv" not in einstellungen_spalten:
            conn.execute("ALTER TABLE einstellungen ADD COLUMN speicherkontrolle_aktiv INTEGER NOT NULL DEFAULT 0")
        if "speicherkontrolle_container" not in einstellungen_spalten:
            conn.execute(
                "ALTER TABLE einstellungen ADD COLUMN speicherkontrolle_container "
                "TEXT NOT NULL DEFAULT '[\"sd-server\",\"sd-server-pony\"]'"
            )

        # Einmalige Migration der frueheren GLOBALEN Persona-Modell-Zuordnung:
        # sie galt bisher fuer jedes KI-Ziel, also wird sie auf alle jetzt
        # vorhandenen Ziele kopiert (Verhalten bleibt unveraendert) und die
        # Alt-Tabelle geleert, damit das nicht erneut laeuft.
        alt = conn.execute("SELECT persona, modell, updated_at FROM persona_modelle").fetchall()
        if alt:
            for ziel in conn.execute("SELECT id FROM ssh_targets").fetchall():
                conn.executemany(
                    "INSERT OR IGNORE INTO persona_modelle_ziel (ziel_id, persona, modell, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    [(ziel["id"], z["persona"], z["modell"], z["updated_at"]) for z in alt],
                )
            conn.execute("DELETE FROM persona_modelle")


def _jetzt() -> str:
    return datetime.now(timezone.utc).isoformat()


def ssh_ziel_anlegen(db_path: Path, secret_key_path: Path, *, name: str, host: str,
                      port: int, username: str, auth_method: str,
                      geheimnis: dict, remote_ollama_port: int,
                      bildki_port: int | None = None,
                      bildki_port_pony: int | None = None,
                      bildki_port_krea2: int | None = None,
                      steuer_port: int | None = None) -> str:
    """geheimnis enthaelt je nach auth_method: {'password': '...'} oder
    {'private_key_pem': '...', 'passphrase': '...'} oder {} bei 'agent';
    optional zusaetzlich {'steuer_token': '...'} fuer den athene-steuerung-
    Dienst eines 'direct'-Ziels (siehe app/core/athene_steuerung.py)."""
    ziel_id = str(uuid.uuid4())
    verschluesselt = verschluesseln(json.dumps(geheimnis), secret_key_path)
    with _verbindung(db_path) as conn:
        conn.execute(
            "INSERT INTO ssh_targets (id, name, host, port, username, "
            "auth_method, secret_encrypted, remote_ollama_port, bildki_port, "
            "bildki_port_pony, bildki_port_krea2, steuer_port, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ziel_id, name, host, port, username, auth_method, verschluesselt,
             remote_ollama_port, bildki_port, bildki_port_pony, bildki_port_krea2,
             steuer_port, _jetzt(), _jetzt()),
        )
    return ziel_id


def ssh_ziel_aktualisieren(db_path: Path, secret_key_path: Path, ziel_id: str, *,
                            name: str, host: str, port: int, username: str,
                            auth_method: str, geheimnis: dict | None,
                            remote_ollama_port: int,
                            bildki_port: int | None = None,
                            bildki_port_pony: int | None = None,
                            bildki_port_krea2: int | None = None,
                            steuer_port: int | None = None) -> None:
    with _verbindung(db_path) as conn:
        if geheimnis is not None:
            verschluesselt = verschluesseln(json.dumps(geheimnis), secret_key_path)
            conn.execute(
                "UPDATE ssh_targets SET name=?, host=?, port=?, username=?, "
                "auth_method=?, secret_encrypted=?, remote_ollama_port=?, "
                "bildki_port=?, bildki_port_pony=?, bildki_port_krea2=?, steuer_port=?, "
                "updated_at=? WHERE id=?",
                (name, host, port, username, auth_method, verschluesselt,
                 remote_ollama_port, bildki_port, bildki_port_pony, bildki_port_krea2,
                 steuer_port, _jetzt(), ziel_id),
            )
        else:
            conn.execute(
                "UPDATE ssh_targets SET name=?, host=?, port=?, username=?, "
                "auth_method=?, remote_ollama_port=?, bildki_port=?, "
                "bildki_port_pony=?, bildki_port_krea2=?, steuer_port=?, updated_at=? WHERE id=?",
                (name, host, port, username, auth_method, remote_ollama_port,
                 bildki_port, bildki_port_pony, bildki_port_krea2, steuer_port,
                 _jetzt(), ziel_id),
            )


def ssh_ziel_loeschen(db_path: Path, ziel_id: str) -> None:
    with _verbindung(db_path) as conn:
        conn.execute("DELETE FROM ssh_targets WHERE id=?", (ziel_id,))
        conn.execute("DELETE FROM persona_modelle_ziel WHERE ziel_id=?", (ziel_id,))


def ssh_ziele_auflisten(db_path: Path) -> list[sqlite3.Row]:
    with _verbindung(db_path) as conn:
        return conn.execute(
            "SELECT id, name, host, port, username, auth_method, secret_encrypted, "
            "remote_ollama_port, bildki_port, bildki_port_pony, bildki_port_krea2, "
            "steuer_port, favorit, created_at, updated_at "
            "FROM ssh_targets ORDER BY favorit DESC, name"
        ).fetchall()


def ssh_ziel_favorit_setzen(db_path: Path, ziel_id: str, favorit: bool) -> None:
    """Es kann immer nur genau ein Favorit existieren - beim Setzen wird der
    Favorit-Status aller anderen Ziele deshalb zuerst geloescht."""
    with _verbindung(db_path) as conn:
        if favorit:
            conn.execute("UPDATE ssh_targets SET favorit=0")
        conn.execute(
            "UPDATE ssh_targets SET favorit=?, updated_at=? WHERE id=?",
            (1 if favorit else 0, _jetzt(), ziel_id),
        )


def ssh_ziel_lesen(db_path: Path, ziel_id: str) -> sqlite3.Row | None:
    with _verbindung(db_path) as conn:
        return conn.execute(
            "SELECT * FROM ssh_targets WHERE id=?", (ziel_id,)
        ).fetchone()


def ssh_ziel_geheimnis(row: sqlite3.Row, secret_key_path: Path) -> dict:
    if not row["secret_encrypted"]:
        return {}
    return json.loads(entschluesseln(row["secret_encrypted"], secret_key_path))


def sync_partner_lesen(db_path: Path, secret_key_path: Path) -> dict | None:
    with _verbindung(db_path) as conn:
        zeile = conn.execute("SELECT url, username, password_encrypted FROM sync_partner WHERE id=1").fetchone()
    if not zeile:
        return None
    passwort = entschluesseln(zeile["password_encrypted"], secret_key_path) if zeile["password_encrypted"] else ""
    return {"url": zeile["url"], "username": zeile["username"], "password": passwort}


def sync_partner_schreiben(db_path: Path, secret_key_path: Path, *, url: str, username: str,
                            password: str | None) -> None:
    """password=None laesst ein bereits gespeichertes Passwort unveraendert."""
    with _verbindung(db_path) as conn:
        alt = conn.execute("SELECT password_encrypted FROM sync_partner WHERE id=1").fetchone()
        if password is None:
            verschluesselt = alt["password_encrypted"] if alt else None
        else:
            verschluesselt = verschluesseln(password, secret_key_path)
        conn.execute(
            "INSERT INTO sync_partner (id, url, username, password_encrypted) VALUES (1, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET url=excluded.url, username=excluded.username, "
            "password_encrypted=excluded.password_encrypted",
            (url, username, verschluesselt),
        )


def sync_partner_loeschen(db_path: Path) -> None:
    with _verbindung(db_path) as conn:
        conn.execute("DELETE FROM sync_partner WHERE id=1")


def einstellung_projects_dir_lesen(db_path: Path) -> str | None:
    """None bedeutet: kein Override gesetzt, es gilt der Standardpfad aus
    app/config.py (Settings.projects_dir)."""
    with _verbindung(db_path) as conn:
        zeile = conn.execute("SELECT projects_dir FROM einstellungen WHERE id=1").fetchone()
    return zeile["projects_dir"] if zeile else None


def einstellung_projects_dir_schreiben(db_path: Path, projects_dir: str | None) -> None:
    with _verbindung(db_path) as conn:
        conn.execute(
            "INSERT INTO einstellungen (id, projects_dir) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET projects_dir=excluded.projects_dir",
            (projects_dir,),
        )


def einstellung_unterordner_je_epoche_lesen(db_path: Path) -> bool:
    with _verbindung(db_path) as conn:
        zeile = conn.execute("SELECT unterordner_je_epoche FROM einstellungen WHERE id=1").fetchone()
    return bool(zeile["unterordner_je_epoche"]) if zeile else False


def einstellung_unterordner_je_epoche_schreiben(db_path: Path, aktiv: bool) -> None:
    with _verbindung(db_path) as conn:
        conn.execute(
            "INSERT INTO einstellungen (id, unterordner_je_epoche) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET unterordner_je_epoche=excluded.unterordner_je_epoche",
            (1 if aktiv else 0,),
        )


def einstellung_bildgenerator_url_lesen(db_path: Path) -> str | None:
    """None bedeutet: kein Override gesetzt, es gilt der in app/api/
    einstellungen.py hinterlegte Standard-Link (aktuell Google Gemini
    Bildgenerierung) - editierbar, falls sich der Link mal aendert."""
    with _verbindung(db_path) as conn:
        zeile = conn.execute("SELECT bildgenerator_url FROM einstellungen WHERE id=1").fetchone()
    return zeile["bildgenerator_url"] if zeile else None


def einstellung_bildgenerator_url_schreiben(db_path: Path, url: str | None) -> None:
    with _verbindung(db_path) as conn:
        conn.execute(
            "INSERT INTO einstellungen (id, bildgenerator_url) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET bildgenerator_url=excluded.bildgenerator_url",
            (url,),
        )


# Fest verdrahtete Ausgangswerte des "Unnuetzes Wissen"-Overlays, bevor es
# konfigurierbar wurde (waren in frontend/src/components/
# ZeitUeberbrueckungOverlay.tsx als START_VERZOEGERUNG_MS / WECHSEL_INTERVALL_MS
# hinterlegt) - dienen als Default fuer neue Datenbanken und als Rueckfallwert.
WISSEN_START_SEKUNDEN_STANDARD = 20
WISSEN_WECHSEL_SEKUNDEN_STANDARD = 20


def einstellung_unnuetzes_wissen_lesen(db_path: Path) -> tuple[bool, int, int]:
    """(aktiv, start_sekunden, wechsel_sekunden) fuer das Zeit-
    Ueberbrueckungs-Overlay. Ohne je gespeicherte Einstellung gelten die
    Standardwerte (an, 20 s / 20 s)."""
    with _verbindung(db_path) as conn:
        zeile = conn.execute(
            "SELECT unnuetzes_wissen_aktiv, unnuetzes_wissen_start_sekunden, "
            "unnuetzes_wissen_wechsel_sekunden FROM einstellungen WHERE id=1"
        ).fetchone()
    if not zeile:
        return True, WISSEN_START_SEKUNDEN_STANDARD, WISSEN_WECHSEL_SEKUNDEN_STANDARD
    return (
        bool(zeile["unnuetzes_wissen_aktiv"]),
        int(zeile["unnuetzes_wissen_start_sekunden"]),
        int(zeile["unnuetzes_wissen_wechsel_sekunden"]),
    )


def einstellung_unnuetzes_wissen_schreiben(db_path: Path, *, aktiv: bool,
                                            start_sekunden: int, wechsel_sekunden: int) -> None:
    with _verbindung(db_path) as conn:
        conn.execute(
            "INSERT INTO einstellungen (id, unnuetzes_wissen_aktiv, "
            "unnuetzes_wissen_start_sekunden, unnuetzes_wissen_wechsel_sekunden) "
            "VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
            "unnuetzes_wissen_aktiv=excluded.unnuetzes_wissen_aktiv, "
            "unnuetzes_wissen_start_sekunden=excluded.unnuetzes_wissen_start_sekunden, "
            "unnuetzes_wissen_wechsel_sekunden=excluded.unnuetzes_wissen_wechsel_sekunden",
            (1 if aktiv else 0, start_sekunden, wechsel_sekunden),
        )


SPEICHERKONTROLLE_CONTAINER_STANDARD = ["sd-server", "sd-server-pony"]


def einstellung_speicherkontrolle_lesen(db_path: Path) -> tuple[bool, list[str]]:
    """(aktiv, container-liste) fuer das Feature "KI- und Speicherkontrolle".
    Ohne je gespeicherte Einstellung: aus, Standard-Containerliste."""
    with _verbindung(db_path) as conn:
        zeile = conn.execute(
            "SELECT speicherkontrolle_aktiv, speicherkontrolle_container "
            "FROM einstellungen WHERE id=1"
        ).fetchone()
    if not zeile:
        return False, list(SPEICHERKONTROLLE_CONTAINER_STANDARD)
    try:
        container = [str(c) for c in json.loads(zeile["speicherkontrolle_container"])]
    except (ValueError, TypeError):
        container = list(SPEICHERKONTROLLE_CONTAINER_STANDARD)
    return bool(zeile["speicherkontrolle_aktiv"]), container


def einstellung_speicherkontrolle_schreiben(db_path: Path, *, aktiv: bool,
                                             container: list[str]) -> None:
    with _verbindung(db_path) as conn:
        conn.execute(
            "INSERT INTO einstellungen (id, speicherkontrolle_aktiv, "
            "speicherkontrolle_container) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "speicherkontrolle_aktiv=excluded.speicherkontrolle_aktiv, "
            "speicherkontrolle_container=excluded.speicherkontrolle_container",
            (1 if aktiv else 0, json.dumps(list(container))),
        )


def persona_modell_lesen(db_path: Path, ziel_id: str, persona: str) -> str | None:
    """None bedeutet: auf diesem KI-Ziel ist kein Override gesetzt, es gilt
    der Default aus app/core/rollen.py (ROLLEN[persona]["modell"])."""
    with _verbindung(db_path) as conn:
        zeile = conn.execute(
            "SELECT modell FROM persona_modelle_ziel WHERE ziel_id=? AND persona=?",
            (ziel_id, persona),
        ).fetchone()
    return zeile["modell"] if zeile else None


def persona_modell_schreiben(db_path: Path, ziel_id: str, persona: str, modell: str) -> None:
    with _verbindung(db_path) as conn:
        conn.execute(
            "INSERT INTO persona_modelle_ziel (ziel_id, persona, modell, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(ziel_id, persona) DO UPDATE SET modell=excluded.modell, updated_at=excluded.updated_at",
            (ziel_id, persona, modell, _jetzt()),
        )


def persona_modell_loeschen(db_path: Path, ziel_id: str, persona: str) -> None:
    with _verbindung(db_path) as conn:
        conn.execute(
            "DELETE FROM persona_modelle_ziel WHERE ziel_id=? AND persona=?", (ziel_id, persona)
        )


def persona_modelle_alle_lesen(db_path: Path, ziel_id: str) -> dict[str, str]:
    with _verbindung(db_path) as conn:
        zeilen = conn.execute(
            "SELECT persona, modell FROM persona_modelle_ziel WHERE ziel_id=?", (ziel_id,)
        ).fetchall()
    return {z["persona"]: z["modell"] for z in zeilen}


def wissen_anzahl(db_path: Path) -> int:
    with _verbindung(db_path) as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM unnuetzes_wissen").fetchone()["n"]


def wissen_einfuegen(db_path: Path, eintraege: list[dict]) -> None:
    with _verbindung(db_path) as conn:
        conn.executemany(
            "INSERT INTO unnuetzes_wissen (kategorie, thema, kuriositaet, hintergrund, quelle) "
            "VALUES (:kategorie, :thema, :kuriositaet, :hintergrund, :quelle)",
            eintraege,
        )


def wissen_alle_lesen(db_path: Path) -> list[sqlite3.Row]:
    with _verbindung(db_path) as conn:
        return conn.execute(
            "SELECT id, kategorie, thema, kuriositaet, hintergrund, quelle FROM unnuetzes_wissen ORDER BY id"
        ).fetchall()


def wissen_status_lesen(db_path: Path) -> tuple[list[int], int]:
    """(reihenfolge, position) - ([], -1) wenn noch nie gemischt wurde. Ein
    nachfolgendes +1 auf position ergibt dann 0, die Aufrufer-Logik (siehe
    app/api/wissen.py) erkennt die leere reihenfolge und mischt neu."""
    with _verbindung(db_path) as conn:
        zeile = conn.execute("SELECT reihenfolge, position FROM wissen_status WHERE id=1").fetchone()
    if zeile is None:
        return [], -1
    return json.loads(zeile["reihenfolge"]), zeile["position"]


def wissen_status_schreiben(db_path: Path, reihenfolge: list[int], position: int) -> None:
    with _verbindung(db_path) as conn:
        conn.execute(
            "INSERT INTO wissen_status (id, reihenfolge, position) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET reihenfolge=excluded.reihenfolge, position=excluded.position",
            (json.dumps(reihenfolge), position),
        )


def benutzer_anlegen(db_path: Path, username: str, password_hash: str, ist_admin: bool = False) -> int:
    with _verbindung(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO benutzer (username, password_hash, ist_admin, created_at) "
            "VALUES (?, ?, ?, ?)",
            (username, password_hash, 1 if ist_admin else 0, _jetzt()),
        )
        return cur.lastrowid


def benutzer_by_username(db_path: Path, username: str) -> sqlite3.Row | None:
    with _verbindung(db_path) as conn:
        return conn.execute(
            "SELECT * FROM benutzer WHERE username=?", (username,)
        ).fetchone()


def benutzer_by_id(db_path: Path, benutzer_id: int) -> sqlite3.Row | None:
    with _verbindung(db_path) as conn:
        return conn.execute(
            "SELECT * FROM benutzer WHERE id=?", (benutzer_id,)
        ).fetchone()


def benutzer_alle_auflisten(db_path: Path) -> list[sqlite3.Row]:
    with _verbindung(db_path) as conn:
        return conn.execute(
            "SELECT id, username, ist_admin, created_at FROM benutzer ORDER BY username"
        ).fetchall()


def benutzer_loeschen(db_path: Path, benutzer_id: int) -> None:
    with _verbindung(db_path) as conn:
        # SQLite erzwingt FOREIGN KEY-Constraints nicht automatisch (PRAGMA
        # foreign_keys ist hier nicht gesetzt) - Sessions des Benutzers
        # deshalb explizit mitloeschen, sonst blieben verwaiste Zeilen in
        # der sessions-Tabelle zurueck.
        conn.execute("DELETE FROM sessions WHERE benutzer_id=?", (benutzer_id,))
        conn.execute("DELETE FROM benutzer WHERE id=?", (benutzer_id,))


def session_anlegen(db_path: Path, token: str, benutzer_id: int) -> None:
    with _verbindung(db_path) as conn:
        conn.execute(
            "INSERT INTO sessions (token, benutzer_id, created_at, last_seen_at) "
            "VALUES (?, ?, ?, ?)",
            (token, benutzer_id, _jetzt(), _jetzt()),
        )


def session_lesen(db_path: Path, token: str, max_age_tage: int = 30) -> sqlite3.Row | None:
    """Gibt den zugehoerigen Benutzer zurueck, wenn das Token existiert und
    seit last_seen_at nicht laenger als max_age_tage vergangen ist -
    andernfalls None (abgelaufen oder unbekannt)."""
    with _verbindung(db_path) as conn:
        zeile = conn.execute(
            "SELECT b.id, b.username, b.password_hash, b.ist_admin, b.created_at, "
            "s.last_seen_at FROM sessions s JOIN benutzer b ON b.id = s.benutzer_id "
            "WHERE s.token=?",
            (token,),
        ).fetchone()
    if zeile is None:
        return None
    letzte_aktivitaet = datetime.fromisoformat(zeile["last_seen_at"])
    if (datetime.now(timezone.utc) - letzte_aktivitaet).days > max_age_tage:
        return None
    return zeile


def session_beruehren(db_path: Path, token: str) -> None:
    with _verbindung(db_path) as conn:
        conn.execute("UPDATE sessions SET last_seen_at=? WHERE token=?", (_jetzt(), token))


def session_loeschen(db_path: Path, token: str) -> None:
    with _verbindung(db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE token=?", (token,))
