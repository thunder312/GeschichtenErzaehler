"""Gemeinsame Hilfsfunktionen, die von mehreren API-Routern gebraucht werden:
Projektordner-Aufloesung und die Entscheidung, ob Ollama lokal oder ueber
einen SSH-Tunnel angesprochen wird.
"""
from __future__ import annotations

import dataclasses
import shutil
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException

from app import db
from app.config import Settings
from app.core import athene_steuerung as ath
from app.core import ssh_manager
from app.core.geruest import ordnername_aus_titel
from app.core.projekt_dateien import fehlende_epoche_personas


def projekte_wurzel_unskopiert(settings: Settings) -> Path:
    """Speicherort-Wurzel OHNE Username-Unterordner. Ohne in der DB
    gesetzten Override (siehe app/api/einstellungen.py) gilt
    Settings.projects_dir (Umgebungsvariable/Default) - mit Override der
    dort hinterlegte Pfad, damit der Speicherort ueber die GUI aenderbar
    ist, ohne das Backend neu zu starten. Nur fuer projekte_wurzel() selbst
    und app/migration.py gedacht - alle anderen Aufrufer wollen die pro
    Benutzer verschachtelte Wurzel, siehe projekte_wurzel()."""
    override = db.einstellung_projects_dir_lesen(settings.database_path)
    pfad = Path(override) if override else settings.projects_dir
    pfad.mkdir(parents=True, exist_ok=True)
    return pfad


def projekte_wurzel(settings: Settings, username: str) -> Path:
    """Wurzelverzeichnis der Story-Projekte EINES Benutzers - ein
    Unterordner je Username unter der eigentlichen Speicherort-Wurzel, damit
    ein User nur seine eigenen Projekte sieht (siehe ToDo.md Deployment).
    Bestehende Projekte aus der Zeit vor dieser Trennung werden einmalig von
    app/migration.py hierher verschoben."""
    wurzel = projekte_wurzel_unskopiert(settings) / ordnername_aus_titel(username)
    wurzel.mkdir(parents=True, exist_ok=True)
    return wurzel


def projekt_pfad(settings: Settings, username: str, ordner: str) -> Path:
    """Verhindert Path-Traversal (z.B. '../../etc') - der Ordnername muss
    ein direkter Unterordner der (benutzerspezifischen) Projekte-Wurzel sein
    und dort auch existieren."""
    wurzel = projekte_wurzel(settings, username).resolve()
    kandidat = (wurzel / ordner).resolve()
    if wurzel not in kandidat.parents and kandidat != wurzel:
        raise HTTPException(400, "Ungültiger Projektordner.")
    if not kandidat.is_dir():
        raise HTTPException(404, f"Projekt '{ordner}' nicht gefunden.")
    return kandidat


def fundus_datei(settings: Settings, username: str) -> Path:
    """Pfad zur Personen-Fundus-Datei EINES Benutzers - liegt direkt unter
    der (benutzerspezifischen) Projekte-Wurzel, unabhaengig von der
    "Unterordner je Epoche"-Einstellung, da der Fundus epochenuebergreifend
    EINE Datei ist (intern nach '## <Epoche>' gegliedert, siehe
    app/core/fundus.py)."""
    return projekte_wurzel(settings, username) / "fundus.md"


def orte_datei(settings: Settings, username: str) -> Path:
    """Pfad zur Orte-Fundus-Datei EINES Benutzers - gleiches Muster wie
    fundus_datei() oben (eigene, vom Personen-Fundus unabhaengige Datei,
    intern nach '## <Epoche>' gegliedert, siehe app/core/orte.py)."""
    return projekte_wurzel(settings, username) / "orte.md"


def neuer_projekt_pfad(settings: Settings, username: str, titel: str, epoche: str | None = None) -> Path:
    """Ort fuer ein neu anzulegendes Projekt. Ist die Einstellung
    "Unterordner je Epoche" aktiv (siehe app/api/einstellungen.py), landet
    das Projekt in einem nach der Epoche benannten Unterordner der
    (benutzerspezifischen) Speicherort-Wurzel statt direkt darin - erspart
    das manuelle Umstellen des Speicherorts beim Wechsel zwischen Epochen."""
    wurzel = projekte_wurzel(settings, username)
    if epoche and db.einstellung_unterordner_je_epoche_lesen(settings.database_path):
        wurzel = wurzel / ordnername_aus_titel(epoche)
        wurzel.mkdir(parents=True, exist_ok=True)

    name = ordnername_aus_titel(titel)
    ziel = wurzel / name
    zaehler = 2
    while ziel.exists():
        ziel = wurzel / f"{name}-{zaehler}"
        zaehler += 1
    return ziel


