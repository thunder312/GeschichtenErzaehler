from app.core import leitwoerter as lw


def test_zaehle_findet_stamm_und_formen():
    z = lw.zaehle("Sie fühlte sich sicher. Die Sicherheit tat gut, Geborgenheit, geborgen. Angst und Ängste.")
    assert z["Sicherheit / sicher fühlen"] == 2
    assert z["Geborgenheit / geborgen"] == 2
    assert z["Angst / Ängste"] == 2


def test_hinweisblock_erst_ab_schwelle(tmp_path):
    (tmp_path / "kapitel_01.md").write_text("Sie spürte Angst. Angst.", encoding="utf-8")
    assert lw.hinweisblock(tmp_path, 1) == ""  # 2x < Schwelle
    (tmp_path / "kapitel_02.md").write_text("Wieder Angst, fühlte sich geborgen.", encoding="utf-8")
    block = lw.hinweisblock(tmp_path, 2)
    assert "Angst / Ängste: bisher 3x" in block
    assert "Geborgenheit" not in block  # nur 1x
    # nur Kapitel bis n-1 zaehlen
    assert lw.hinweisblock(tmp_path, 1) == ""


def test_hinweisblock_ohne_kapitel_leer(tmp_path):
    assert lw.hinweisblock(tmp_path, 0) == ""
    assert lw.hinweisblock(tmp_path, 3) == ""
