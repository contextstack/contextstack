import Foundation

// MARK: - DirectorEvents Function Namespace

enum DirectorEventsFunctions {

    // MARK: - DirectorEvents.Start

    /// Follow the Director's event stream.
    /// Parameters:
    ///   - url: string - the full `…/api/v1/client/events` URL (http or https)
    ///   - token: string - the device token, sent only as `Authorization: Bearer` to the URL's host and port
    ///   - stream: string - PHP's id for this start, echoed in each of its events and statuses
    /// Events:
    ///   - StreamStatus and StreamEvent (see DirectorEventStream)
    /// Returns:
    ///   - Empty map
    class Start: BridgeFunction {
        func execute(parameters: [String: Any]) throws -> [String: Any] {
            guard let raw = parameters["url"] as? String,
                  let url = URL(string: raw),
                  let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
                  url.host != nil else {
                throw BridgeError.invalidParameters("url must be an http or https URL")
            }
            guard let token = parameters["token"] as? String, !token.isEmpty else {
                throw BridgeError.invalidParameters("token is required")
            }
            // The token goes into a hand-written request head (DirectorEventStream), so visible ASCII only (0x21-0x7E).
            // Checked byte by byte: Swift reads "\r\n" as one Character, which a Character check would miss.
            guard !token.utf8.isEmpty, token.utf8.allSatisfy({ $0 >= 0x21 && $0 <= 0x7E }) else {
                throw BridgeError.invalidParameters("token must be visible ASCII")
            }
            guard let stream = parameters["stream"] as? String, !stream.isEmpty else {
                throw BridgeError.invalidParameters("stream is required")
            }
            DirectorEventStream.shared.start(url: url, token: token, stream: stream)
            return [:]
        }
    }

    // MARK: - DirectorEvents.Stop

    /// Stop following the stream and forget its token.
    class Stop: BridgeFunction {
        func execute(parameters: [String: Any]) throws -> [String: Any] {
            DirectorEventStream.shared.stop()
            return [:]
        }
    }
}