def projekt_epoche_verschieben(settings: Settings, username: str, pfad: Path, neue_epoche: str) -> Path:
    """Verschiebt den Projektordner in den Unterordner der neuen Epoche
    (Drag&Drop in der Ordner-Ansicht, siehe app/api/projects.py:
    projekt_epoche_aendern) - NUR falls "Unterordner je Epoche" aktiv ist
    (siehe neuer_projekt_pfad oben), sonst bleibt der Projektordner an Ort
    und Stelle, da es dann gar keine Epoche-Unterordner gibt, in die
    verschoben werden koennte. Gibt den (ggf. unveraenderten) neuen
    absoluten Pfad zurueck."""
    if not db.einstellung_unterordner_je_epoche_lesen(settings.database_path):
        return pfad
    wurzel = projekte_wurzel(settings, username)
    ziel_ordner = wurzel / ordnername_aus_titel(neue_epoche)
    ziel_ordner.mkdir(parents=True, exist_ok=True)
    ziel = ziel_ordner / pfad.name
    if ziel == pfad:
        return pfad
    zaehler = 2
    while ziel.exists():
        ziel = ziel_ordner / f"{pfad.name}-{zaehler}"
        zaehler += 1
    shutil.move(str(pfad), str(ziel))
    return ziel


def benutzer_projekte_uebertragen(settings: Settings, von_username: str, zu_username: str) -> None:
    """Verschiebt alle Projektordner eines Benutzers zu einem anderen -
    gedacht fuer app/api/benutzer.py: wird ein Benutzer geloescht, sollen
    dessen Geschichten nicht mitgeloescht werden, sondern beim Admin landen
    (siehe ToDo.md). Namenskonflikte werden wie bei neuer_projekt_pfad()
    durch einen angehaengten Zaehler aufgeloest."""
    if von_username == zu_username:
        return
    quelle = projekte_wurzel(settings, von_username)
    ziel = projekte_wurzel(settings, zu_username)
    for eintrag in sorted(quelle.iterdir()):
        ziel_pfad = ziel / eintrag.name
        zaehler = 2
        while ziel_pfad.exists():
            ziel_pfad = ziel / f"{eintrag.name}-{zaehler}"
            zaehler += 1
        shutil.move(str(eintrag), str(ziel_pfad))
    try:
        quelle.rmdir()
    except OSError:
        pass


def ordner_nach_umbenennung(ordner: str, neuer_name: str) -> str:
    """Baut den vollstaendigen relativen Projektordner-Pfad neu zusammen,
    nachdem projektordner_umbenennen() (app/core/projekt_dateien.py) nur
    den eigentlichen Projektordner (letztes Pfadsegment) umbenannt hat.
    Ohne das hier ginge bei aktivem Epoche-Unterordner (z.B.
    "Zukunft/neu" -> "Zukunft/Die-Reise") das Epoche-Praefix verloren -
    der zurueckgegebene neue Ordner waere dann nicht mehr unter der
    Speicherort-Wurzel auffindbar."""
    if "/" in ordner:
        praefix = ordner.rsplit("/", 1)[0]
        return f"{praefix}/{neuer_name}"
    return neuer_name


def ssh_ziel_aus_db(settings: Settings, ziel_id: str) -> ssh_manager.SSHZiel:
    row = db.ssh_ziel_lesen(settings.database_path, ziel_id)
    if row is None:
        raise HTTPException(404, "SSH-Ziel nicht gefunden.")
    geheimnis = db.ssh_ziel_geheimnis(row, settings.secret_key_path)
    return ssh_manager.SSHZiel(
        host=row["host"],
        port=row["port"],
        username=row["username"],
        auth_method=row["auth_method"],
        password=geheimnis.get("password"),
        private_key_pem=geheimnis.get("private_key_pem"),
        private_key_passphrase=geheimnis.get("passphrase"),
        remote_ollama_port=row["remote_ollama_port"],
    )


# KI-Ziel, gegen das gerade per ollama_basis_url() gearbeitet wird. Die
# Modell-Zuordnung (Persona -> Modell) ist je KI-Ziel hinterlegt;
# rollen_modell_override() loest sie darueber auf, ohne dass jeder Aufrufer
# die Ziel-ID bis in die Ollama-Aufrufe durchreichen muss. ContextVars
# laufen durch await/asyncio.to_thread mit; ausserhalb eines
# ollama_basis_url()-Blocks (oder ohne Ziel) bleibt es bei None, dann gilt
# schlicht der Default aus app/core/rollen.py.
_aktuelles_ki_ziel: ContextVar[str | None] = ContextVar("aktuelles_ki_ziel", default=None)


