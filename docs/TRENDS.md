# Trendlogik: Normalwert und Abweichung

Der Server erkennt aus den vorhandenen Messwerten, wenn ein Wert deutlich vom persönlichen Normalwert abweicht oder sich über mehrere Tage in eine ungünstige Richtung bewegt. Es ist reine Statistik, kein Sprachmodell. Gesundheitsdaten (Stufe 3) verlassen den Server nicht.

## Reihen

Pro Messart **und Herkunft** (`origin`) entsteht eine Tagesreihe. Reihen verschiedener Herkunft werden nie gemischt. Apple-HRV (SDNN, Reihe `hrv`) und WHOOP-HRV (RMSSD, Reihe `hrv_rmssd`) sind getrennt, ebenso Apple-Geräte untereinander.

| Reihe | Apple Health (jede Herkunft einzeln) | WHOOP (Herkunft `whoop`) | Ungünstig |
|---|---|---|---|
| `sleep_total` Schlafdauer | `daily_sleep_duration`, sonst Summe der Schlafphasen | Summe aus leicht, tief und REM | kürzer |
| `sleep_deep` Tiefschlaf | Phase `sleep_deep` | Phase `sleep_deep` | kürzer |
| `resting_heart_rate` Ruhepuls | `daily_resting_heart_rate`, sonst `resting_heart_rate` | `resting_heart_rate` | höher |
| `hrv` bzw. `hrv_rmssd` | `daily_hrv`, sonst `hrv` | `hrv_rmssd` | niedriger |
| `recovery_score` Recovery | | `recovery_score` | niedriger |
| `day_strain` Strain | | `day_strain` | höher |
| `respiratory_rate` Atemfrequenz | `daily_respiratory_rate`, sonst `respiratory_rate` | `respiratory_rate` | beide Richtungen |
| `body_mass` Gewicht | `daily_body_mass`, sonst `body_mass` | `body_mass` | beide Richtungen |

Die Reihen stehen in `server/processing/trends.py` (`SERIES`). Pro Tag gilt die erste Variante, die Werte hat, damit nichts doppelt gezählt wird. Tage sind Kalendertage in `VANTA_TIMEZONE`, importierte Tageswerte (`daily_...`) gelten für ihren Tag. Schlafphasen zählen zum Tag des Aufwachens (Beginn plus 12 Stunden), ein Mittagsschlaf kann dadurch dem Folgetag zugeordnet werden. Stress und Schlaf des Issues sind über HRV, Recovery, Strain, Ruhepuls und Schlafreihen abgedeckt, einen eigenen Stresswert liefert keine Quelle.

### Doppelte und ungeeignete Reihen

Die Rohdaten bleiben unverändert gespeichert. Nur die Auswertung überspringt Reihen, damit dieselbe Abweichung nicht zweimal gemeldet wird. `trends_cli explain` zeigt sie mit dem Grund ("übersprungen: ...").

- **Herkunft `unknown`:** Wird nur ausgewertet, wenn es für die Reihe keine andere Herkunft gibt. Hintergrund: Ältere App-Versionen haben Tageswerte ohne Quelle hochgeladen. Einmalig bereinigen mit `python -m server.processing.trends_cli cleanup` (zuerst mit `--dry-run` zählen). Gelöscht werden nur `unknown`-Zeilen, zu denen es für denselben Nutzer, dieselbe Messart und denselben Zeitpunkt eine Zeile mit bekannter Herkunft gibt. Was nur als `unknown` existiert, bleibt. Wiederholen ändert nichts, die Rohdaten (`raw_items`) bleiben.
- **WHOOP doppelt:** Die WHOOP-App schreibt Schlaf, Ruhepuls und Atemfrequenz auch in Apple Health. Diese Herkunft (Name aus `TREND_WHOOP_HEALTHKIT_ORIGIN`, ohne Groß- und Kleinschreibung) wird für alle Messarten übersprungen, die die WHOOP-API ebenfalls liefert (Herkunft `whoop`). Andere Messarten dieser Herkunft, etwa Apple-HRV (SDNN), bleiben.
- **WHOOP-Gewicht:** `body_mass` mit Herkunft `whoop` ist die Profilangabe aus dem WHOOP-Konto, keine Wägung, und wird nicht ausgewertet.
- **Laufender WHOOP-Zyklus:** Der Strain eines noch nicht abgeschlossenen Zyklus (ohne Ende) wird nicht zu Messwerten verarbeitet. Erst die abgeschlossene Fassung des Zyklus liefert den Tageswert.

