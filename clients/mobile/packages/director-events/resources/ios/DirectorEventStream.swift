import Foundation
import Network
import UIKit

/// Follows the Director's event stream (`GET events`, CLIENT-API.md §8) while the app is in front, and hands each
/// event to PHP as `ContextStack\DirectorEvents\Events\StreamEvent` {name, data, stream}, with its state as
/// `ContextStack\DirectorEvents\Events\StreamStatus` {status, reason, retryMs, stream}:
///
/// - `connecting`: a request is on its way;
/// - `live`: the Director said `hello`. `reason` is `replay` when it accepted the cursor and replays what was missed
///   (the screens need not refetch), or `fresh` otherwise (they refetch now: CLIENT-API.md §8, the reconnect order);
/// - `dropped`: the stream broke, ended with `resync`, or was answered with something other than 200; it tries again
///   after `retryMs`. `reason` is short: `failed posix 61`, `waiting dns -65554`, `status 503`, `bad response`,
///   `timed out`, `resync` or `closed by the Director`;
/// - `ended`: it stopped and will not try again on its own. `reason` is `stopped`, `background`, `unauthorized` (401),
///   `revoked`, or `authorization_changed`.
///
/// The stream keeps the last replayable event's SSE `id` and sends it as `Last-Event-ID` when it opens again, so the
/// Director replays what was missed (its last 1,024 events). Beyond that it answers `reset` and the screens refetch.
/// The stream closes when the app goes to the background and opens again when it comes back, if it was started.
/// The cursor outlives a stop or the background: the next start with the same URL and token resumes from it. A start
/// with another URL or token, an end the stream chose (`unauthorized`, `revoked`, `authorization_changed`), or
/// `reset` forgets it.
///
/// Transport: a plain `NWConnection` (Network framework) to the URL's host and port, TCP for `http` and TLS over TCP
/// for `https`, carrying one hand-written HTTP/1.1 `GET`; HTTPStreamDecoder reads the response head and de-chunks the
/// body, and SSEParser reads the events. Not URLSession, because App Transport Security blocks plain `http` there
/// (NSURLErrorDomain -1022), and the Director is usually reached at a Tailscale IP such as `http://100.x.y.z:8780`:
/// the tailnet already encrypts that traffic, and ATS exception domains cannot name IP addresses. ATS does not apply
/// to Network framework, so ATS stays strict for the rest of the app.
///
/// The token goes only in the `Authorization` header of the request to the host and port of the URL PHP gave (no
/// redirects are followed); neither the token nor the URL is ever logged or sent back to PHP.
final class DirectorEventStream {
    static let shared = DirectorEventStream()

    static let eventClass = "ContextStack\\DirectorEvents\\Events\\StreamEvent"
    static let statusClass = "ContextStack\\DirectorEvents\\Events\\StreamStatus"

    /// The Director's own `retry:` is 2000 ms; after failures the wait doubles up to this.
    private static let defaultRetryMs = 2000
    private static let maxRetryMs = 30000
    /// The Director pings every 15 s while idle: this long with no bytes (connecting included) means the connection
    /// is gone.
    private static let idleTimeout: TimeInterval = 45

    /// Everything below runs on this queue, the connection's callbacks included.
    private let queue = DispatchQueue(label: "contextstack.director-events")

    private var url: URL?
    private var token: String?
    /// PHP's id for the current start. Each event and status carries the id it happened under, so PHP can drop one
    /// that was still on its way when the stream was stopped or started again.
    private var stream = ""
    private var inFront = true
    /// The open connection; nil while waiting to reconnect, closed, or ended. A callback from any other connection
    /// does nothing.
    private var connection: NWConnection?
    private var decoder = HTTPStreamDecoder()
    private var parser = SSEParser()
    private var lastByteAt = Date()
    private var retryMs = defaultRetryMs
    private var failures = 0
    private var cursor = ReplayCursor()
    /// Bumped on each start, stop, connect and drop, so a late timer from an earlier one does nothing.
    private var generation = 0

    private init() {
        let center = NotificationCenter.default
        center.addObserver(forName: UIApplication.didEnterBackgroundNotification, object: nil, queue: nil) { [weak self] _ in
            self?.queue.async { self?.background() }
        }
        center.addObserver(forName: UIApplication.willEnterForegroundNotification, object: nil, queue: nil) { [weak self] _ in
            self?.queue.async { self?.foreground() }
        }
    }

    /// Follow the stream at `url` with `token` as `stream`. Always a new connection: what an earlier start's connection
    /// said went out under that start's id.
    func start(url: URL, token: String, stream: String) {
        queue.async {
            self.close()
            self.stream = stream
            self.cursor.start(url: url.absoluteString, token: token)
            self.url = url
            self.token = token
            self.failures = 0
            self.retryMs = Self.defaultRetryMs
            if self.inFront {
                self.connect()
            }
        }
    }