def epoche_vollstaendig_pruefen(epoche_ordner: Path, epoche_name: str) -> None:
    """422, wenn der Epoche Persona-Dateien fehlen - sonst entstuende ein
    Projekt, das erst beim Schreiben mit "Datei fehlt" scheitert."""
    fehlend = fehlende_epoche_personas(epoche_ordner)
    if fehlend:
        raise HTTPException(
            422,
            f"Epoche '{epoche_name}' ist unvollständig (es fehlen: {', '.join(fehlend)}). "
            f"Bitte die Epoche erst im Epoche-Tab vervollständigen oder eine andere Epoche wählen.",
        )


@contextmanager
def ollama_basis_url(settings: Settings, ssh_ziel_id: str | None):
    """Liefert eine base_url fuer app/core/ollama_client.py. Ohne ssh_ziel_id
    das lokal/per Umgebungsvariable konfigurierte Standard-Ollama. Ist ein
    gespeichertes Ziel vom Typ 'direct' (kein SSH noetig, z.B. Ollama
    direkt im LAN oder auf einer anderen Windows-Maschine erreichbar), wird
    dessen hinterlegte Basis-URL direkt verwendet. Sonst ein frisch
    aufgebauter SSH-Tunnel zum hinterlegten Ziel. Merkt sich waehrenddessen
    das Ziel fuer rollen_modell_override()."""
    if not ssh_ziel_id:
        yield settings.ollama_url
        return

    row = db.ssh_ziel_lesen(settings.database_path, ssh_ziel_id)
    if row is None:
        raise HTTPException(404, "KI-Ziel nicht gefunden.")

    token = _aktuelles_ki_ziel.set(ssh_ziel_id)
    try:
        if row["auth_method"] == "direct":
            yield row["host"]
            return

        ziel = ssh_ziel_aus_db(settings, ssh_ziel_id)
        try:
            with ssh_manager.tunnel(ziel) as t:
                yield t.base_url
        except ssh_manager.SSHVerbindungsFehler as e:
            raise HTTPException(502, f"SSH-Verbindung fehlgeschlagen: {e}") from e
    finally:
        try:
            _aktuelles_ki_ziel.reset(token)
        except ValueError:
            # Anderer Context (z.B. Generator in anderem Task beendet): dann
            # ist der Wert dort ohnehin nicht mehr sichtbar.
            pass


# Welche ssh_targets-Spalte den sd-server-Port des jeweiligen Bildmodells haelt.
BILD_MODELL_PORT_SPALTE = {
    "flux": "bildki_port",
    "pony": "bildki_port_pony",
    "krea2": "bildki_port_krea2",
}


@contextmanager
def bild_basis_url(settings: Settings, ziel_id: str, modell: str = "flux"):
    """Liefert eine base_url fuer app/core/bild_generierung.py - Pendant zu
    ollama_basis_url() fuer den sd-server-Container, der auf demselben Host
    wie das gewaehlte Text-KI-Ziel laeuft, aber auf einem eigenen Port.
    modell waehlt zwischen den zwei unabhaengigen sd-server-Instanzen, die auf
    demselben KI-Ziel laufen koennen (siehe app/db.py): "flux" -> bildki_port
    (FLUX.1-schnell), "pony" -> bildki_port_pony (Pony Diffusion V6 XL +
    Realism-LoRA). Anders als bei Ollama gibt es hier KEIN implizites
    lokales Standardziel - ohne konfigurierten Port ist Bildgenerierung mit
    diesem Modell fuer dieses KI-Ziel schlicht nicht verfuegbar."""
    spalte = BILD_MODELL_PORT_SPALTE.get(modell)
    if spalte is None:
        raise HTTPException(400, f"Unbekanntes Bildmodell \"{modell}\".")
    row = db.ssh_ziel_lesen(settings.database_path, ziel_id)
    if row is None:
        raise HTTPException(404, "KI-Ziel nicht gefunden.")
    port = row[spalte]
    if port is None:
        raise HTTPException(
            400, f"Für dieses KI-Ziel ist keine Bildgenerierung mit dem Modell "
                 f"\"{modell}\" konfiguriert (Port fehlt, siehe Tab \"KI-Ziele\")."
        )

    if row["auth_method"] == "direct":
        teile = urlsplit(row["host"])
        host_ohne_port = (teile.hostname or teile.netloc.split(":")[0])
        neuer_netloc = f"{host_ohne_port}:{port}"
        yield urlunsplit((teile.scheme, neuer_netloc, "", "", ""))
        return

    ziel = ssh_ziel_aus_db(settings, ziel_id)
    bild_ziel = dataclasses.replace(ziel, remote_ollama_port=port)
    try:
        with ssh_manager.tunnel(bild_ziel) as t:
            yield t.base_url
    except ssh_manager.SSHVerbindungsFehler as e:
        raise HTTPException(502, f"SSH-Verbindung fehlgeschlagen: {e}") from e


