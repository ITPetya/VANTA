# Kalender

Termine kommen aus dem Apple-Kalender auf dem iPhone in die App und von dort zum Server (Stufe 2). EventKit liefert alle Kalender des Geräts, auch geteilte aus Google und anderen Quellen. Auf dem Server sind dafür keine Zugänge nötig. Das Format der Schnittstelle steht in docs/SIGNATUR.md (Abschnitt Kalender).

## App

- Zugriff: Vollzugriff, nur lesend (`NSCalendarsFullAccessUsageDescription`, `requestFullAccessToEvents`). Die App schreibt nie in den Kalender. Dafür ist kein Entitlement des bezahlten Kontos nötig, nur der Hinweistext in der Info.plist (erzeugt aus `app/project.yml`). Die Abfrage erscheint beim ersten Antippen von "Kalenderzugriff erlauben" unter "Kalender" in der App.
- Fenster: 7 Tage zurück bis 60 Tage voraus, in der App einstellbar (1 bis 365 Tage).
- Upload: beim Öffnen der App, bei Kalenderänderungen (`EKEventStoreChanged`, gebündelt nach 5 Sekunden) und im Hintergrundlauf (`BGAppRefreshTask`, iOS entscheidet, wann er läuft). Der Zeitpunkt des letzten Uploads wird erst nach der Bestätigung durch den Server gespeichert. Es wird immer das ganze Fenster gesendet, ein fehlgeschlagener Upload verliert also nichts.
- Serien: jedes Vorkommen hat eine eigene ID (Termin-ID plus Beginn). Wird ein einzelnes Vorkommen verschoben, ändert sich seine ID: der Server sieht ein gelöschtes und ein neues Vorkommen.

## Server

- Rohdaten zuerst: die Momentaufnahme liegt verschlüsselt als Rohdatum, danach der Job `calendar.snapshot`.
- Tabellen (Migration 0014): `calendar_events` (Beginn, Ende und ganztägig lesbar, alles Persönliche verschlüsselt in `details`), `calendar_changes` (Änderungsprotokoll ohne Inhalt: neu, geändert, gelöscht, dringend), `calendar_state` (neueste verarbeitete Momentaufnahme).
- Löschung: ein Termin, der das Fenster der Momentaufnahme berührt und darin fehlt, gilt als gelöscht (`deleted_at`). Termine, die nur durch Zeitablauf aus dem Fenster wandern, bleiben unberührt.
- Dringend: neu, geändert oder gelöscht und der Termin beginnt innerhalb von 24 Stunden nach der Momentaufnahme oder läuft gerade (bei Verschiebungen zählt alte und neue Zeit).
- Die allererste Momentaufnahme füllt nur den Stand und schreibt kein Änderungsprotokoll.
- Wiederholung: dieselbe `snapshot_id` ändert nichts, dieselbe Termin-ID erzeugt nie einen zweiten Eintrag, ein Vergleich ohne Unterschied schreibt nichts.

## Für das Briefing

In `server/processing/calendar.py`:

- `events_for_period(session, encryptor, user_id=..., start=..., end=...)` liefert die Termine des Nutzers im Zeitraum (nicht gelöschte, abgesagte nur mit `include_canceled=True`), nach Beginn sortiert, entschlüsselt. Der Inhalt ist Stufe 2.
- `changes_since(session, user_id=..., since=..., urgent_only=False)` liefert das Änderungsprotokoll ohne Inhalt.
