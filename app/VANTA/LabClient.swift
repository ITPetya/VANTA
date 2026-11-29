import Foundation
import UIKit

// Lab reports (docs/LABOR.md). Level 3: documents only go to the own VANTA server, which
// reads them locally. Values are stored only after the user confirmed them here.

struct LabProposedValue: Decodable, Identifiable {
    let parameter: String
    let label: String
    let value: Double
    let unit: String
    let referenceLow: Double?
    let referenceHigh: Double?
    /// The recognition is not sure about this value.
    let uncertain: Bool
    let note: String?
    var id: String { parameter }
}

struct LabProposal: Decodable {
    let method: String
    let collectedOn: String?
    let values: [LabProposedValue]
}

struct LabDocumentState: Decodable {
    let id: String
    /// pending, parsed, unreadable, failed or confirmed
    let status: String
    let proposal: LabProposal?
}

struct LabParameter: Decodable, Identifiable, Hashable {
    let parameter: String
    let label: String
    let unit: String
    var id: String { parameter }
}

struct LabResult: Decodable, Identifiable {
    let documentId: String
    let parameter: String
    let label: String
    let value: Double
    let unit: String
    let referenceLow: Double?
    let referenceHigh: Double?
    /// Day of the sample as JJJJ-MM-TT.
    let collectedOn: String
    /// "below" or "above": only the position relative to the reference range of the report.
    let flag: String?
    var id: String { "\(documentId)-\(parameter)" }
}

private struct LabParametersResponse: Decodable { let parameters: [LabParameter] }
private struct LabResultsResponse: Decodable { let results: [LabResult] }

extension ServerClient {
    private var labDecoder: JSONDecoder {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return decoder
    }

    /// Sends the document. The ID comes from the app, so repeating the call changes nothing.
    func uploadLabDocument(id: UUID, data: Data, contentType: String) async throws -> LabDocumentState {
        let body = try JSONSerialization.data(withJSONObject: [
            "id": id.uuidString.lowercased(),
            "content_type": contentType,
            "data": data.base64EncodedString(),
        ])
        let response = try await signedRequest(method: "POST", path: "/v1/lab/documents", body: body)
        return try labDecoder.decode(LabDocumentState.self, from: response)
    }

    func labDocument(id: UUID) async throws -> LabDocumentState {
        let response = try await signedRequest(
            method: "GET", path: "/v1/lab/documents/\(id.uuidString.lowercased())")
        return try labDecoder.decode(LabDocumentState.self, from: response)
    }

    func confirmLab(documentID: UUID, collectedOn: String, values: [[String: Any]]) async throws {
        let body = try JSONSerialization.data(withJSONObject: [
            "document_id": documentID.uuidString.lowercased(),
            "collected_on": collectedOn,
            "values": values,
        ])
        _ = try await signedRequest(method: "POST", path: "/v1/lab/results", body: body)
    }

    func labResults() async throws -> [LabResult] {
        let response = try await signedRequest(method: "GET", path: "/v1/lab/results")
        return try labDecoder.decode(LabResultsResponse.self, from: response).results
    }

    func labParameters() async throws -> [LabParameter] {
        let response = try await signedRequest(method: "GET", path: "/v1/lab/parameters")
        return try labDecoder.decode(LabParametersResponse.self, from: response).parameters
    }
}

enum LabImage {
    /// The server accepts JPEG and PNG up to 8 MiB. Photos (often HEIC) are converted and,
    /// if needed, reduced until they fit.
    static func jpegData(from data: Data, limit: Int = 7 * 1024 * 1024) -> Data? {
        guard var image = UIImage(data: data) else { return nil }
        for _ in 0..<6 {
            for quality in [0.9, 0.75, 0.6] {
                if let jpeg = image.jpegData(compressionQuality: quality), jpeg.count <= limit {
                    return jpeg
                }
            }
            let size = CGSize(width: image.size.width * 0.75, height: image.size.height * 0.75)
            let renderer = UIGraphicsImageRenderer(size: size)
            image = renderer.image { _ in image.draw(in: CGRect(origin: .zero, size: size)) }
        }
        return nil
    }
}
