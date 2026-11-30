import SwiftUI

/// Short explanations of the screens. Static text, no data.
struct HelpView: View {
    var body: some View {
        List {
            Section("Status") {
                Text("Die Kapsel oben rechts zeigt, ob alles läuft. Grün: alles in Ordnung. Orange: einzelne Dienste gestört (ein Segment pro Dienst). Rot: Server nicht erreichbar oder alle Dienste gestört. Antippen zeigt die Details.")
            }
            Section("Newsfeed") {
                Text("Die Startseite zeigt, was jetzt wichtig ist: Briefing, Erkenntnisse, Heute, Mails mit Handlung und Relevantes aus der Welt. Nach links wischen blendet eine Karte aus, Daumen hoch oder runter hilft VANTA beim Lernen, \"Warum sehe ich das?\" erklärt die Auswahl.")
            }
            Section("Menü") {
                Text("Das Menü oben links führt zu Gesundheit, Terminen, Nachrichten und den Quellen. Technische Werte wie ausstehende Uploads und die Serveradresse stehen unter Einstellungen.")
            }
            Section("Benachrichtigungen") {
                Text("Es gibt keinen Apple Push. Meldungen kommen nur, wenn iOS die App im Hintergrund aufweckt oder wenn du sie öffnest.")
            }
        }
        .navigationTitle("Hilfe")
    }
}
