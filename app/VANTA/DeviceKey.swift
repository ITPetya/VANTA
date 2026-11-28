import CryptoKit
import Foundation
import Security

/// P-256 key pair in the Secure Enclave. The private key never leaves the device;
/// only the public key is sent to the server (format: docs/SIGNATUR.md).
enum DeviceKey {
    enum KeyError: LocalizedError {
        case creation(String)
        case signing(String)
        case publicKey

        var errorDescription: String? {
            switch self {
            case .creation(let text): "Schlüssel konnte nicht erzeugt werden: \(text)"
            case .signing(let text): "Signieren fehlgeschlagen: \(text)"
            case .publicKey: "Öffentlicher Schlüssel nicht lesbar."
            }
        }
    }

    private static let tag = Data("vanta.device.key.v1".utf8)

    private static func lookup() -> SecKey? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassKey,
            kSecAttrApplicationTag as String: tag,
            kSecAttrKeyType as String: kSecAttrKeyTypeECSECPrimeRandom,
            kSecReturnRef as String: true,
        ]
        var item: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess else { return nil }
        return (item as! SecKey)  // swiftlint:disable:this force_cast
    }

    /// Returns the existing key or creates it. AfterFirstUnlock so signing also
    /// works for background deliveries while the phone is locked.
    static func privateKey() throws -> SecKey {
        if let existing = lookup() { return existing }
        var error: Unmanaged<CFError>?
        guard let access = SecAccessControlCreateWithFlags(
            nil, kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly, .privateKeyUsage, &error)
        else { throw KeyError.creation(error?.takeRetainedValue().localizedDescription ?? "access control") }
        let attributes: [String: Any] = [
            kSecAttrKeyType as String: kSecAttrKeyTypeECSECPrimeRandom,
            kSecAttrKeySizeInBits as String: 256,
            kSecAttrTokenID as String: kSecAttrTokenIDSecureEnclave,
            kSecPrivateKeyAttrs as String: [
                kSecAttrIsPermanent as String: true,
                kSecAttrApplicationTag as String: tag,
                kSecAttrAccessControl as String: access,
            ],
        ]
        guard let key = SecKeyCreateRandomKey(attributes as CFDictionary, &error) else {
            throw KeyError.creation(error?.takeRetainedValue().localizedDescription ?? "unbekannt")
        }
        return key
    }

    /// Uncompressed X9.62 point (65 bytes), Base64 with padding (88 characters).
    static func publicKeyBase64() throws -> String {
        let key = try privateKey()
        guard let publicKey = SecKeyCopyPublicKey(key),
              let data = SecKeyCopyExternalRepresentation(publicKey, nil) as Data?
        else { throw KeyError.publicKey }
        return data.base64EncodedString()
    }

    /// DER-encoded ECDSA signature over SHA-256 of `message`.
    static func sign(_ message: Data) throws -> Data {
        let key = try privateKey()
        var error: Unmanaged<CFError>?
        guard let signature = SecKeyCreateSignature(
            key, .ecdsaSignatureMessageX962SHA256, message as CFData, &error) as Data?
        else { throw KeyError.signing(error?.takeRetainedValue().localizedDescription ?? "unbekannt") }
        return signature
    }
}

/// Builds the signed message exactly as in docs/SIGNATUR.md (six lines, no trailing newline).
enum RequestSigner {
    static func message(method: String, pathAndQuery: String, timestamp: String, nonce: String, body: Data) -> Data {
        let hash = SHA256.hash(data: body).map { String(format: "%02x", $0) }.joined()
        let text = ["VANTA-SIG-1", method.uppercased(), pathAndQuery, timestamp, nonce, hash]
            .joined(separator: "\n")
        return Data(text.utf8)
    }

    /// 16 random bytes as 32 lowercase hex characters.
    static func makeNonce() -> String {
        (0..<16).map { _ in String(format: "%02x", UInt8.random(in: 0...255)) }.joined()
    }
}
