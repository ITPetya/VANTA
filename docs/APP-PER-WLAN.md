# App automatisch über WLAN erneuern

Mit der kostenlosen Apple-ID ist die Signatur der App 7 Tage gültig. Statt sie wöchentlich per Kabel zu erneuern (docs/APP-PER-USB.md), signiert und installiert der Server sie selbst über das Heimnetz neu, sobald sie älter als 4 Tage ist und das iPhone im WLAN erreichbar ist. Dabei wird immer die neueste veröffentlichte Version installiert, App-Updates kommen also automatisch mit.

Getestet mit iOS 26.7 (iPhone, Debian 13, xtool, netmuxd 0.4).

## Voraussetzungen

- `xtool` ist eingerichtet (`xtool auth`) und die Installation per Kabel klappt (docs/APP-PER-USB.md).
- Server und iPhone sind im selben Heimnetz.

## Einrichtung (einmalig)

1. **WLAN-Verbindung auf dem iPhone einschalten.** iPhone per Kabel anstecken und entsperren:
   ```bash
   sudo apt install -y pipx && pipx install pymobiledevice3 && pipx ensurepath
   # neue Shell öffnen, dann:
   pymobiledevice3 lockdown wifi-connections on
   pymobiledevice3 lockdown wifi-connections     # zeigt den Zustand
   ```
2. **Firewall:** Das iPhone kündigt sich per mDNS an (Netz an das eigene Heimnetz anpassen). Die Regeln für ausgehende Verbindungen zum iPhone stehen in docs/NETZ.md:
   ```bash
   sudo ufw allow from 172.16.0.0/16 to any port 5353 proto udp
   ```
3. **netmuxd installieren** (Ersatz für usbmuxd mit WLAN-Unterstützung, nur für das Netz; USB bleibt beim System-usbmuxd):
   ```bash
   cd /tmp
   curl -fsSLO https://github.com/jkcoxson/netmuxd/releases/latest/download/netmuxd-x86_64-unknown-linux-gnu.tar.gz
   tar xzf netmuxd-x86_64-unknown-linux-gnu.tar.gz
   sudo install -m 755 netmuxd /usr/local/bin/netmuxd
   sudo cp /srv/vanta/deploy/systemd/netmuxd.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now netmuxd
   ```
4. **Prüfen:** Kabel ab, iPhone im WLAN:
   ```bash
   USBMUXD_SOCKET_ADDRESS=127.0.0.1:27015 xtool devices     # "... [network]: <udid>"
   ```
5. **Zeitplan einrichten** (`jonas` durch den Linux-Benutzer ersetzen, der `xtool auth` gemacht hat):
   ```bash
   sudo cp /srv/vanta/deploy/systemd/vanta-app-refresh@.service /srv/vanta/deploy/systemd/vanta-app-refresh@.timer /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now vanta-app-refresh@jonas.timer
   ```
6. **Erster Lauf von Hand:**
   ```bash
   /srv/vanta/deploy/vanta-app-refresh.sh --force
   /srv/vanta/deploy/vanta-app-refresh.sh --status
   ```

## Betrieb

- Der Zeitplan prüft stündlich. Ist die letzte Erneuerung jünger als 4 Tage, passiert nichts. Ist das iPhone nicht erreichbar (unterwegs), wird es eine Stunde später erneut versucht. So bleiben 3 Tage Puffer.
- Auch `vanta-app-update` (per Kabel) setzt den Zeitstempel, danach wartet die WLAN-Erneuerung wieder 4 Tage.
- Protokoll: `journalctl -u vanta-app-refresh@jonas.service -n 50`
- Die App zeigt unter **Einstellungen > App-Signatur**, bis wann sie gültig ist, und erinnert einen Tag vor Ablauf per Mitteilung.
- Einstellungen per Umgebungsvariable im Dienst (`systemctl edit vanta-app-refresh@jonas.service`): `VANTA_REFRESH_AFTER_DAYS` (Standard 4), `VANTA_NETMUXD_ADDRESS` (Standard 127.0.0.1:27015).

## Grenzen

- Nur im Heimnetz: Die Erkennung per mDNS geht nicht über Tailscale.
- Kostenloses Konto: höchstens 3 eigene Apps gleichzeitig auf dem iPhone, höchstens 10 neue App-IDs pro Woche.
- `netmuxd` liest die Kopplung aus `/var/lib/lockdown`. Wird das iPhone zurückgesetzt oder die Kopplung gelöscht, einmal per Kabel neu koppeln und Schritt 1 wiederholen.