def _steuer_url_aus_direct_host(host: str, steuer_port: int) -> str:
    teile = urlsplit(host)
    host_ohne_port = teile.hostname or teile.netloc.split(":")[0]
    return urlunsplit((teile.scheme or "http", f"{host_ohne_port}:{steuer_port}", "", "", ""))


def athene_steuerung_verfuegbar(settings: Settings, ziel_id: str) -> bool:
    """True, wenn dieses KI-Ziel seine Container/RAM fernsteuern kann - per
    Steuer-Dienst ('direct' + steuer_port + Token) oder per SSH (echtes
    SSH-Ziel)."""
    row = db.ssh_ziel_lesen(settings.database_path, ziel_id)
    if row is None:
        return False
    if row["auth_method"] == "direct":
        geheim = db.ssh_ziel_geheimnis(row, settings.secret_key_path)
        return bool(row["steuer_port"] and geheim.get("steuer_token"))
    return True


def athene_status(settings: Settings, ziel_id: str, container_namen: list[str]) -> dict:
    """Speicher-/Container-Lage des KI-Hosts (siehe
    app/core/athene_steuerung.py). Wirft SteuerFehler, wenn der Host nicht
    fernsteuerbar/erreichbar ist."""
    row = db.ssh_ziel_lesen(settings.database_path, ziel_id)
    if row is None:
        raise HTTPException(404, "KI-Ziel nicht gefunden.")
    if row["auth_method"] == "direct":
        geheim = db.ssh_ziel_geheimnis(row, settings.secret_key_path)
        token = geheim.get("steuer_token")
        if not row["steuer_port"] or not token:
            raise ath.SteuerFehler(
                "Für dieses KI-Ziel ist kein Steuer-Dienst konfiguriert "
                "(Port + Token, siehe Tab \"KI-Ziele\")."
            )
        return ath.status_ueber_http(
            _steuer_url_aus_direct_host(row["host"], row["steuer_port"]), token, container_namen,
        )
    return ath.status_ueber_ssh(ssh_ziel_aus_db(settings, ziel_id), container_namen)


def athene_container_setzen(settings: Settings, ziel_id: str, name: str, aktion: str) -> dict:
    row = db.ssh_ziel_lesen(settings.database_path, ziel_id)
    if row is None:
        raise HTTPException(404, "KI-Ziel nicht gefunden.")
    if row["auth_method"] == "direct":
        geheim = db.ssh_ziel_geheimnis(row, settings.secret_key_path)
        token = geheim.get("steuer_token")
        if not row["steuer_port"] or not token:
            raise ath.SteuerFehler("Kein Steuer-Dienst für dieses KI-Ziel konfiguriert.")
        return ath.container_ueber_http(
            _steuer_url_aus_direct_host(row["host"], row["steuer_port"]), token, name, aktion,
        )
    return ath.container_ueber_ssh(ssh_ziel_aus_db(settings, ziel_id), name, aktion)


def athene_docker_starten(settings: Settings, ziel_id: str) -> dict:
    """Docker (Desktop) auf dem KI-Host hochfahren - nur ueber den Steuer-
    Dienst eines 'direct'-Ziels moeglich (Windows-PC); bei SSH-Zielen laeuft
    docker als Dienst und wird hier nicht gestartet."""
    row = db.ssh_ziel_lesen(settings.database_path, ziel_id)
    if row is None:
        raise HTTPException(404, "KI-Ziel nicht gefunden.")
    if row["auth_method"] != "direct":
        raise ath.SteuerFehler("Docker lässt sich bei SSH-Zielen nicht von hier starten.")
    geheim = db.ssh_ziel_geheimnis(row, settings.secret_key_path)
    token = geheim.get("steuer_token")
    if not row["steuer_port"] or not token:
        raise ath.SteuerFehler("Kein Steuer-Dienst für dieses KI-Ziel konfiguriert.")
    return ath.docker_starten_ueber_http(
        _steuer_url_aus_direct_host(row["host"], row["steuer_port"]), token,
    )


def rollen_modell_override(settings: Settings, persona: str) -> str | None:
    """Admin-Override fuer das Modell einer ROLLEN-Persona (siehe
    app/core/rollen.py) auf dem aktuellen KI-Ziel (siehe _aktuelles_ki_ziel),
    gepflegt im Tab "KI-Ziele" -> Persona-Modell-Zuordnung. None bedeutet:
    kein Override gesetzt (oder kein Ziel aktiv), es bleibt beim Default aus
    rollen.py. Bewusst hier statt in app/core/ollama_client.py, damit core/
    ohne DB-Zugriff bleibt (siehe dortiger Kommentar zu sammle_antwort())."""
    ziel_id = _aktuelles_ki_ziel.get()
    if not ziel_id:
        return None
    return db.persona_modell_lesen(settings.database_path, ziel_id, persona)
