import Foundation

/// One server-sent event: its `event:` name (`message` when none), its `data:` lines joined with "\n", and its
/// `id:` when it had one.
struct SSEMessage: Equatable {
    var event: String
    var data: String
    var id: String?
}

/// Parses a `text/event-stream` body as it arrives (CLIENT-API.md §8). Feed it bytes in any chunking; it answers the
/// events completed so far. Lines end in "\n", "\r\n" or "\r". A line starting with ":" is a comment (the Director's
/// `: ping`). `retry:` with digits only sets `retryMs`, clamped to `minRetryMs`...`maxRetryMs`. A frame with no `data:`
/// line dispatches nothing, as in EventSource.
///
/// A line longer than `maxLineBytes`, or an event whose data passes `maxEventBytes`, sets `overflowed`: the stream is
/// malformed, the parser takes nothing more, and the caller drops the connection. No Foundation networking here, so
/// it can be checked on its own (tests/SSEParserCheck.swift).
struct SSEParser {
    static let maxLineBytes = 1024 * 1024
    static let maxEventBytes = 1024 * 1024
    static let minRetryMs = 250
    static let maxRetryMs = 30000

    private(set) var retryMs: Int?
    /// A line or an event passed its cap. Once set, `feed` takes nothing more.
    private(set) var overflowed = false
    private var buffer = Data()
    private var lastWasCR = false
    private var eventName = ""
    private var dataLines: [String] = []
    /// The bytes of the current event's data, "\n" joins included.
    private var dataBytes = 0
    private var lastId: String?
    private var sawId = false

    mutating func feed(_ chunk: Data) -> [SSEMessage] {
        var messages: [SSEMessage] = []
        guard !overflowed else { return messages }
        for byte in chunk {
            if byte == 0x0A && lastWasCR {
                // The "\n" of a "\r\n": the line already ended at the "\r".
                lastWasCR = false
                continue
            }
            lastWasCR = byte == 0x0D
            if byte == 0x0A || byte == 0x0D {
                let line = String(decoding: buffer, as: UTF8.self)
                buffer.removeAll(keepingCapacity: true)
                if let message = take(line) {
                    messages.append(message)
                }
                if overflowed {
                    return messages
                }
            } else {
                guard buffer.count < Self.maxLineBytes else {
                    overflow()
                    return messages
                }
                buffer.append(byte)
            }
        }
        return messages
    }

    /// One complete line. An empty line ends the frame.
    private mutating func take(_ line: String) -> SSEMessage? {
        if line.isEmpty {
            defer {
                eventName = ""
                dataLines = []
                dataBytes = 0
                sawId = false
            }
            guard !dataLines.isEmpty else { return nil }
            return SSEMessage(event: eventName.isEmpty ? "message" : eventName,
                              data: dataLines.joined(separator: "\n"),
                              id: sawId ? lastId : nil)
        }
        if line.hasPrefix(":") {
            return nil
        }
        let field: Substring
        var value: Substring
        if let colon = line.firstIndex(of: ":") {
            field = line[..<colon]
            value = line[line.index(after: colon)...]
            if value.hasPrefix(" ") {
                value = value.dropFirst()
            }
        } else {
            field = Substring(line)
            value = ""
        }
        switch field {
        case "event":
            eventName = String(value)
        case "data":
            dataBytes += value.utf8.count + (dataLines.isEmpty ? 0 : 1)
            guard dataBytes <= Self.maxEventBytes else {
                overflow()
                return nil
            }
            dataLines.append(String(value))
        case "id":
            if !value.contains("\0") {
                lastId = String(value)
                sawId = true
            }
        case "retry":
            if !value.isEmpty, value.allSatisfy({ $0.isASCII && $0.isNumber }) {
                // Digits too many for an Int are past the cap anyway.
                let ms = Int(value) ?? Self.maxRetryMs
                retryMs = min(max(ms, Self.minRetryMs), Self.maxRetryMs)
            }
        default:
            break
        }
        return nil
    }

    private mutating func overflow() {
        overflowed = true
        buffer = Data()
        eventName = ""
        dataLines = []
        dataBytes = 0
        sawId = false
    }
}
