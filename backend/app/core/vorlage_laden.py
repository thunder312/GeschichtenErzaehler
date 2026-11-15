"""Vorlagen-Material fuer "KI entwirft das Gerüst": Text aus einer Webseite
(URL) oder einer hochgeladenen Datei (.txt/.md/.html/.pdf) holen.

Das Ergebnis wandert NICHT direkt in den KI-Aufruf, sondern zurueck ins
Frontend (Feld "Vorlage / Material" im Overlay) - der Nutzer sieht und
bereinigt den Text vor dem Start (gleiches Muster wie der PDF-Import im
Analysator, app/api/analysator.py:analysator_pdf_text). Nichts wird gespeichert.

Sicherheit beim URL-Abruf (der Server holt eine vom Nutzer genannte Adresse ab,
klassisches SSRF-Risiko): nur http/https auf Port 80/443, der Host muss auf
oeffentliche IP-Adressen aufloesen (kein localhost, keine privaten/Link-Local-
Netze - dort liegen z.B. die Ollama-Ports und Metadaten-Dienste), Weiterleitungen
werden einzeln nachgeprueft, Timeout und Groessenlimit. Restrisiko: DNS-Rebinding
zwischen Pruefung und Verbindung - bei einem Einzelnutzer-Tool mit Login
vertretbar.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from app.core import pdf_text

MAX_URL_BYTES = 3 * 1024 * 1024
MAX_DATEI_BYTES = 30 * 1024 * 1024  # PDF-Grenze aus pdf_text.MAX_BYTES
MAX_TEXT_DATEI_BYTES = 3 * 1024 * 1024
MAX_UMLEITUNGEN = 4
TIMEOUT_SEKUNDEN = 15.0
ERLAUBTE_PORTS = {80, 443}
# Obergrenze fuer EINE geladene Quelle - das Feld im Overlay darf mehrere
# Quellen sammeln, gekuerzt wird erst beim Start (geruest_ki.VORLAGE_MAX_ZEICHEN).
MAX_QUELLE_ZEICHEN = 60000

_HTML_TYPEN = ("text/html", "application/xhtml+xml")
_TEXT_TYPEN = ("text/plain", "text/markdown")


class VorlageFehler(Exception):
    """Fehler mit nutzerlesbarer Meldung (wird als HTTP 422 durchgereicht)."""


@dataclass
class VorlageText:
    text: str
    titel: str
    quelle: str
    gekuerzt: bool


# --------------------------------------------------------------------------
# HTML -> Text
# --------------------------------------------------------------------------

MENUE_MIN_LAENGE = 6

_UEBERSPRINGEN = {"script", "style", "noscript", "svg", "nav", "footer", "aside", "form", "template", "iframe"}
_BLOCK = {
    "p", "div", "br", "li", "ul", "ol", "tr", "table", "section", "article", "main", "blockquote",
    "dd", "dt", "dl", "pre", "h1", "h2", "h3", "h4", "h5", "h6", "figcaption", "header",
}


class _TextSammler(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._haupt = 0  # Tiefe innerhalb <article>/<main>
        self._in_title = False
        self.titel = ""
        self.alles: list[str] = []
        self.haupt: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag in _UEBERSPRINGEN:
            self._skip += 1
            return
        if tag in ("article", "main"):
            self._haupt += 1
        if tag in _BLOCK:
            self._schreiben("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in _UEBERSPRINGEN:
            self._skip = max(0, self._skip - 1)
            return
        if tag in ("article", "main"):
            self._haupt = max(0, self._haupt - 1)
        if tag in _BLOCK:
            self._schreiben("\n")

    def handle_data(self, data):
        if self._in_title:
            self.titel += data
            return
        if self._skip:
            return
        self._schreiben(data)

    def _schreiben(self, s: str) -> None:
        self.alles.append(s)
        if self._haupt:
            self.haupt.append(s)


def _zeilen_bereinigen(rohtext: str) -> str:
    zeilen = [re.sub(r"[ \t ]+", " ", z).strip() for z in rohtext.replace("\r", "").split("\n")]
    nichtleer = [z for z in zeilen if z]
    # Menue-/Sprachlisten (z.B. Wikipedias "26 weitere Sprachen"): mindestens
    # MENUE_MIN_LAENGE kurze Zeilen (<= 3 Woerter) am Stueck sind kein Fliesstext.
    behalten: list[str] = []
    i = 0
    while i < len(nichtleer):
        j = i
        while j < len(nichtleer) and len(nichtleer[j].split()) <= 3:
            j += 1
        if j - i >= MENUE_MIN_LAENGE:
            i = j
            continue
        behalten.extend(nichtleer[i:max(j, i + 1)])
        i = max(j, i + 1)
    return "\n\n".join(behalten)


def html_zu_text(html: str) -> tuple[str, str]:
    """(titel, text). Bevorzugt den Inhalt von <article>/<main>, sonst den
    ganzen Body ohne Navigation/Fuss/Skripte."""
    p = _TextSammler()
    try:
        p.feed(html)
        p.close()
    except Exception:  # kaputtes HTML: nimm, was bis dahin gesammelt wurde
        pass
    haupt = _zeilen_bereinigen("".join(p.haupt))
    gesamt = _zeilen_bereinigen("".join(p.alles))
    text = haupt if len(haupt) >= 500 else gesamt
    return re.sub(r"\s+", " ", p.titel).strip(), text


# --------------------------------------------------------------------------
# Rohbytes -> Text
# --------------------------------------------------------------------------

def _dekodieren(daten: bytes, charset: str | None = None) -> str:
    if charset:
        try:
            return daten.decode(charset)
        except (LookupError, UnicodeDecodeError):
            pass
    try:
        return daten.decode("utf-8")
    except UnicodeDecodeError:
        return daten.decode("cp1252", errors="replace")


def _begrenzen(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_QUELLE_ZEICHEN:
        return text, False
    schnitt = text.rfind("\n\n", 0, MAX_QUELLE_ZEICHEN)
    if schnitt < MAX_QUELLE_ZEICHEN * 0.7:
        schnitt = MAX_QUELLE_ZEICHEN
    return text[:schnitt].rstrip(), True


def _text_aus_bytes(daten: bytes, inhaltstyp: str, quelle: str, charset: str | None = None) -> VorlageText:
    inhaltstyp = inhaltstyp.lower()
    titel = ""
    if inhaltstyp == "application/pdf":
        try:
            text = pdf_text.pdf_text_extrahieren(daten).text
        except pdf_text.PdfFehler as e:
            raise VorlageFehler(str(e)) from e
    elif inhaltstyp in _HTML_TYPEN:
        titel, text = html_zu_text(_dekodieren(daten, charset))
    elif inhaltstyp in _TEXT_TYPEN:
        text = _dekodieren(daten, charset).replace("\r\n", "\n").strip()
    else:
        raise VorlageFehler(f"Dateityp '{inhaltstyp or 'unbekannt'}' wird nicht unterstützt (erlaubt: Webseite, Text, PDF).")
    text = text.strip()
    if len(text.split()) < 20:
        raise VorlageFehler(
            "Es wurde kaum Text gefunden. Bei Seiten, die ihren Inhalt erst per JavaScript nachladen "
            "oder hinter einer Anmeldung liegen, bitte den Text kopieren und direkt einfügen."
        )
    text, gekuerzt = _begrenzen(text)
    return VorlageText(text=text, titel=titel, quelle=quelle, gekuerzt=gekuerzt)


# --------------------------------------------------------------------------
# Datei-Upload
# --------------------------------------------------------------------------

_ENDUNG_ZU_TYP = {
    ".txt": "text/plain", ".md": "text/plain", ".markdown": "text/plain",
    ".html": "text/html", ".htm": "text/html", ".pdf": "application/pdf",
}


def datei_text(dateiname: str, daten: bytes) -> VorlageText:
    name = (dateiname or "Datei").strip()
    endung = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    typ = _ENDUNG_ZU_TYP.get(endung)
    if typ is None:
        raise VorlageFehler("Nur .txt, .md, .html und .pdf werden unterstützt.")
    grenze = MAX_DATEI_BYTES if typ == "application/pdf" else MAX_TEXT_DATEI_BYTES
    if len(daten) > grenze:
        raise VorlageFehler(f"Die Datei ist zu groß (mehr als {grenze // (1024 * 1024)} MB).")
    return _text_aus_bytes(daten, typ, name)


# --------------------------------------------------------------------------
# URL-Abruf
# --------------------------------------------------------------------------

def _ip_ist_oeffentlich(adresse: str) -> bool:
    try:
        ip = ipaddress.ip_address(adresse.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def url_pruefen(url: str) -> str:
    """Wirft VorlageFehler, wenn die Adresse nicht abgerufen werden darf.
    Gibt die bereinigte URL zurueck."""
    url = (url or "").strip()
    teile = urlsplit(url)
    if teile.scheme not in ("http", "https") or not teile.hostname:
        raise VorlageFehler("Bitte eine vollständige Adresse mit http:// oder https:// angeben.")
    if teile.username or teile.password:
        raise VorlageFehler("Adressen mit Zugangsdaten sind nicht erlaubt.")
    try:
        port = teile.port or (443 if teile.scheme == "https" else 80)
    except ValueError as e:
        raise VorlageFehler("Ungültiger Port in der Adresse.") from e
    if port not in ERLAUBTE_PORTS:
        raise VorlageFehler("Nur die Standard-Ports 80 und 443 sind erlaubt.")
    try:
        infos = socket.getaddrinfo(teile.hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise VorlageFehler(f"Der Host '{teile.hostname}' wurde nicht gefunden.") from e
    adressen = {i[4][0] for i in infos}
    if not adressen or not all(_ip_ist_oeffentlich(a) for a in adressen):
        raise VorlageFehler("Diese Adresse liegt nicht im öffentlichen Internet und wird nicht abgerufen.")
    return url


def user_agent(kontakt: str = "") -> str:
    """Ehrliche Kennung mit Kontaktangabe (Wikimedia-User-Agent-Richtlinie)."""
    kontakt = kontakt.strip()
    return f"GeschichtenErzaehler/1.0 ({kontakt})" if kontakt else "GeschichtenErzaehler/1.0"


def _hole(url: str, kontakt: str = "") -> tuple[bytes, str, str | None, str]:
    """Holt die URL (mit Pruefung jeder Weiterleitung). Rueckgabe: (Bytes,
    Inhaltstyp, Zeichensatz, Endadresse)."""
    with httpx.Client(
        timeout=httpx.Timeout(TIMEOUT_SEKUNDEN), follow_redirects=False,
        headers={
            "User-Agent": user_agent(kontakt),
            "Accept": "text/html,text/plain,application/pdf;q=0.9,*/*;q=0.1",
            "Accept-Language": "de,en;q=0.8",
        },
    ) as client:
        aktuell = url
        for _ in range(MAX_UMLEITUNGEN + 1):
            aktuell = url_pruefen(aktuell)
            try:
                with client.stream("GET", aktuell) as r:
                    if r.is_redirect:
                        ziel = r.headers.get("location")
                        if not ziel:
                            raise VorlageFehler("Die Seite leitet ohne Ziel weiter.")
                        aktuell = urljoin(aktuell, ziel)
                        continue
                    if r.status_code in (401, 403, 429):
                        raise VorlageFehler(
                            f"Die Seite verweigert automatische Abrufe (Fehler {r.status_code}). "
                            "Bitte den Text kopieren und direkt einfügen oder die Seite als PDF/Datei "
                            "speichern und hochladen."
                        )
                    if r.status_code >= 400:
                        raise VorlageFehler(f"Die Seite antwortet mit Fehler {r.status_code}.")
                    teile: list[bytes] = []
                    summe = 0
                    for block in r.iter_bytes():
                        summe += len(block)
                        if summe > MAX_URL_BYTES:
                            raise VorlageFehler(
                                f"Die Seite ist zu groß (mehr als {MAX_URL_BYTES // (1024 * 1024)} MB)."
                            )
                        teile.append(block)
                    kopf = r.headers.get("content-type", "")
                    typ = kopf.split(";")[0].strip().lower()
                    treffer = re.search(r"charset=([\w\-]+)", kopf, re.IGNORECASE)
                    return b"".join(teile), typ, (treffer.group(1) if treffer else None), aktuell
            except httpx.TimeoutException as e:
                raise VorlageFehler("Zeitüberschreitung beim Abrufen der Seite.") from e
            except httpx.HTTPError as e:
                raise VorlageFehler(f"Die Seite konnte nicht abgerufen werden: {e}") from e
        raise VorlageFehler("Zu viele Weiterleitungen.")


def url_text(url: str, kontakt: str = "") -> VorlageText:
    daten, typ, charset, endadresse = _hole(url, kontakt)
    if not typ:
        typ = "text/html"
    return _text_aus_bytes(daten, typ, endadresse, charset)