## Persönlicher Normalwert

Median und MAD (mittlere absolute Abweichung vom Median) der Tageswerte in den `TREND_WINDOW_DAYS` Tagen vor dem neuesten Tag (Fenster, Mindesttage und Höchstalter können pro Reihe abweichen, siehe unten). Beides ist robust gegen einzelne Ausreißer. Der robuste z-Wert ist `(Wert - Median) / max(1,4826 * MAD, Mindestbreite)`. Die Mindestbreite pro Reihe (z. B. 1 Schlag, 3 ms, 30 Minuten Schlaf) verhindert, dass eine sehr gleichmäßige Reihe kleine Änderungen zu riesigen z-Werten macht.

**Keine Aussage** gibt es, wenn im Fenster weniger als `TREND_MIN_DAYS` Tage Werte haben, oder wenn der neueste Wert älter als `TREND_MAX_AGE_DAYS` Tage ist (Ehrlichkeit vor Vollständigkeit: aus Lücken wird nichts abgeleitet).

## Erkennung

Es zählt nur die ungünstige Richtung der Reihe (Ruhepuls hoch, HRV runter, Schlaf kürzer). Bei Atemfrequenz und Gewicht zählen beide Richtungen.

| Art (`kind`) | Regel | Schweregrad |
|---|---|---|
| `spike` | neuester Tag mit z-Wert über `TREND_SPIKE_Z` | 2, ab dem 1,5-fachen der Schwelle 3 |
| `streak` | mindestens `TREND_STREAK_DAYS` Tage in Folge (ohne Lücke) auf derselben Seite jenseits von `TREND_STREAK_Z` | 1, bei mittlerem z-Wert ab 2 gleich 2 |
| `trend` | Theil-Sen-Steigung über `TREND_SLOPE_DAYS` Tage, Änderung insgesamt mindestens `TREND_SLOPE_Z` in z-Einheiten (mindestens 70 Prozent der Tage mit Werten) | 1, ab dem Doppelten der Schwelle 2 |

Greift `streak`, wird `trend` für dieselbe Reihe nicht zusätzlich gemeldet. Schweregrad 1 ist ein Hinweis, 2 deutlich, 3 stark.

## Startwerte und Anpassung

Alle Werte stehen in `.env` (Vorlage `.env.example`) und werden nach einem Neustart der Dienste `api`, `api_public`, `whoop` und `trends` wirksam.

| Einstellung | Start | Bereich | Bedeutung |
|---|---|---|---|
| `TREND_WINDOW_DAYS` | 28 | 14 bis 90 | Fenster des Normalwerts |
| `TREND_MIN_DAYS` | 14 | 7 bis Fenster | Mindestanzahl Tage, sonst keine Aussage |
| `TREND_SPIKE_Z` | 3,0 | 1,5 bis 10 | Schwelle einzelne Abweichung |
| `TREND_STREAK_DAYS` | 3 | 2 bis 14 | Tage in Folge |
| `TREND_STREAK_Z` | 1,0 | 0,5 bis 5 | Schwelle pro Tag der Folge |
| `TREND_SLOPE_DAYS` | 10 | 7 bis 14 | Zeitraum der Steigung |
| `TREND_SLOPE_Z` | 1,5 | 0,5 bis 10 | Schwelle der Änderung |
| `TREND_REPEAT_DAYS` | 7 | 1 bis 30 | gleiche Art und Reihe nicht öfter melden |
| `TREND_MAX_AGE_DAYS` | 2 | 1 bis 7 | Höchstalter des neuesten Werts |
| `TREND_INTERVAL_SECONDS` | 3600 | 300 bis 3600 | Abstand der zeitgesteuerten Läufe |

