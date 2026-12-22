"""Pydantic-Modelle fuer die STRUKTURIERTEN Antworten der beiden parallel
laufenden Pruefer-Rollen ("anachronismus", "kontinuitaet") - ersetzt das
frueher freiformulierte Markdown (Tabelle bzw. nummerierte Liste), damit
Fundstellen zuverlaessig im Kapiteltext wiedergefunden (siehe fundstellen.py)
und ueberlappende Funde beider Pruefer deterministisch zusammengefuehrt
werden koennen (siehe befunde_merge.py), ohne bruechiges Markdown-Parsing.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Literal, get_args

from pydantic import BaseModel, ValidationError, model_validator

logger = logging.getLogger(__name__)


def _vollstaendige_eintraege(text: str) -> list[dict]:
    """Alle vollstaendigen Objekte am Anfang der "befunde"-Liste einer
    abgeschnittenen Antwort."""
    anfang = re.search(r'"befunde"\s*:\s*\[', text)
    if not anfang:
        return []
    decoder, position, eintraege = json.JSONDecoder(), anfang.end(), []
    while True:
        position = text.find("{", position)
        if position < 0:
            return eintraege
        try:
            eintrag, position = decoder.raw_decode(text, position)
        except json.JSONDecodeError:
            return eintraege
        eintraege.append(eintrag)


class _BefundAntwort(BaseModel):
    """Verwirft nur die kaputten EINZEL-Eintraege einer Antwort. Frueher machte
    ein einziger falsch geschriebener Feldname (gemma4:26b: "w widerspruch")
    alle Funde des Pruefers unlesbar. Sind ALLE Eintraege kaputt, bleibt es
    beim Validierungsfehler ("Antwort konnte nicht gelesen werden")."""

    @classmethod
    def model_validate_json(cls, json_data, **kwargs):
        # Am Token-Limit abgeschnittene Antwort (gemma4:26b wiederholt sich
        # manchmal endlos): die fertigen Eintraege zaehlen trotzdem. Doppelte
        # entfernt der Aufrufer ohnehin (pipeline._ohne_eigene_duplikate).
        try:
            return super().model_validate_json(json_data, **kwargs)
        except ValidationError:
            eintraege = _vollstaendige_eintraege(str(json_data))
            if not eintraege:
                raise
            logger.warning("Unvollstaendige Pruefer-Antwort (%s): %d Eintraege gerettet",
                           cls.__name__, len(eintraege))
            return cls.model_validate({"befunde": eintraege})

    @model_validator(mode="before")
    @classmethod
    def _kaputte_eintraege_verwerfen(cls, daten):
        if not isinstance(daten, dict) or not isinstance(daten.get("befunde"), list):
            return daten
        eintrag_klasse = get_args(cls.model_fields["befunde"].annotation)[0]
        gueltig = []
        for eintrag in daten["befunde"]:
            try:
                gueltig.append(eintrag_klasse.model_validate(eintrag))
            except ValidationError as e:
                logger.warning("Pruefer-Eintrag verworfen (%s): %.200r", cls.__name__, eintrag)
                fehler = e
        if daten["befunde"] and not gueltig:
            raise ValueError(f"Kein Eintrag lesbar: {fehler}")
        return {**daten, "befunde": gueltig}


class AnachronismusEintrag(BaseModel):
    kategorie: Literal["anachronismus", "stimmigkeit"]
    fundstelle: str
    problem: str
    sicherheit: Literal["hoch", "mittel", "gering"]
    vorschlag: str | None = None


class AnachronismusAntwortLLM(_BefundAntwort):
    befunde: list[AnachronismusEintrag] = []


class KontinuitaetEintrag(BaseModel):
    zitat: str
    widerspruch: str
    beleg: str
    unsicher: bool = False
    vorschlag: str | None = None


class KontinuitaetAntwortLLM(_BefundAntwort):
    befunde: list[KontinuitaetEintrag] = []


class LektorEintrag(BaseModel):
    fundstelle: str
    problem: str
    vorschlag: str


class LektorAntwortLLM(_BefundAntwort):
    befunde: list[LektorEintrag] = []