    /// Stop following and forget the token. The cursor stays for a later start with the same URL and token (PHP
    /// stops the stream when the app goes to the background, and starts it again on return).
    func stop() {
        queue.async {
            let wasFollowing = self.url != nil
            self.close()
            self.url = nil
            self.token = nil
            if wasFollowing {
                self.status("ended", reason: "stopped")
            }
        }
    }

    // MARK: - Lifecycle

    private func background() {
        inFront = false
        if url != nil {
            close()
            status("ended", reason: "background")
        }
    }

    private func foreground() {
        inFront = true
        if url != nil, connection == nil {
            failures = 0
            connect()
        }
    }

    // MARK: - Connection

    private func connect() {
        guard let url = url, let token = token, inFront else { return }
        generation += 1
        parser = SSEParser()
        decoder = HTTPStreamDecoder()
        cursor.connected()
        guard let target = Target(url) else {
            // DirectorEventsFunctions.Start already checked the URL, so this does not happen.
            end("stopped")
            return
        }
        let tcp = NWProtocolTCP.Options()
        tcp.connectionTimeout = 15
        tcp.noDelay = true
        let parameters = target.tls ? NWParameters(tls: NWProtocolTLS.Options(), tcp: tcp) : NWParameters(tls: nil, tcp: tcp)
        let connection = NWConnection(host: NWEndpoint.Host(target.host), port: target.port, using: parameters)
        self.connection = connection
        lastByteAt = Date()
        let request = target.request(token: token, lastEventId: cursor.lastEventId)
        connection.stateUpdateHandler = { [weak self, weak connection] state in
            guard let self = self, let connection = connection, connection === self.connection else { return }
            switch state {
            case .ready:
                connection.send(content: request, completion: .contentProcessed { [weak self] error in
                    guard let self = self, connection === self.connection, let error = error else { return }
                    self.fail("failed " + Self.describe(error))
                })
                self.receive(on: connection)
            case .waiting(let error):
                // No route, refused, DNS, or offline. Don't sit waiting for the path to change: drop and let the
                // backoff try again.
                self.fail("waiting " + Self.describe(error))
            case .failed(let error):
                self.fail("failed " + Self.describe(error))
            default:
                break
            }
        }
        status("connecting")
        connection.start(queue: queue)
        watchIdle(connection)
    }

