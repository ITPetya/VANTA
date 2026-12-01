import CoreImage.CIFilterBuiltins
import SwiftUI

/// Setup data of `GET /v1/push` (docs/PUSH.md).
struct PushSetup: Decodable, Equatable {
    let configured: Bool
    let serverUrl: String
    let topic: String
    let token: String
}

struct PushTestResult: Decodable {
    let status: String
}

extension ServerClient {
    func fetchPushSetup() async throws -> PushSetup {
        let data = try await signedRequest(method: "GET", path: "/v1/push")
        return try Self.makeDecoder().decode(PushSetup.self, from: data)
    }

    func sendPushTest() async throws -> String {
        let data = try await signedRequest(method: "POST", path: "/v1/push/test")
        return try Self.makeDecoder().decode(PushTestResult.self, from: data).status
    }
}

@MainActor
final class PushManager: ObservableObject {
    @Published private(set) var setup: PushSetup?
    @Published private(set) var message: String?
    @Published private(set) var isBusy = false

    private let client = ServerClient()

    func refresh() async {
        guard client.isRegistered else {
            message = "Gerät ist noch nicht registriert."
            return
        }
        isBusy = true
        defer { isBusy = false }
        do {
            setup = try await client.fetchPushSetup()
            message = nil
        } catch {
            message = error.localizedDescription
        }
    }

    func test() async {
        isBusy = true
        defer { isBusy = false }
        do {
            switch try await client.sendPushTest() {
            case "sent": message = "Testmitteilung gesendet. Sie sollte gleich in der ntfy-App erscheinen."
            case "not_configured": message = "Push ist auf dem Server nicht eingerichtet."
            default: message = "ntfy hat die Testmitteilung nicht angenommen. Siehe docs/PUSH.md."
            }
        } catch {
            message = error.localizedDescription
        }
    }
}

/// Settings section for the push setup: address, topic, token (on request), QR code, test button.
struct PushSettingsSection: View {
    @StateObject private var manager = PushManager()
    @State private var showToken = false

    var body: some View {
        Section("Push (ntfy)") {
            if let setup = manager.setup, setup.configured {
                row("Server", setup.serverUrl)
                row("Topic", setup.topic)
                Toggle("Token anzeigen", isOn: $showToken)
                if showToken { row("Token", setup.token) }
                // Only server and topic go into the QR code, never the token.
                if let image = Self.qrCode(setup.serverUrl + "/" + setup.topic) {
                    Image(uiImage: image)
                        .interpolation(.none)
                        .resizable()
                        .scaledToFit()
                        .frame(width: 160, height: 160)
                        .frame(maxWidth: .infinity)
                        .accessibilityLabel("QR-Code mit Serveradresse und Topic")
                }
                Button("Testmitteilung senden") { Task { await manager.test() } }
                    .disabled(manager.isBusy)
            } else if manager.setup != nil {
                Text("Push ist auf dem Server nicht eingerichtet (docs/PUSH.md).")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
            if let url = URL(string: "https://apps.apple.com/app/ntfy/id1625396347") {
                Link("ntfy-App im App Store", destination: url)
            }
            if let message = manager.message {
                Text(message).font(.footnote).foregroundStyle(.secondary)
            }
            Text("Mitteilungen sind neutral (\"Neue wichtige Mail\"), Details stehen erst in VANTA.")
                .font(.footnote)
                .foregroundStyle(.secondary)
        }
        .task { await manager.refresh() }
    }

    private func row(_ title: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title).font(.caption).foregroundStyle(.secondary)
            Text(value).font(.footnote.monospaced()).textSelection(.enabled)
        }
    }

    private static func qrCode(_ text: String) -> UIImage? {
        let filter = CIFilter.qrCodeGenerator()
        filter.message = Data(text.utf8)
        guard let output = filter.outputImage?.transformed(by: CGAffineTransform(scaleX: 8, y: 8)),
              let cgImage = CIContext().createCGImage(output, from: output.extent)
        else { return nil }
        return UIImage(cgImage: cgImage)
    }
}
