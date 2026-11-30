import SwiftUI

/// "Werte und Trends": the health values the app reads (permission, latest values).
struct HealthOverviewView: View {
    @ObservedObject var health: HealthKitManager

    var body: some View {
        List {
            HealthSection(manager: health)
        }
        .navigationTitle("Werte und Trends")
    }
}
