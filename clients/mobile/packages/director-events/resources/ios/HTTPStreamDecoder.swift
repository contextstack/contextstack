import Foundation

/// An HTTP/1.1 response's status line and headers. Header names are lowercased; a repeated header's values are
/// joined with ", ".
struct HTTPResponseHead: Equatable {
    var status: Int
    var headers: [String: String]

    func header(_ name: String) -> String? {
        headers[name.lowercased()]
    }
}

/// What one `feed` produced: the head, the first time it is complete; the body bytes decoded so far (after any
/// chunked framing); and whether the server ended the body (the zero-size chunk, or all of `Content-Length`).
struct HTTPStreamOutput: Equatable {
    var head: HTTPResponseHead?
    var body = Data()
    var ended = false
}

/// The response could not be read: a head over `maxHeadBytes`, a bad status line, or bad chunk framing.
struct HTTPStreamError: Error, Equatable {
    var why: String
}

/// Decodes an HTTP/1.1 response as it arrives on a raw connection (DirectorEventStream sends the request over
/// Network framework, so there is no URLSession to do it). Feed it bytes in any chunking.
///
/// - The head is read up to "\r\n\r\n" and may be at most `maxHeadBytes`, terminator included.
/// - With `Transfer-Encoding: chunked` the body is de-chunked incrementally, at any split point. Framing is strict:
///   a size line is hex digits, optionally `;extensions` (ignored), then exactly "\r\n". The zero-size chunk, its
///   trailer lines (ignored, at most `maxTrailerBytes`) and the closing empty line end it.
/// - Otherwise the body passes through as it is; with `Content-Length` it ends after that many bytes, and without it
///   only the connection closing ends it.
///
/// No Network or URLSession here, so it can be checked on its own (tests/HTTPStreamDecoderCheck.swift).
struct HTTPStreamDecoder {
    static let maxHeadBytes = 16 * 1024
    /// A chunk-size line longer than this (extensions included) is bad framing.
    static let maxChunkLineBytes = 4096
    /// All trailer lines together, line endings included.
    static let maxTrailerBytes = 16 * 1024

    private enum State {
        case head
        /// Reading a chunk-size line.
        case chunkSize
        /// Inside a chunk's data, with this many bytes still to come.
        case chunkData(Int)
        /// After a chunk's data: its "\r\n", exactly. `sawCR` once the "\r" has come.
        case chunkEnd(sawCR: Bool)
        /// After the zero-size chunk: trailer lines up to an empty one, with the bytes they have taken so far.
        case trailers(Int)
        /// No framing: pass through, with this many bytes left when `Content-Length` was given.
        case identity(Int?)
        case done
    }

    private var state = State.head
    private var buffer = Data()

    /// The head, once it has been read.
    private(set) var head: HTTPResponseHead?

    mutating func feed(_ chunk: Data) throws -> HTTPStreamOutput {
        var out = HTTPStreamOutput()
        var bytes = [UInt8](chunk)
        var index = 0

        if case .head = state {
            let before = buffer.count
            buffer.append(contentsOf: bytes)
            // Look for the terminator only where it can newly appear.
            let from = max(0, before - 3)
            guard let end = Self.find(buffer, from: from) else {
                if buffer.count >= Self.maxHeadBytes {
                    throw HTTPStreamError(why: "head too large")
                }
                return out
            }
            let headLength = end + 4
            if headLength > Self.maxHeadBytes {
                throw HTTPStreamError(why: "head too large")
            }
            let parsed = try Self.parseHead(buffer.prefix(end))
            head = parsed
            out.head = parsed
            // Bytes of this chunk that come after the head.
            index = headLength - before
            bytes = Array(bytes[index...])
            index = 0
            buffer = Data()
            state = try Self.bodyState(for: parsed)
            if case .done = state {
                out.ended = true
            }
        }

        while index < bytes.count {
            switch state {
            case .head:
                return out
            case .done:
                return out
            case .identity(let remaining):
                guard let remaining = remaining else {
                    out.body.append(contentsOf: bytes[index...])
                    index = bytes.count
                    break
                }
                let take = min(remaining, bytes.count - index)
                out.body.append(contentsOf: bytes[index..<(index + take)])
                index += take
                if remaining - take == 0 {
                    state = .done
                    out.ended = true
                } else {
                    state = .identity(remaining - take)
                }
            case .chunkSize:
                let byte = bytes[index]
                index += 1
                guard try take(byte, cap: Self.maxChunkLineBytes, what: "chunk size line") else { continue }
                let size = try Self.parseChunkSize(buffer)
                buffer = Data()
                state = size == 0 ? .trailers(0) : .chunkData(size)
            case .trailers(let used):
                let byte = bytes[index]
                index += 1
                guard used < Self.maxTrailerBytes else {
                    throw HTTPStreamError(why: "trailers too long")
                }
                guard try take(byte, cap: Self.maxTrailerBytes, what: "trailers") else {
                    state = .trailers(used + 1)
                    continue
                }
                if buffer.isEmpty {
                    state = .done
                    out.ended = true
                } else {
                    guard let colon = buffer.firstIndex(of: 0x3A), Self.isFieldName(buffer[..<colon]) else {
                        throw HTTPStreamError(why: "bad trailer")
                    }
                    buffer = Data()
                    state = .trailers(used + 1)
                }
            case .chunkData(let remaining):
                let take = min(remaining, bytes.count - index)
                out.body.append(contentsOf: bytes[index..<(index + take)])
                index += take
                state = remaining - take == 0 ? .chunkEnd(sawCR: false) : .chunkData(remaining - take)
            case .chunkEnd(let sawCR):
                let byte = bytes[index]
                index += 1
                // Exactly "\r\n": a bare "\n", a second "\r" or anything else is bad framing.
                if !sawCR, byte == 0x0D {
                    state = .chunkEnd(sawCR: true)
                    continue
                }
                guard sawCR, byte == 0x0A else {
                    throw HTTPStreamError(why: "chunk not followed by CRLF")
                }
                state = .chunkSize
            }
        }
        return out
    }

