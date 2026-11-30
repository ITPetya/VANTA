# Fehler melden und beheben lassen

1. **Diagnose auf dem Server:**
   ```bash
   vanta-diagnose          # alle Dienste
   vanta-diagnose mail     # nur ein Dienst
   less /tmp/vanta-diagnose.txt
   ```
   Das Skript sammelt Zustand der Dienste, Datenbank-Version, letzte Erfolge und Fehler aller Quellen und die Warnungen und Fehler der letzten Stunde aus den Logs. Mailadressen, Tokens, Passwort-Angaben, Tailnet-Namen und Adressen im Heimnetz werden ersetzt. **Trotzdem lesen**, bevor es ins Issue kommt: Das Repository ist öffentlich.

   Einmalig einrichten:
   ```bash
   sudo ln -sf /srv/vanta/deploy/vanta-diagnose.sh /usr/local/bin/vanta-diagnose
   ```

2. **Issue anlegen:** New issue > "Fehler melden", Felder ausfüllen, Diagnose einfügen. Ein Bildschirmfoto der App hilft, wenn nichts Persönliches darauf ist.

3. **Bearbeitung starten:** Kommentar `@claude bitte analysieren und beheben`.

4. **Ergebnis:** Claude nennt zuerst die vermutete Ursache.
   - Einrichtungsproblem: Claude schreibt eine Anleitung mit Befehlen, es entsteht kein Pull Request.
   - Code-Fehler: Pull Request mit Test. Nach dem Merge die Schritte aus dem Kommentar ausführen (meist Server aktualisieren und bei App-Änderungen `vanta-app-update`).
   - Rückfrage: die gewünschte Ausgabe ins Issue kopieren und erneut `@claude` erwähnen.

Grenze: Claude sieht weder Server noch App. Je genauer Beschreibung und Diagnose, desto besser das Ergebnis. Bei Problemen, die nach einem Fix weiter bestehen, im selben Issue weiterschreiben.
