import CryptoKit
import Foundation

/// Where the stream resumes: the last replayable event's SSE id, an opaque string, for one URL and token
/// (CLIENT-API.md §8). It outlives a stop and the background; another URL or token, an end the stream chose, or
/// `reset` forgets it. Whom it belongs to is kept as a SHA-256, so a stop can keep the cursor without the token.
///
/// No Network here, so it can be checked on its own (tests/ReplayCursorCheck.swift).
struct ReplayCursor {
    /// Sent as `Last-Event-ID` when the stream opens.
    private(set) var lastEventId: String?
    private var owner: Data?
    /// What this connection's `hello` said: nil before it, then whether the Director accepted the cursor and replays.
    private var helloReplayed: Bool?

    /// A start at this URL with this token: keeps the cursor only if it is theirs.
    mutating func start(url: String, token: String) {
        let next = Data(SHA256.hash(data: Data((url + "\n" + token).utf8)))
        if owner != next {
            lastEventId = nil
            owner = next
        }
    }

    /// A new connection, which has had no `hello` yet.
    mutating func connected() {
        helloReplayed = nil
    }

    /// An event's id, when it had one. One that cannot go in a header line is not kept.
    mutating func saw(id: String?) {
        guard let id = id, !id.isEmpty, id.utf8.allSatisfy({ $0 >= 0x20 && $0 <= 0x7E }) else { return }
        lastEventId = id
    }

    mutating func hello(replay: Bool) {
        helloReplayed = replay
    }

    /// `reset`: no (or no more) replay. True when the screens must reload now; a fresh `hello` already had them do so.
    mutating func reset() -> Bool {
        lastEventId = nil
        let reload = helloReplayed == true
        helloReplayed = false
        return reload
    }

    /// The stream ended for good (`unauthorized`, `revoked`, `authorization_changed`).
    mutating func forget() {
        self = ReplayCursor()
    }
}