    /// One byte of a framing line into `buffer`. True when "\r\n" closed the line, which `buffer` then holds without
    /// it. A bare "\r" or "\n" is bad framing.
    private mutating func take(_ byte: UInt8, cap: Int, what: String) throws -> Bool {
        if byte == 0x0A {
            guard buffer.last == 0x0D else {
                throw HTTPStreamError(why: what + " not ended by CRLF")
            }
            buffer.removeLast()
            return true
        }
        guard buffer.last != 0x0D else {
            throw HTTPStreamError(why: "bare CR in " + what)
        }
        buffer.append(byte)
        guard buffer.count <= cap else {
            throw HTTPStreamError(why: what + " too long")
        }
        return false
    }

    // MARK: - Parsing

    /// How the body is framed. Anything unclear is bad framing, never "until the connection closes".
    private static func bodyState(for head: HTTPResponseHead) throws -> State {
        let length = head.header("content-length")
        if let encoding = head.header("transfer-encoding") {
            guard length == nil, encoding.lowercased() == "chunked" else {
                throw HTTPStreamError(why: "bad transfer-encoding")
            }
            return .chunkSize
        }
        guard let length = length else {
            return .identity(nil)
        }
        // A repeated header was joined with ", ": the same length again is allowed (RFC 9112 §6.3), another is not.
        let lengths = Set(length.components(separatedBy: ",").map { $0.trimmingCharacters(in: CharacterSet(charactersIn: " \t")) })
        guard lengths.count == 1, let digits = lengths.first, !digits.isEmpty, digits.utf8.count <= 18,
              digits.utf8.allSatisfy({ $0 >= 0x30 && $0 <= 0x39 }), let count = Int(digits) else {
            throw HTTPStreamError(why: "bad content-length")
        }
        return count == 0 ? .done : .identity(count)
    }

    /// Whether these bytes are a header name (RFC 9110 `token`): no spaces, no controls, ASCII only.
    private static func isFieldName<S: Sequence>(_ name: S) -> Bool where S.Element == UInt8 {
        var any = false
        for byte in name {
            any = true
            switch byte {
            case 0x30...0x39, 0x41...0x5A, 0x61...0x7A, 0x21, 0x23...0x27, 0x2A, 0x2B, 0x2D, 0x2E, 0x5E, 0x5F, 0x60, 0x7C, 0x7E:
                continue
            default:
                return false
            }
        }
        return any
    }

    /// The offset of the first "\r\n\r\n" at or after `from`.
    private static func find(_ data: Data, from: Int) -> Int? {
        let bytes = [UInt8](data)
        guard bytes.count >= 4 else { return nil }
        var i = from
        while i + 3 < bytes.count {
            if bytes[i] == 0x0D, bytes[i + 1] == 0x0A, bytes[i + 2] == 0x0D, bytes[i + 3] == 0x0A {
                return i
            }
            i += 1
        }
        return nil
    }

    /// The status line and header lines, without the closing blank line.
    static func parseHead(_ raw: Data) throws -> HTTPResponseHead {
        let text = String(decoding: raw, as: UTF8.self)
        var lines = text.components(separatedBy: "\r\n")
        guard !lines.isEmpty else { throw HTTPStreamError(why: "no status line") }
        let statusLine = lines.removeFirst()
        // "HTTP/1.1 200 OK": the version, a space, three digits, then an optional reason.
        let parts = statusLine.split(separator: " ", maxSplits: 2, omittingEmptySubsequences: false)
        guard parts.count >= 2, parts[0].hasPrefix("HTTP/"),
              parts[1].count == 3, parts[1].allSatisfy({ $0.isASCII && $0.isNumber }),
              let status = Int(parts[1]) else {
            throw HTTPStreamError(why: "bad status line")
        }
        var headers: [String: String] = [:]
        for line in lines where !line.isEmpty {
            guard let colon = line.firstIndex(of: ":"), isFieldName(line[..<colon].utf8) else {
                throw HTTPStreamError(why: "bad header")
            }
            let name = line[..<colon].lowercased()
            let value = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
            if let earlier = headers[name] {
                headers[name] = earlier + ", " + value
            } else {
                headers[name] = value
            }
        }
        return HTTPResponseHead(status: status, headers: headers)
    }

    /// A chunk-size line without its "\r\n": ASCII hex digits, then nothing or `;extensions`. No padding.
    private static func parseChunkSize(_ line: Data) throws -> Int {
        let digits = line.prefix { $0 != 0x3B }
        // At most 15 hex digits, so it fits in an Int.
        guard !digits.isEmpty, digits.count <= 15 else {
            throw HTTPStreamError(why: "bad chunk size")
        }
        var size = 0
        for byte in digits {
            switch byte {
            case 0x30...0x39: size = size << 4 | Int(byte - 0x30)
            case 0x41...0x46: size = size << 4 | Int(byte - 0x41 + 10)
            case 0x61...0x66: size = size << 4 | Int(byte - 0x61 + 10)
            default: throw HTTPStreamError(why: "bad chunk size")
            }
        }
        return size
    }
}
