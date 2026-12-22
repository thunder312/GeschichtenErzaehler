"""Eine abgerissene Statusabfrage darf den laufenden Bild-Job nicht verwerfen."""
import asyncio
import base64

import httpx
import pytest

from app.core import bild_generierung as b


def _lauf(monkeypatch, abbrueche, timeout=600.0):
    rest = [abbrueche]

    def antworten(anfrage):
        if anfrage.method == "POST":
            return httpx.Response(202, json={"id": "job1"})
        if rest[0]:
            rest[0] -= 1
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        bild = base64.b64encode(b"PNGDATEN").decode()
        return httpx.Response(200, json={"status": "completed", "result": {"images": [{"b64_json": bild}]}})

    echt = httpx.AsyncClient
    monkeypatch.setattr(b.httpx, "AsyncClient",
                        lambda **kw: echt(transport=httpx.MockTransport(antworten), **kw))
    monkeypatch.setattr(b, "POLL_INTERVALL_S", 0)
    return asyncio.run(b.generiere_cover("http://x", "Schmiede", timeout=timeout))


def test_abgerissene_abfrage_wird_wiederholt(monkeypatch):
    assert _lauf(monkeypatch, abbrueche=2) == b"PNGDATEN"


def test_nach_ablauf_der_frist_bleibt_es_ein_fehler(monkeypatch):
    with pytest.raises(b.BildGenerierungFehler):
        _lauf(monkeypatch, abbrueche=10**9, timeout=0.2)
