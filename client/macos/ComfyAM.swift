// The signed application owns the Keychain entry. The browser supplies only a fixed action.
import AppKit
import CryptoKit
import Security

private let base = "https://172.16.4.114"
private let me = "/am/api/me"
private enum Failure: String, Error {
    case local_device, multiple_devices, local_auth, network_error, invalid_request
}
private struct Call: Decodable {
    let method: String
    let path: String
    var body: String? = nil
    var rid: String? = nil
    var upload: String? = nil
    var download: String? = nil
    var original_ref: String? = nil
}
private struct Credential: Codable {
    let fingerprint: String
    let token: String
    static var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "com.comfyam.employee.114",
         kSecAttrAccount as String: "employee",
         kSecUseDataProtectionKeychain as String: true,
         kSecAttrSynchronizable as String: false]
    }
    static func read() throws -> Credential {
        var q = query
        q[kSecReturnData as String] = true
        var item: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &item) == errSecSuccess,
              let raw = item as? Data, let cred = try? JSONDecoder().decode(Self.self, from: raw)
        else { throw Failure.local_auth }
        return cred
    }
    func store() throws {
        let data = try JSONEncoder().encode(self)
        let fields: [String: Any] = [kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly]
        var q = Self.query
        q.merge(fields) { _, new in new }
        var status = SecItemAdd(q as CFDictionary, nil)
        if status == errSecDuplicateItem {
            status = SecItemUpdate(Self.query as CFDictionary, fields as CFDictionary)
        }
        guard status == errSecSuccess, try Self.read().token == token else { throw Failure.local_auth }
    }
}

private final class Device: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    let identity: SecIdentity
    let fingerprint: String
    init(bound: String?) throws {
        let q: [String: Any] = [kSecClass as String: kSecClassIdentity,
            kSecReturnRef as String: true, kSecMatchLimit as String: kSecMatchLimitAll,
            kSecMatchValidOnDate as String: Date()]
        var items: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &items) == errSecSuccess,
              let ids = items as? [SecIdentity] else { throw Failure.local_device }
        var eligible: [(SecIdentity, String)] = []
        for id in ids {
            var cert: SecCertificate?
            var key: SecKey?
            guard SecIdentityCopyCertificate(id, &cert) == errSecSuccess, let c = cert,
                  let subject = SecCertificateCopySubjectSummary(c) as String?,
                  subject.range(of: "^MAC-[A-F0-9]{10}$", options: .regularExpression) != nil else { continue }
            let hash = SHA256.hash(data: SecCertificateCopyData(c) as Data).map { String(format: "%02x", $0) }.joined()
            if let value = bound, hash != value { continue }
            guard SecIdentityCopyPrivateKey(id, &key) == errSecSuccess, let k = key,
                  let attrs = SecKeyCopyAttributes(k) as? [String: Any],
                  attrs[kSecAttrIsPermanent as String] as? Bool == true,
                  attrs[kSecAttrIsExtractable as String] as? Bool == false else { throw Failure.local_device }
            eligible.append((id, hash))
        }
        guard let match = eligible.first else { throw Failure.local_device }
        guard eligible.count == 1 else { throw Failure.multiple_devices }
        identity = match.0
        fingerprint = match.1
        super.init()
    }
    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let space = challenge.protectionSpace
        if !space.isProxy(), space.host == "172.16.4.114", space.port == 443,
            space.authenticationMethod == NSURLAuthenticationMethodClientCertificate,
            challenge.previousFailureCount == 0 {
            completionHandler(.useCredential, URLCredential(identity: identity, certificates: nil, persistence: .forSession))
        } else if space.authenticationMethod == NSURLAuthenticationMethodServerTrust {
            completionHandler(.performDefaultHandling, nil)
        } else { completionHandler(.cancelAuthenticationChallenge, nil) }
    }
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

// Stage multipart data with restrictive permissions. No credential is written here.
private func multipart(_ call: Call, _ source: URL, _ file: URL, _ boundary: String) throws {
    let ext = source.pathExtension
    guard ext.range(of: "^[A-Za-z0-9]{1,12}$", options: .regularExpression) != nil,
          FileManager.default.createFile(atPath: file.path, contents: nil, attributes: [.posixPermissions: 0o600])
    else { throw Failure.invalid_request }
    let out = try FileHandle(forWritingTo: file)
    defer { try? out.close() }
    let input = try FileHandle(forReadingFrom: source)
    defer { try? input.close() }
    func put(_ s: String) throws { try out.write(contentsOf: Data(s.utf8)) }
    try put("--\(boundary)\r\nContent-Disposition: form-data; name=\"image\"; filename=\"media.\(ext)\"\r\nContent-Type: application/octet-stream\r\n\r\n")
    while let chunk = try input.read(upToCount: 262144), !chunk.isEmpty { try out.write(contentsOf: chunk) }
    if let ref = call.original_ref {
        try put("\r\n--\(boundary)\r\nContent-Disposition: form-data; name=\"original_ref\"\r\n\r\n\(ref)")
    }
    try put("\r\n--\(boundary)--\r\n")
}