### Grenzen pro Reihe

Die globalen Werte `TREND_WINDOW_DAYS`, `TREND_MIN_DAYS` und `TREND_MAX_AGE_DAYS` gelten für jede Reihe, die nichts Eigenes festlegt. Werte, die nicht täglich entstehen, haben eigene Grenzen in `SERIES` (`window_days`, `min_days`, `max_age_days`):

| Reihe | Fenster | Mindesttage | Höchstalter |
|---|---|---|---|
| Gewicht (Apple Health) | 60 Tage | 6 | 10 Tage |
| alle anderen | `TREND_WINDOW_DAYS` | `TREND_MIN_DAYS` | `TREND_MAX_AGE_DAYS` |

| Einstellung | Start | Bedeutung |
|---|---|---|
| `TREND_WHOOP_HEALTHKIT_ORIGIN` | `whoop` | Herkunftsname der WHOOP-App in Apple Health, wird übersprungen, wenn die WHOOP-API dieselbe Messart liefert |

Höhere Schwellen bedeuten weniger Meldungen. Ein sehr starker, anhaltender Anstieg wird als `streak` gemeldet. Soll stattdessen der langsame `trend` auffallen, `TREND_STREAK_Z` anheben.

## Ablauf

1. **Nach neuen Werten:** Wurden bei einem Upload oder einem WHOOP-Abruf Messwerte verarbeitet, läuft die Erkennung direkt danach.
2. **Zeitgesteuert:** Der Compose-Dienst `trends` (`python -m server.processing.trends_cli run`) läuft alle `TREND_INTERVAL_SECONDS`. Er hat keinen Port. Ein einzelner Lauf von Hand: `python -m server.processing.trends_cli once`. Was die Trendlogik pro Reihe sieht (Tage, Normalwert, letzter Wert, Abweichung, Grund, falls nicht ausgewertet): `python -m server.processing.trends_cli explain`. Die Ausgabe enthält Gesundheitswerte im Klartext und bleibt auf der Konsole des Servers.
3. Neue Erkenntnisse landen in der Tabelle `insights`: Nutzer-ID, Art, Reihe, Herkunft, Zeitraum, Schweregrad, Status (`new`, `seen`) und der Inhalt mit der deutschen Begründung samt Zahlen, **verschlüsselt** wie andere Stufe-3-Daten. Art, Reihe und Herkunft stehen unverschlüsselt, damit gefiltert werden kann.
4. **Idempotent:** Pro Nutzer, Art, Reihe, Herkunft und Zeitraum gibt es nur eine Zeile (eindeutiger Schlüssel). Dieselbe Art für dieselbe Reihe wird außerdem `TREND_REPEAT_DAYS` Tage lang nicht erneut angelegt, auch wenn sich der Zeitraum um einen Tag verschiebt. Ein wiederholter Lauf ändert nichts. Nachteil: eine Verschlimmerung innerhalb dieser Tage erzeugt keine zweite Meldung.
5. Jeder Lauf meldet die Quelle `trends` an die Selbstüberwachung (stündlich erwartet), ein Fehler wird mit dem Fehlertyp vermerkt.

## Schnittstelle

`GET /v1/insights` und `POST /v1/insights/seen`, beide signiert, siehe docs/SIGNATUR.md.

Beispiel einer Begründung: "Ruhepuls seit 3 Tagen im Mittel 6 Schläge über deinem Normalwert von 52 Schlägen pro Minute."

Anzeige und Benachrichtigung in der App, Lernen aus Feedback und Verknüpfung mit anderen Quellen sind nicht Teil dieser Logik.
