# Netztrennung: kein Weg vom VANTA-Server ins Heimnetz

Wird der VANTA-Server übernommen, darf er nicht als Sprungbrett ins Heimnetz dienen (SECURITY.md, Regel 7). Diese Anleitung sperrt alle Verbindungen **vom** Server **ins** Heimnetz und lässt nur zu, was VANTA braucht. Das Internet bleibt ausgehend offen (Mail, WHOOP, Untis, RSS, Claude, GitHub). Tailscale und die WLAN-Erneuerung (docs/APP-PER-WLAN.md) funktionieren weiter.

Es gibt zwei Sperren, die sich ergänzen:

1. **Server-Firewall (ufw)**: Pflicht, Teil 1 und 2.
2. **Eigenes Netz im Router (VLAN)**: optional, Teil 3. Zusätzliche Sperre außerhalb des Servers.

Platzhalter in dieser Anleitung:

- `<heimnetz>`: das Netz des Servers wie in docs/SERVER-SETUP.md Schritt 7 (z. B. `172.16.0.0/16`).
- `<router>`: Adresse des Routers (`ip route show default`, das Wort nach `via`).
- `<iphone>`: Adresse des iPhones (Geräteliste in der Router-Oberfläche).

## Was erlaubt bleibt

| Verbindung | Warum |
|---|---|
| Router, Port 53 (DNS) | Namensauflösung |
| UDP Port 67 an alle (DHCP) | Adresse beim Router erneuern |
| mDNS (`224.0.0.251`, UDP 5353, Antworten im Heimnetz) | `netmuxd` findet das iPhone |
| iPhone, TCP 62078 und Dienstports | WLAN-Erneuerung der App |
| Antworten auf eingehende Verbindungen (SSH aus dem Heimnetz) | zustandsbehaftet, nichts zu tun |
| Tailscale (`tailscale0`, Internet) | liegt nicht im Heimnetz, bleibt offen |
| Internet | alle Adressen außerhalb von `<heimnetz>` |

Alles andere im Heimnetz (Router-Weboberfläche, NAS, Drucker, andere Geräte) wird abgewiesen.

## Teil 1: Server selbst (ufw, ausgehend)

**Vorher:** Die Tailscale-Verbindung bzw. eine zweite SSH-Sitzung als Rettungsweg bereithalten.

Die Reihenfolge ist wichtig: ufw wertet Regeln in der Reihenfolge des Anlegens aus, deshalb **zuerst die Ausnahmen, zuletzt die Sperre**.

```bash
# DNS beim Router
sudo ufw allow out to <router> port 53 comment 'vanta: DNS'
# DHCP (Erneuerung beim Router und Broadcast)
sudo ufw allow out proto udp to any port 67 comment 'vanta: DHCP'
# mDNS: iPhone finden
sudo ufw allow out proto udp to 224.0.0.251 port 5353 comment 'vanta: mDNS'
sudo ufw allow out proto udp to <heimnetz> port 5353 comment 'vanta: mDNS Antwort'
```

Dann das iPhone für die WLAN-Erneuerung freigeben, Variante A oder B.

**Variante A (empfohlen): feste Adresse für das iPhone.** Im Router dem iPhone eine feste Adresse geben (Adressreservierung). Auf dem iPhone unter Einstellungen, WLAN, dieses Netz, "Private WLAN-Adresse" auf "Fest" stellen, sonst ändert sich die Hardwareadresse und damit die Reservierung. Dann nur dieses eine Gerät freigeben:

```bash
sudo ufw allow out proto tcp to <iphone> comment 'vanta: iPhone WLAN-Erneuerung'
```

Das iPhone öffnet für die Installation neben Port 62078 weitere Dienstports, deren Nummern wechseln. Deshalb gilt die Freigabe für alle TCP-Ports **dieses einen Geräts**.

**Variante B: keine feste Adresse.** Dann nur den Lockdown-Port und den hohen Portbereich im Heimnetz freigeben. Das ist grober: Jedes Gerät im Heimnetz mit offenen Ports über 49152 wäre vom Server erreichbar. Nur nehmen, wenn Variante A nicht geht.

```bash
sudo ufw allow out proto tcp to <heimnetz> port 62078 comment 'vanta: iPhone lockdown'
sudo ufw allow out proto tcp to <heimnetz> port 49152:65535 comment 'vanta: iPhone Dienstports'
```

Zuletzt die Sperre:

```bash
sudo ufw reject out to <heimnetz> comment 'vanta: kein Zugriff ins Heimnetz'
sudo ufw status numbered
```

`reject` statt `deny`, damit gesperrte Verbindungen sofort scheitern und nicht lange hängen.

Hinweise:

- **Tailscale:** Verkehr über `tailscale0` und zu den Tailscale-Adressen (`100.64.0.0/10`) liegt nicht in `<heimnetz>` und bleibt offen, ebenso die Verbindung des Dienstes zum Internet. Liegt ein anderes Gerät des Tailnets im selben Heimnetz, läuft die Verbindung dorthin über das Relay (DERP) statt direkt. Das ist langsamer, funktioniert aber. Wer die direkte Verbindung will, gibt vor der Sperre UDP 41641 zu diesem einen Gerät frei: `sudo ufw allow out proto udp to <geraet> port 41641`.
- **Eingehendes SSH aus dem Heimnetz** bleibt nutzbar: Antworten auf bestehende Verbindungen sind automatisch erlaubt.
- **Zeit (NTP)** und Paketquellen laufen übers Internet. Ist der Router als NTP-Server eingetragen, vor der Sperre zusätzlich `sudo ufw allow out proto udp to <router> port 123` anlegen.
- **IPv6:** Hat das Heimnetz IPv6, gilt diese Sperre nur für IPv4. Entweder IPv6 für den Server im Router abschalten oder die Sperre auch für das IPv6-Präfix des Heimnetzes eintragen (`sudo ufw reject out to <praefix>/64`, vorher die gleichen Ausnahmen).
- Mit `sudo ufw delete <nummer>` (Nummer aus `ufw status numbered`) lässt sich jede Regel wieder entfernen.

## Teil 2: Docker-Container (DOCKER-USER)

Verkehr aus Containern läuft durch die Weiterleitung (`FORWARD`) und nicht durch die ausgehenden Regeln von ufw. Ohne diesen Teil könnte ein übernommener Container das Heimnetz trotz Teil 1 erreichen. Docker bietet dafür die Kette `DOCKER-USER`, die vor Dockers eigenen Regeln greift.

Dockers Netze liegen nach docs/SERVER-SETUP.md (Schritt 9) auf `10.210.0.0/16` und `10.211.0.0/24`. Weichen die Bereiche in `/etc/docker/daemon.json` ab, hier anpassen.

Zuerst eine Sicherungskopie, dann einen eigenen Block an das Ende von `/etc/ufw/after.rules` anhängen (nach dem letzten `COMMIT`). **`<router>` und `<heimnetz>` vorher durch die echten Werte ersetzen**, die Datei wird sonst von ufw abgelehnt:

```bash
sudo cp /etc/ufw/after.rules /etc/ufw/after.rules.vanta-backup
sudo tee -a /etc/ufw/after.rules >/dev/null <<'EOF'

# VANTA: Container duerfen nicht ins Heimnetz (docs/NETZ.md)
*filter
:DOCKER-USER - [0:0]
# DNS beim Router (Dockers eingebauter Namensdienst fragt aus dem Container heraus)
-A DOCKER-USER -s 10.210.0.0/16 -d <router> -p udp --dport 53 -j RETURN
-A DOCKER-USER -s 10.210.0.0/16 -d <router> -p tcp --dport 53 -j RETURN
-A DOCKER-USER -s 10.211.0.0/24 -d <router> -p udp --dport 53 -j RETURN
-A DOCKER-USER -s 10.211.0.0/24 -d <router> -p tcp --dport 53 -j RETURN
# alles andere ins Heimnetz sperren
-A DOCKER-USER -s 10.210.0.0/16 -d <heimnetz> -j REJECT
-A DOCKER-USER -s 10.211.0.0/24 -d <heimnetz> -j REJECT
-A DOCKER-USER -j RETURN
COMMIT
EOF
```

Danach laden und prüfen:

```bash
sudo ufw reload
sudo iptables -S DOCKER-USER
```

Die Ausgabe muss die REJECT-Zeilen zeigen. Fehlt die Kette oder meldet `ufw reload` einen Fehler: Sicherungskopie zurückspielen (`sudo cp /etc/ufw/after.rules.vanta-backup /etc/ufw/after.rules && sudo ufw reload`) und im Issue nachfragen (mit `vanta-diagnose` und der Ausgabe von `sudo iptables -S DOCKER-USER`).

Nach einem Neustart des Servers einmal `vanta-netcheck` ausführen, um zu sehen, dass die Regeln auch nach dem Start greifen.

## Teil 3: Eigenes Netz im Router (VLAN), optional

Die Server-Firewall schützt nur, solange niemand sie auf dem Server ändern kann. Wer den Server übernimmt und root erlangt, kann `ufw` abschalten. Ein eigenes Netz im Router ist deshalb die stärkere Sperre, weil sie außerhalb des Servers liegt.

Ziel: Der Server hängt in einem eigenen Netz (eigenes VLAN oder Gastnetz), das nur das Internet erreicht und nur diese Verbindungen ins Heimnetz hat:

