"""Pydantic-Modelle fuer die STRUKTURIERTEN Antworten der beiden parallel
laufenden Pruefer-Rollen ("anachronismus", "kontinuitaet") - ersetzt das
frueher freiformulierte Markdown (Tabelle bzw. nummerierte Liste), damit
Fundstellen zuverlaessig im Kapiteltext wiedergefunden (siehe fundstellen.py)
und ueberlappende Funde beider Pruefer deterministisch zusammengefuehrt
werden koennen (siehe befunde_merge.py), ohne bruechiges Markdown-Parsing.
"""
from __future__ import annotations

import logging
from typing import Literal, get_args

from pydantic import BaseModel, ValidationError, model_validator

logger = logging.getLogger(__name__)


class _BefundAntwort(BaseModel):
    """Verwirft nur die kaputten EINZEL-Eintraege einer Antwort. Frueher machte
    ein einziger falsch geschriebener Feldname (gemma4:26b: "w widerspruch")
    alle Funde des Pruefers unlesbar. Sind ALLE Eintraege kaputt, bleibt es
    beim Validierungsfehler ("Antwort konnte nicht gelesen werden")."""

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