    private func receive(on connection: NWConnection) {
        connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [weak self] data, _, isComplete, error in
            guard let self = self, connection === self.connection else { return }
            if let data = data, !data.isEmpty {
                self.lastByteAt = Date()
                self.take(data, from: connection)
                guard connection === self.connection else { return }
            }
            if let error = error {
                self.fail(Self.describe(error))
                return
            }
            if isComplete {
                self.fail("closed by the Director")
                return
            }
            self.receive(on: connection)
        }
    }

    /// Bytes from the connection: the response head, then the body's events.
    private func take(_ data: Data, from connection: NWConnection) {
        let out: HTTPStreamOutput
        do {
            out = try decoder.feed(data)
        } catch {
            fail("bad response")
            return
        }
        if let head = out.head {
            if head.status == 401 {
                end("unauthorized")
                return
            }
            if head.status != 200 {
                fail("status \(head.status)")
                return
            }
        }
        if !out.body.isEmpty {
            for message in parser.feed(out.body) {
                handle(message)
                if connection !== self.connection {
                    return
                }
            }
            if parser.overflowed {
                // A line or an event past its 1 MiB cap: the stream is malformed.
                fail("bad response")
                return
            }
            if let ms = parser.retryMs {
                // SSEParser already clamps it to 250...30000 ms.
                retryMs = ms
            }
        }
        if out.ended {
            // The zero-size chunk, or the end of a Content-Length body.
            fail("closed by the Director")
        }
    }

    /// Drop the connection if no byte has come for `idleTimeout`.
    private func watchIdle(_ connection: NWConnection) {
        let due = lastByteAt.addingTimeInterval(Self.idleTimeout)
        queue.asyncAfter(deadline: .now() + max(due.timeIntervalSinceNow, 0.5)) { [weak self, weak connection] in
            guard let self = self, let connection = connection, connection === self.connection else { return }
            if Date().timeIntervalSince(self.lastByteAt) >= Self.idleTimeout {
                self.fail("timed out")
            } else {
                self.watchIdle(connection)
            }
        }
    }

    /// Cancel the current connection and any timer, without reporting anything.
    private func close() {
        generation += 1
        let current = connection
        connection = nil
        current?.cancel()
    }

    /// End for good: no reconnect until PHP starts it again.
    private func end(_ reason: String) {
        close()
        url = nil
        token = nil
        cursor.forget()
        status("ended", reason: reason)
    }

    /// The current connection broke, ended, or was refused: close it and try again after the backoff
    /// (CLIENT-API.md §8). The reason names the error or how it ended; never the URL or the token.
    private func fail(_ reason: String) {
        guard connection != nil else { return }
        close()
        dropped(reason)
    }

    private func dropped(_ reason: String) {
        failures += 1
        // Saturating: retryMs is at most 30000 and the factor at most 16, but never trust that to stay true.
        let factor = 1 << min(max(failures - 1, 0), 4)
        let (product, overflow) = retryMs.multipliedReportingOverflow(by: factor)
        let backoff = overflow ? Self.maxRetryMs : min(product, Self.maxRetryMs)
        let wait = min(max(retryMs, backoff), Self.maxRetryMs)
        status("dropped", reason: reason, retryMs: wait)
        let scheduled = generation
        queue.asyncAfter(deadline: .now() + .milliseconds(wait)) {
            guard scheduled == self.generation, self.connection == nil, self.url != nil, self.inFront else { return }
            self.connect()
        }
    }

    /// A short, stable name for a Network framework error: `posix 61`, `dns -65554`, `tls -9807`.
    private static func describe(_ error: NWError) -> String {
        switch error {
        case .posix(let code):
            return "posix \(code.rawValue)"
        case .dns(let code):
            return "dns \(code)"
        case .tls(let status):
            return "tls \(status)"
        default:
            // Wi-Fi Aware and anything newer.
            return "network"
        }
    }

    // MARK: - Events

    private func handle(_ message: SSEMessage) {
        if message.event == "reset" {
            // No (or no more) replay: the cursor was too old, from before a Director restart (its epoch changed),
            // invalid, or the replay passed its size cap. Forget the cursor, and have the screens reload everything;
            // live events continue on this stream (CLIENT-API.md §8). The id is an opaque string (`<epoch>:<seq>`).
            // A `hello` that came fresh (no replay) already had the screens reload, so only forget the cursor then;
            // after a `hello` that replayed (the replay passed its byte cap later), reload now.
            if cursor.reset() {
                status("live", reason: "fresh")
            }
            return
        }
        let data = message.data.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0, options: [.fragmentsAllowed]) }
        guard let decoded = data else { return }
        cursor.saw(id: message.id)

        switch message.event {
        case "hello":
            failures = 0
            send(name: "hello", data: decoded)
            let replay = (decoded as? [String: Any])?["replay"] as? Bool ?? false
            cursor.hello(replay: replay)
            status("live", reason: replay ? "replay" : "fresh")
        case "revoked":
            end("revoked")
        case "resync":
            // Fell too far behind: the Director ends the stream; begin again with a refetch.
            fail("resync")
        case "change":
            send(name: message.event, data: decoded)
            if (decoded as? [String: Any])?["kind"] as? String == "authorization_changed" {
                // This member's role or status changed and the Director closes the stream: PHP reads `me` again and
                // starts it once more if the device may still follow it.
                end("authorization_changed")
            }
        default:
            // run_event, run.land, land_request.updated and anything newer.
            send(name: message.event, data: decoded)
        }
    }

    private func send(name: String, data: Any) {
        let payload: [String: Any?] = ["name": name, "data": data, "stream": stream]
        DispatchQueue.main.async {
            LaravelBridge.shared.send?(Self.eventClass, payload)
        }
    }

    private func status(_ status: String, reason: String = "", retryMs: Int = 0) {
        let payload: [String: Any?] = ["status": status, "reason": reason, "retryMs": retryMs, "stream": stream]
        DispatchQueue.main.async {
            LaravelBridge.shared.send?(Self.statusClass, payload)
        }
    }
}

/// Where the stream's request goes, and the request itself: one HTTP/1.1 GET with the headers the Director needs.
private struct Target {
    let tls: Bool
    /// For the connection: no brackets around an IPv6 literal.
    let host: String
    let port: NWEndpoint.Port
    /// For the `Host` header: brackets around an IPv6 literal, and the port unless it is the scheme's default.
    let authority: String
    /// The path and query, as they were encoded in the URL.
    let target: String

    init?(_ url: URL) {
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let scheme = parts.scheme?.lowercased(), scheme == "http" || scheme == "https",
              var host = parts.host, !host.isEmpty else { return nil }
        if host.hasPrefix("["), host.hasSuffix("]") {
            host = String(host.dropFirst().dropLast())
        }
        tls = scheme == "https"
        let defaultPort = tls ? 443 : 80
        let number = parts.port ?? defaultPort
        guard let port = NWEndpoint.Port(rawValue: UInt16(clamping: number)), number > 0, number <= 65535 else {
            return nil
        }
        self.host = host
        self.port = port
        let bracketed = host.contains(":") ? "[\(host)]" : host
        authority = number == defaultPort ? bracketed : "\(bracketed):\(number)"
        var target = parts.percentEncodedPath.isEmpty ? "/" : parts.percentEncodedPath
        if let query = parts.percentEncodedQuery {
            target += "?" + query
        }
        self.target = target
    }

    func request(token: String, lastEventId: String?) -> Data {
        var lines = [
            "GET \(target) HTTP/1.1",
            "Host: \(authority)",
            "Accept: text/event-stream",
            "Cache-Control: no-cache",
            "Authorization: Bearer \(token)",
        ]
        if let lastEventId = lastEventId {
            lines.append("Last-Event-ID: \(lastEventId)")
        }
        lines.append("Connection: keep-alive")
        return Data((lines.joined(separator: "\r\n") + "\r\n\r\n").utf8)
    }
}
