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

/// A line shaped like "name, number, unit" without a known parameter. The user adopts it
/// (own name), assigns it to a known parameter or discards it. Nothing is dropped silently.
struct LabUnrecognized: Decodable, Identifiable {
    /// The line as read, for comparison with the report.
    let text: String
    let label: String
    let value: Double
    let unit: String
    let referenceLow: Double?
    let referenceHigh: Double?
    /// The value was written with < or >.
    let qualifier: Bool
    let page: Int
    /// Key under which the value is stored if adopted with an own name.
    let suggestedKey: String
    var id: String { "\(page)-\(text)" }
}

/// What happened to one page: which way was used and how many lines became values.
struct LabProposedPage: Decodable, Identifiable {
    let number: Int
    /// "text_layer" or "ocr"
    let method: String
    let lines: Int
    let recognized: Int
    let unrecognized: Int
    /// A scan app picture with a text layer: both ways were tried, the better one was taken.
    let scanApp: Bool
    var id: Int { number }
}

struct LabProposal: Decodable {
    /// "text_layer", "ocr", "mixed" or "none"
    let method: String
    let collectedOn: String?
    let values: [LabProposedValue]
    let unrecognized: [LabUnrecognized]
    let pages: [LabProposedPage]
    /// Pages of the document (can be more than were read).
    let pagesTotal: Int
    /// Some values did not fit the limits: enter them by hand.
    let truncated: Bool

    private enum CodingKeys: String, CodingKey {
        case method, collectedOn, values, unrecognized, pages, pagesTotal, truncated
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        method = try c.decode(String.self, forKey: .method)
        collectedOn = try c.decodeIfPresent(String.self, forKey: .collectedOn)
        values = try c.decode([LabProposedValue].self, forKey: .values)
        unrecognized = try c.decodeIfPresent([LabUnrecognized].self, forKey: .unrecognized) ?? []
        pages = try c.decodeIfPresent([LabProposedPage].self, forKey: .pages) ?? []
        pagesTotal = try c.decodeIfPresent(Int.self, forKey: .pagesTotal) ?? 0
        truncated = try c.decodeIfPresent(Bool.self, forKey: .truncated) ?? false
    }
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
    /// Area ("Blutbild", "Leber und Pankreas", ...); empty for own parameters.
    let group: String?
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

    /// Sends the document: a PDF, or one or several photos of its pages (in page order, the
    /// server reads them as one document). The ID comes from the app, so repeating the call
    /// changes nothing.
    func uploadLabDocument(id: UUID, pages: [Data], contentType: String) async throws -> LabDocumentState {
        guard let first = pages.first else { throw URLError(.zeroByteResource) }
        var object: [String: Any] = [
            "id": id.uuidString.lowercased(),
            "content_type": contentType,
            "data": first.base64EncodedString(),
        ]
        if pages.count > 1 {
            object["more_pages"] = pages.dropFirst().map { $0.base64EncodedString() }
        }
        let body = try JSONSerialization.data(withJSONObject: object)
        let response = try await signedRequest(method: "POST", path: "/v1/lab/documents", body: body)
        return try labDecoder.decode(LabDocumentState.self, from: response)
    }

    func labDocument(id: UUID) async throws -> LabDocumentState {
        let response = try await signedRequest(
            method: "GET", path: "/v1/lab/documents/\(id.uuidString.lowercased())")
        return try labDecoder.decode(LabDocumentState.self, from: response)
    }

    /// `remember`: spellings the user assigned (text and parameter), applied to later reports.
    func confirmLab(
        documentID: UUID, collectedOn: String, values: [[String: Any]], remember: [[String: Any]]
    ) async throws {
        let body = try JSONSerialization.data(withJSONObject: [
            "document_id": documentID.uuidString.lowercased(),
            "collected_on": collectedOn,
            "values": values,
            "remember": remember,
        ] as [String: Any])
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
    /// The server accepts JPEG and PNG, in total up to 8 MiB per document. Photos (often HEIC)
    /// are converted and, if needed, reduced until they fit. With several photos each one
    /// gets its share of the total, see `perPhotoLimit`.
    static let totalLimit = 7 * 1024 * 1024

    static func perPhotoLimit(count: Int) -> Int { totalLimit / max(count, 1) }

    static func jpegData(from data: Data, limit: Int = totalLimit) -> Data? {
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