private func perform(_ call: Call) async throws -> Data {
    let activate = call.method == "ACTIVATE"
    let prior: Credential? = activate ? nil : try Credential.read()
    let device = try Device(bound: prior?.fingerprint)
    let config = URLSessionConfiguration.ephemeral
    config.httpShouldSetCookies = false
    config.httpCookieStorage = nil
    config.urlCredentialStorage = nil
    config.urlCache = nil
    config.connectionProxyDictionary = [:]
    config.timeoutIntervalForRequest = 65
    config.timeoutIntervalForResource = 420
    let session = URLSession(configuration: config, delegate: device, delegateQueue: nil)
    defer { session.invalidateAndCancel() }
    var credential = prior
    if activate {
        var pickup = URLRequest(url: URL(string: base + "/am/api/activate")!)
        pickup.httpMethod = "POST"
        pickup.setValue("1", forHTTPHeaderField: "X-AM-Install")
        let (bytes, response) = try await session.data(for: pickup)
        guard let r = response as? HTTPURLResponse, r.mimeType == "application/json",
              let item = try JSONSerialization.jsonObject(with: bytes) as? [String: Any] else { throw Failure.network_error }
        if r.statusCode != 200 {
            guard let code = item["error"] as? String, code.range(of: "^[a-zA-Z_]{1,64}$", options: .regularExpression) != nil else { throw Failure.network_error }
            return try JSONSerialization.data(withJSONObject: ["error": code])
        }
        guard let key = item["credential"] as? String,
              key.range(of: "^am_live_[a-f0-9]{24}\\.[a-zA-Z0-9_-]{43}$", options: .regularExpression) != nil else { throw Failure.local_auth }
        credential = Credential(fingerprint: device.fingerprint, token: key)
        try credential?.store()
    }
    let path = activate ? me : call.path
    guard let auth = credential, (activate || ["GET","POST"].contains(call.method)),
          path.hasPrefix("/"), !path.hasPrefix("//"), !path.contains("\\"),
          let url = URL(string: base + path), url.host == "172.16.4.114", url.scheme == "https",
          url.port == nil, url.user == nil, url.fragment == nil,
          url.path != "/am/api/activate", call.rid?.rangeOfCharacter(from: .newlines) == nil else { throw Failure.invalid_request }
    var req = URLRequest(url: url)
    req.httpMethod = activate ? "GET" : call.method
    req.setValue("Bearer " + auth.token, forHTTPHeaderField: "Authorization")
    if let rid = call.rid { req.setValue(rid, forHTTPHeaderField: "Idempotency-Key") }
    let reply: (Data, URLResponse)
    if let upload = call.upload, !activate {
        let boundary = UUID().uuidString
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: tmp) }
        try multipart(call, URL(fileURLWithPath: upload), tmp, boundary)
        req.setValue("multipart/form-data; boundary=" + boundary, forHTTPHeaderField: "Content-Type")
        reply = try await session.upload(for: req, fromFile: tmp)
    } else if let dest = call.download, !activate {
        let (file, response) = try await session.download(for: req)
        defer { try? FileManager.default.removeItem(at: file) }
        if (response as? HTTPURLResponse)?.statusCode == 200 {
            let size = try file.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
            guard size > 0, Int64(size) == response.expectedContentLength else { throw Failure.network_error }
            try FileManager.default.copyItem(at: file, to: URL(fileURLWithPath: dest))
            return Data("{\"downloaded\":true}".utf8)
        }
        guard response.mimeType == "application/json" else { throw Failure.network_error }
        reply = (try Data(contentsOf: file), response)
    } else {
        if let json = call.body, !activate {
            req.httpBody = Data(json.utf8)
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        reply = try await session.data(for: req)
    }
    guard reply.1.mimeType == "application/json", reply.0.range(of: Data(auth.token.utf8)) == nil else { throw Failure.network_error }
    return reply.0
}

private func run(_ call: Call) async -> Data {
    do { return try await perform(call) }
    catch { return try! JSONEncoder().encode(["error": (error as? Failure ?? .network_error).rawValue]) }
}

@MainActor private final class App: NSObject, NSApplicationDelegate {
    private var busy = false
    func application(_ application: NSApplication, open urls: [URL]) {
        guard !busy, urls.count == 1 else { return }
        switch urls[0].absoluteString {
        case "comfy-am://activate": start(activate: true)
        case "comfy-am-check://status": start(activate: false)
        default: busy = true; application.terminate(nil)
        }
    }
    func applicationDidFinishLaunching(_ notification: Notification) {
        // Finder first launch needs no previously registered protocol or installed path.
        if !busy { start(activate: true) }
    }
    private func start(activate: Bool) {
        busy = true
        Task {
            var bytes = await run(Call(method: activate ? "ACTIVATE" : "GET", path: me))
            // Reopening the portable app with an existing grant only checks the saved identity.
            if activate, let reply = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
               reply["error"] as? String == "activation_required" {
                bytes = await run(Call(method: "GET", path: me))
            }
            let reply = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any]
            if reply?["query"] as? Bool != true || reply?["device_valid"] as? Bool != true {
                let code = reply?["error"] as? String ?? "network_error"
                let alert = NSAlert()
                alert.messageText = "未完成本机授权"
                alert.informativeText = "请检查网络和本机员工证书，在画布查看授权状态。错误码 " + code
                alert.runModal()
            } else if activate {
                let alert = NSAlert()
                alert.messageText = "API 已开通"
                alert.informativeText = "请保留 Comfy AM。回到画布点击「复制给 AI 的说明」，即可交给 Codex 或 Claude Code。"
                alert.runModal()
            }
            NSApp.terminate(nil)
        }
    }
}

@main struct Main {
    @MainActor static func main() async {
        if CommandLine.arguments.dropFirst().first == "--rpc" {
            guard let call = try? JSONDecoder().decode(Call.self, from: FileHandle.standardInput.readDataToEndOfFile()) else { exit(2) }
            FileHandle.standardOutput.write(await run(call))
        } else {
            let delegate = App()
            let app = NSApplication.shared
            app.delegate = delegate
            withExtendedLifetime(delegate) { app.run() }
        }
    }
}
