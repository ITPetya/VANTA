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

/// A line shaped like "name, number, unit" that matches no known parameter. The user adopts,
/// assigns or discards it: nothing is dropped silently.
struct LabUnrecognizedValue: Decodable, Identifiable {
    let label: String
    let value: Double
    let unit: String
    let referenceLow: Double?
    let referenceHigh: Double?
    /// The line as read, to compare with the report.
    let rawText: String
    let page: Int
    var id: String { "\(page)-\(rawText)" }
}

/// How one page was read (transparency).
struct LabPageInfo: Decodable, Identifiable {
    let page: Int
    /// text_layer or ocr
    let method: String
    /// Scan app PDF (full-page picture with text layer): both ways were tried.
    let scanApp: Bool
    let recognized: Int
    let unrecognized: Int
    let otherRecognized: Int?
    var id: Int { page }
}

struct LabProposal: Decodable {
    /// text_layer, ocr, mixed or none
    let method: String
    let collectedOn: String?
    let values: [LabProposedValue]
    let unrecognized: [LabUnrecognizedValue]?
    let pages: [LabPageInfo]?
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
    /// Further photos of the same report go as `morePages` (page 2, 3, ...), photos only.
    func uploadLabDocument(
        id: UUID, data: Data, contentType: String, morePages: [Data] = []
    ) async throws -> LabDocumentState {
        var object: [String: Any] = [
            "id": id.uuidString.lowercased(),
            "content_type": contentType,
            "data": data.base64EncodedString(),
        ]
        if !morePages.isEmpty {
            object["more_pages"] = morePages.map {
                ["content_type": "image/jpeg", "data": $0.base64EncodedString()]
            }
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
    /// Server limits: all pages together at most 8 MiB, at most 30 pages.
    static let maxPages = 30
    static let totalLimit = 7 * 1024 * 1024
    /// Long edge in pixels: enough for OCR of printed text, far smaller than a camera original.
    static let maxEdge: CGFloat = 2400

    /// Converts a photo (often HEIC) to JPEG with a limited size, and reduces it further
    /// until it fits into `limit` bytes.
    static func jpegData(from data: Data, limit: Int = totalLimit) -> Data? {
        guard var image = UIImage(data: data) else { return nil }
        image = scaled(image, maxEdge: maxEdge)
        for _ in 0..<6 {
            for quality in [0.8, 0.65, 0.5] {
                if let jpeg = image.jpegData(compressionQuality: quality), jpeg.count <= limit {
                    return jpeg
                }
            }
            image = scaled(image, factor: 0.75)
        }
        return nil
    }

    /// Several photos for one document: every page gets an equal share of the total budget.
    /// Returns nil if a page cannot be read or no size fits.
    static func jpegPages(from photos: [Data]) -> [Data]? {
        guard !photos.isEmpty, photos.count <= maxPages else { return nil }
        let share = totalLimit / photos.count
        var pages: [Data] = []
        for photo in photos {
            guard let jpeg = jpegData(from: photo, limit: share) else { return nil }
            pages.append(jpeg)
        }
        return pages
    }

    private static func scaled(_ image: UIImage, maxEdge: CGFloat) -> UIImage {
        let longest = max(image.size.width, image.size.height) * image.scale
        return longest > maxEdge ? scaled(image, factor: maxEdge / longest) : image
    }

    private static func scaled(_ image: UIImage, factor: CGFloat) -> UIImage {
        // Target size in pixels (image.size is in points).
        let size = CGSize(
            width: (image.size.width * image.scale * factor).rounded(),
            height: (image.size.height * image.scale * factor).rounded())
        let format = UIGraphicsImageRendererFormat.default()
        format.scale = 1  // pixels, not points
        return UIGraphicsImageRenderer(size: size, format: format).image { _ in
            image.draw(in: CGRect(origin: .zero, size: size))
        }
    }
}
