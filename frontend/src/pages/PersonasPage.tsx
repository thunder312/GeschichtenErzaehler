import Editor from "@monaco-editor/react";
import { useEffect, useState } from "react";
import { api } from "../api/client";
import { CollapsibleCard } from "../components/CollapsibleCard";
import { Button, Card, CardTitle } from "../components/ui";

interface PersonasPageProps {
  ordner: string;
}

const BESCHRIFTUNG: Record<string, string> = {
  architekt: "🗺️ Architekt",
  autor: "✍️ Autor",
  pruefer_anachronismus: "🔍 Anachronismus- & Stimmigkeits-Prüfer",
  chronist: "📖 Chronist",
  pruefer_kontinuitaet: "🔗 Kontinuitäts-Prüfer",
  lektor: "🪄 Lektor",
  pruefer_satzbau: "📐 Satzbau-Prüfer (abgeschaltet)",
};

/** Editor fuer die Rollen-Prompts (personas/*.txt) dieses Projekts. Jedes
 * Projekt haelt beim Anlegen eine eigene Kopie der 6 Personas (siehe
 * app/core/projekt_dateien.py:projekt_anlegen) - Aenderungen hier wirken
 * sich deshalb nur auf DIESES Projekt aus, nicht auf die zentrale
 * Epochen-/Personas-Bibliothek. */
export function PersonasPage({ ordner }: PersonasPageProps) {
  const [namen, setNamen] = useState<string[]>([]);
  const [ausgewaehlt, setAusgewaehlt] = useState<string | null>(null);
  const [inhalt, setInhalt] = useState("");
  const [wirdGeladen, setWirdGeladen] = useState(true);
  const [wirdGespeichert, setWirdGespeichert] = useState(false);
  const [gespeichertHinweis, setGespeichertHinweis] = useState<string | null>(null);

  useEffect(() => {
    api.personasAuflisten(ordner).then((liste) => {
      setNamen(liste);
      if (liste.length > 0) setAusgewaehlt(liste[0]);
    });
  }, [ordner]);

  useEffect(() => {
    if (!ausgewaehlt) return;
    setWirdGeladen(true);
    setGespeichertHinweis(null);
    api.personaLesen(ordner, ausgewaehlt).then((text) => {
      setInhalt(text);
      setWirdGeladen(false);
    });
  }, [ordner, ausgewaehlt]);

  async function speichern() {
    if (!ausgewaehlt) return;
    setWirdGespeichert(true);
    setGespeichertHinweis(null);
    try {
      await api.personaSchreiben(ordner, ausgewaehlt, inhalt);
      setGespeichertHinweis("Gespeichert.");
    } finally {
      setWirdGespeichert(false);
    }
  }

  return (
    <div className="seite grid grid-cols-1 items-start gap-6 p-4 sm:p-6 lg:grid-cols-[1fr_3fr]">
      <Card>
        <CardTitle>🎭 Personas</CardTitle>
        <ul className="space-y-1">
          {namen.map((name) => (
            <li key={name}>
              <button
                onClick={() => setAusgewaehlt(name)}
                className={`w-full rounded-lg px-3 py-2 text-left text-sm transition-colors ${
                  ausgewaehlt === name
                    ? "bg-accent-soft text-accent-light"
                    : "text-text-muted hover:bg-surface-hover hover:text-text"
                }`}
              >
                {BESCHRIFTUNG[name] ?? name}
              </button>
            </li>
          ))}
        </ul>
      </Card>

      <CollapsibleCard
        title={ausgewaehlt ? (BESCHRIFTUNG[ausgewaehlt] ?? ausgewaehlt) : "Persona wählen"}
        aktionen={
          <>
            {gespeichertHinweis && <span className="text-xs text-accent-light">{gespeichertHinweis}</span>}
            <Button onClick={speichern} disabled={wirdGespeichert || wirdGeladen || !ausgewaehlt}>
              {wirdGespeichert ? "Speichert..." : "Speichern"}
            </Button>
          </>
        }
      >
        <Editor
          height="clamp(320px, 70vh, 640px)"
          defaultLanguage="markdown"
          value={inhalt}
          onChange={(v) => setInhalt(v ?? "")}
          theme="vs-dark"
          options={{ wordWrap: "on", minimap: { enabled: false }, fontSize: 14 }}
        />
      </CollapsibleCard>
    </div>
  );
}
