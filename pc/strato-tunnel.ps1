# Reverse-SSH-Tunnel PC -> Strato, damit Prod (geschichten.daniel-ertl.de)
# das Ollama auf diesem PC nutzen kann. Gegenstück zu
# athene/systemd/strato-tunnel.service; Windows hat kein systemd, daher
# eine Endlosschleife, die per Aufgabenplanung bei der Anmeldung startet
# (Einrichtung siehe pc/README.md).
#
# Port-Zuordnung:  Strato 127.0.0.1:18331  ->  PC 127.0.0.1:11434 (Ollama)
#                  Strato 127.0.0.1:18332  ->  PC 127.0.0.1:7862  (Steuer-Dienst,
#                  "KI starten & Modelle scannen", siehe pc/steuerung-dienst.ps1)
#                  Strato 127.0.0.1:18333  ->  PC 127.0.0.1:7860  (sd-server, FLUX)
#                  Strato 127.0.0.1:18334  ->  PC 127.0.0.1:7861  (sd-server-pony)
#                  Strato 127.0.0.1:18335  ->  PC 127.0.0.1:7866  (sd-server-krea2)
# Alle Ports MÜSSEN auf Strato im "Match User tunnel"-Block bei PermitOpen
# stehen, sonst bricht der Tunnel wegen ExitOnForwardFailure sofort ab. Fehlen
# Ports, fällt das Skript stufenweise zurück, damit die KI weiter geht:
#   Stufe 0 alles | Stufe 1 ohne Krea 2 (18335) | Stufe 2 ohne Bild-KI
#   (18333-18335) | Stufe 3 nur Ollama
# (Log: "Stufe N"). Der Container-Port muss nicht laufen - der Tunnel steht
# trotzdem; Bild-Anfragen scheitern dann nur, bis die Bild-KI gestartet ist.

$ssh = "$env:SystemRoot\System32\OpenSSH\ssh.exe"
$key = "$env:USERPROFILE\.ssh\strato_tunnel_pc"
$log = "$env:LOCALAPPDATA\strato-tunnel-pc.log"

$stufe = 0

while ($true) {
    $weiterleitungen = @("-R", "18331:127.0.0.1:11434")
    if ($stufe -le 2) { $weiterleitungen += @("-R", "18332:127.0.0.1:7862") }
    if ($stufe -le 1) { $weiterleitungen += @("-R", "18333:127.0.0.1:7860", "-R", "18334:127.0.0.1:7861") }
    if ($stufe -eq 0) { $weiterleitungen += @("-R", "18335:127.0.0.1:7866") }
    "$(Get-Date -Format s) Tunnel startet (Stufe $stufe)" | Add-Content $log
    $start = Get-Date
    $zeilen = @(& $ssh -N `
        -o ExitOnForwardFailure=yes `
        -o ServerAliveInterval=15 `
        -o ServerAliveCountMax=3 `
        -o StrictHostKeyChecking=accept-new `
        -o BatchMode=yes `
        -i $key `
        @weiterleitungen `
        tunnel@82.165.153.177 2>&1)
    $zeilen | Add-Content $log
    $sofort = ((Get-Date) - $start).TotalSeconds -lt 20
    if ($sofort -and ($zeilen -match "forwarding failed")) {
        # Scheitert schon 18331 (ist in jeder Stufe dabei), hält noch eine alte,
        # tote Verbindung die Ports fest - Strato gibt sie erst nach einigen
        # Minuten frei (ClientAlive 3 x 120 s). Dann auf derselben Stufe warten,
        # sonst bliebe der Tunnel danach dauerhaft bei "nur Ollama" (Vorfall
        # 22.12.2026 nach Internet-Ausfall).
        if ($zeilen -match "listen port 18331\b") {
            "$(Get-Date -Format s) Ports auf Strato noch belegt - neuer Versuch mit Stufe $stufe" | Add-Content $log
        }
        # Wird nur ein zusätzlicher Port abgelehnt, fehlt auf Strato vermutlich
        # PermitOpen dafür -> eine Stufe weniger weiterleiten.
        elseif ($stufe -lt 3) {
            $stufe++
            "$(Get-Date -Format s) Port-Forwarding abgelehnt (PermitOpen auf Strato fehlt?) - weiter mit Stufe $stufe" | Add-Content $log
        }
    }
    # Stand die Verbindung und riss dann ab, wieder mit allen Ports versuchen.
    elseif (-not $sofort) {
        $stufe = 0
    }
    "$(Get-Date -Format s) Tunnel beendet (Exit $LASTEXITCODE), Neustart in 5 s" | Add-Content $log
    Start-Sleep -Seconds 5
}