- Heimnetz zum Server: SSH (Port 22).
- Server zum iPhone: TCP 62078 und die Dienstports sowie mDNS (UDP 5353) für die WLAN-Erneuerung. mDNS überquert Netzgrenzen nur, wenn der Router mDNS weiterleitet (Bonjour-Weiterleitung bzw. mDNS-Repeater). Ohne diese Funktion die Erneuerung per USB-Kabel nutzen (docs/APP-PER-USB.md).
- Sonst nichts vom Server ins Heimnetz.

Die genauen Schritte hängen vom Router ab. Welcher Router im Einsatz ist, ist noch offen, deshalb gibt es hier keine Schritt-für-Schritt-Anleitung. Sobald das Modell feststeht, wird dieser Abschnitt ergänzt. Allgemein:

1. Gastnetz bzw. VLAN anlegen, Verbindung der Geräte untereinander für dieses Netz **aus**.
2. Den Server in dieses Netz umstecken bzw. zuweisen. Seine Adresse ändert sich: `<heimnetz>` in den Regeln aus Teil 1 und 2 und in der SSH-Regel aus docs/SERVER-SETUP.md anpassen. Die Serveradresse in der App bleibt über Tailscale gleich.
3. Die Freigaben (Heimnetz zum Server per SSH, Server zum iPhone) im Router als Ausnahmen eintragen.
4. `vanta-netcheck` aus dem neuen Netz ausführen (siehe unten).

## Prüfen mit vanta-netcheck

Einmal einrichten:

```bash
sudo ln -sf /srv/vanta/deploy/vanta-netcheck.sh /usr/local/bin/vanta-netcheck
```

Aufruf:

```bash
vanta-netcheck                  # Router und bekannte Nachbargeräte
vanta-netcheck 172.16.0.20      # zusätzlich ein bestimmtes Gerät (NAS, Drucker, ...)
```

Das Skript öffnet nur einfache TCP-Verbindungen (ohne Daten zu senden) zu gängigen Ports von Router, bekannten Nachbargeräten und angegebenen Geräten, **einmal vom Server selbst und einmal aus einem Container**. Es ändert nichts. Erwartet wird:

```
### Host (Server selbst)
  erlaubt:     <router>:53
### Container (Docker-Netz, Weg über DOCKER-USER)
  nichts erreichbar            (oder nur <router>:53)
Ergebnis: OK, nichts Unerwartetes erreichbar.
```

Jede Zeile mit `ERREICHBAR` ist eine Lücke in den Regeln, der Ausgang ist dann 1. Mit Variante A zusätzlich das iPhone prüfen und seinen Port als erlaubt melden:

```bash
VANTA_NETCHECK_ALLOW="<router>:53 <iphone>:62078" vanta-netcheck <iphone>
```

Zur Gegenprobe zeigt das Skript ohne Regeln dieselben Geräte als erreichbar, vor allem die Router-Weboberfläche (Port 80 und 443). Mit den Regeln müssen diese Zeilen verschwunden sein. Weitere Einstellungen (`VANTA_HOME_NET`, `VANTA_NETCHECK_PORTS`) stehen im Kopf des Skripts.

Grenze: Geprüft werden nur der Router, bekannte Nachbargeräte und angegebene Geräte, nicht jede Adresse des Netzes. Wichtige Geräte (NAS) deshalb als Argument angeben.

Anschließend die WLAN-Erneuerung testen, damit die Ausnahmen wirklich greifen:

```bash
USBMUXD_SOCKET_ADDRESS=127.0.0.1:27015 xtool devices     # "... [network]: <udid>"
sudo systemctl start vanta-app-refresh@<benutzer>.service
journalctl -u vanta-app-refresh@<benutzer>.service -n 30 --no-pager
```

## Fehlersuche

| Symptom | Ursache und Abhilfe |
|---|---|
| Namen lassen sich nicht auflösen | DNS-Regel fehlt oder `<router>` falsch. `resolvectl status` zeigt den DNS-Server; steht dort nicht der Router, diese Adresse statt `<router>` freigeben |
| Kein Internet in Containern | Router-DNS in `DOCKER-USER` fehlt oder zeigt die falsche Adresse |
| `xtool devices` zeigt kein `[network]` | mDNS-Regeln prüfen (`sudo ufw status`), iPhone entsperrt und im WLAN, Variante A bzw. B prüfen |
| Installation bricht nach dem Finden ab | Dienstports gesperrt: Variante A (ganzes Gerät) nutzen |
| iPhone hat eine neue Adresse | Variante A: Adressreservierung im Router prüfen, Regel mit `ufw delete` entfernen und neu anlegen |
