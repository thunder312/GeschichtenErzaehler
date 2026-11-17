from app.api import pipeline as pl
from app.core import heuristik as h

GERUEST = """## Kapitelplan
*   **Kapitel eins: Anfang**
    *   Vergangene Zeit:
    *   Ereignis: Es beginnt.
    *   Zielwortzahl: ca. 1500 Wörter.
    *   Zustand am Kapitelende: Grete liegt im Krankenquartier.
*   **Kapitel zwei: Weiter**
    *   Vergangene Zeit: Drei Tage später
    *   Ereignis: Grete erwacht.
    *   Zielwortzahl: ca. 1500 Wörter.
    *   Zustand am Kapitelende: Grete arbeitet in der Küche, die Kluft bleibt sichtbar.
"""


def test_chronik_ersetzt_block_und_verwirft_spaetere(tmp_path):
    pl._chronik_eintrag_setzen(tmp_path, 1, "- A")
    pl._chronik_eintrag_setzen(tmp_path, 2, "- B")
    pl._chronik_eintrag_setzen(tmp_path, 3, "- C")
    pl._chronik_eintrag_setzen(tmp_path, 2, "- B neu")
    text = pl.chronik_lesen(tmp_path)
    assert "- A" in text and "- B neu" in text
    assert "- C" not in text and "- B\n" not in text
    assert pl.chronik_lesen(tmp_path, 1) == "## Kapitel 1\n- A"


def test_chronik_fehlt_leer(tmp_path):
    assert pl.chronik_lesen(tmp_path) == ""


def test_anschluss_nennt_ende_des_vorkapitels():
    assert pl._anschluss_block(GERUEST, 1) == ""
    block = pl._anschluss_block(GERUEST, 2)
    assert "Grete liegt im Krankenquartier" in block
    assert "Drei Tage später" in block
    assert "ältere Szenen" in block


def test_geruest_formulierung_wird_erkannt():
    block = "Zustand am Kapitelende: Das Geheimnis wartet geduldig auf eine Entscheidung."
    text = "Er sah sie an. Das Geheimnis wartet geduldig auf eine Entscheidung, dachte er."
    assert h.geruest_formulierungen_pruefen(text, block)
    assert not h.geruest_formulierungen_pruefen("Ganz anderer Text hier.", block)
    assert not h.geruest_formulierungen_pruefen(text, None)
