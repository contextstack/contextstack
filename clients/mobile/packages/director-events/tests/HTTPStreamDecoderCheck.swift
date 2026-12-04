// Checks HTTPStreamDecoder on its own (Swift can't run in Pest). From packages/director-events:
//   swiftc -parse-as-library -o /tmp/http-check resources/ios/HTTPStreamDecoder.swift tests/HTTPStreamDecoderCheck.swift && /tmp/http-check
// It lives outside resources/ios so the iOS build never copies it.
import Foundation

var failed = 0

func check(_ what: String, _ ok: Bool) {
    if !ok {
        failed += 1
        print("FAIL: \(what)")
    }
}

/// Everything one response produced when fed in these pieces, or the error that stopped it.
struct Run {
    var head: HTTPResponseHead?
    var heads = 0
    var body = Data()
    var ended = false
    var error: HTTPStreamError?
}

func run(_ pieces: [[UInt8]]) -> Run {
    var decoder = HTTPStreamDecoder()
    var result = Run()
    for piece in pieces {
        do {
            let out = try decoder.feed(Data(piece))
            if let head = out.head {
                result.head = head
                result.heads += 1
            }
            result.body.append(out.body)
            result.ended = result.ended || out.ended
        } catch let error as HTTPStreamError {
            result.error = error
            return result
        } catch {
            fatalError("unexpected error \(error)")
        }
    }
    return result
}

func bytes(_ text: String) -> [UInt8] {
    Array(text.utf8)
}

/// The response split into two pieces at every offset, and fed one byte at a time.
func everySplit(_ response: [UInt8]) -> [Run] {
    var runs: [Run] = []
    for cut in 0...response.count {
        runs.append(run([Array(response[..<cut]), Array(response[cut...])]))
    }
    runs.append(run(response.map { [$0] }))
    return runs
}

@main
struct HTTPStreamDecoderCheck {
    static func main() {
        // A 200 SSE response, chunked, with the Director's opening, split at every byte.
        let sse = "retry: 2000\n\nevent: hello\ndata: {\"replay\":false}\n\n"
        let sseBytes = bytes(sse)
        let firstLen = 13
        let chunked = bytes("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\ntransfer-encoding: Chunked\r\n"
            + "X-Twice: a\r\nx-twice: b\r\n\r\n")
            + bytes(String(firstLen, radix: 16) + "\r\n") + Array(sseBytes[..<firstLen]) + bytes("\r\n")
            + bytes(String(sseBytes.count - firstLen, radix: 16).uppercased() + ";name=value;x\r\n")
            + Array(sseBytes[firstLen...]) + bytes("\r\n")
            + bytes("0\r\nTrailer: ignored\r\n\r\n")
        var allGood = true
        for (n, result) in everySplit(chunked).enumerated() {
            let ok = result.error == nil && result.heads == 1 && result.head?.status == 200
                && result.head?.header("Transfer-Encoding") == "Chunked"
                && result.head?.header("content-type") == "text/event-stream"
                && result.head?.header("X-TWICE") == "a, b"
                && result.body == Data(sseBytes) && result.ended
            if !ok {
                allGood = false
                print("  split \(n): \(result)")
            }
        }
        check("chunked 200 at every split", allGood)

        // Uppercase hex sizes, a long chunk, and data that looks like framing.
        let big = [UInt8](repeating: 0x41, count: 0xABC) + bytes("\r\n0\r\n")
        let bigResponse = bytes("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            + bytes("AC1\r\n") + big + bytes("\r\n") + bytes("0\r\n\r\n")
        var r = run([bigResponse])
        check("uppercase hex, framing-like data", r.error == nil && r.body == Data(big) && r.ended)
        r = run(stride(from: 0, to: bigResponse.count, by: 7).map { Array(bigResponse[$0..<min($0 + 7, bigResponse.count)]) })
        check("uppercase hex in 7-byte pieces", r.error == nil && r.body == Data(big) && r.ended)

        // A stream that has not ended yet is not ended; the terminal chunk ends it, and later bytes are ignored.
        r = run([bytes("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n")])
        check("open stream not ended", r.error == nil && r.body == Data(bytes("hello")) && !r.ended)
        r = run([bytes("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\ngarbage")])
        check("terminal chunk ends", r.error == nil && r.body == Data(bytes("hello")) && r.ended)

        // Bad framing.
        r = run([bytes("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n")])
        check("bad chunk size", r.error != nil)
        r = run([bytes("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nabX")])
        check("missing CRLF after chunk", r.error != nil)
        let chunkHead = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nab"
        check("bare LF after chunk at every split", everySplit(bytes(chunkHead + "\n0\r\n\r\n")).allSatisfy { $0.error != nil })
        check("CR CR LF after chunk at every split", everySplit(bytes(chunkHead + "\r\r\n0\r\n\r\n")).allSatisfy { $0.error != nil })
        check("lone CR after chunk", run([bytes(chunkHead + "\rX")]).error != nil)
        // Size lines and the final framing are as strict as the chunk bodies.
        let open = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        for bad in ["2\nab\r\n", " 2\r\nab\r\n", "2 \r\nab\r\n", "\t2\r\nab\r\n", "2\r\r\nab\r\n", "2\rX\r\nab\r\n", "\r\n", ";x\r\n",
                    "0x2\r\nab\r\n", "-2\r\n", "+2\r\n", "\u{FF12}\r\nab\r\n", "1000000000000000\r\n", "2;a\nb\r\nab\r\n",
                    "0\n", "0\n\n", "0\r\n\n", "0\r\nno colon\r\n", "0\r\n: no name\r\n", "0\r\nbad name: x\r\n", "0\r\nname : x\r\n", "0\r\n folded: x\r\n", "0\r\n\u{E9}: x\r\n", "0\r\nA: b\n\r\n", "0\r\nA: \rb\r\n\r\n"] {
            check("bad framing \(bad.debugDescription) at every split", everySplit(bytes(open + bad)).allSatisfy { $0.error != nil })
        }
        for bad in ["Content-Length: x", "Content-Length: -1", "Content-Length: +5", "Content-Length: 5x", "Content-Length:", "Content-Length: 0x5",
                    "Content-Length: 5 5", "Content-Length: 5, 6", "Content-Length: 5,", "Content-Length: 5\r\nContent-Length: 6",
                    "Content-Length: 99999999999999999999", "Content-Length: \u{FF15}", "Content-Length : 5", "Content-Length: 5\r\nTransfer-Encoding: chunked",
                    "Transfer-Encoding: gzip, chunked", "Transfer-Encoding: identity", "Transfer-Encoding:", "Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked",
                    "no colon", "bad name: x", " folded: x", ": x"] {
            check("bad head \(bad.debugDescription) at every split", everySplit(bytes("HTTP/1.1 200 OK\r\n" + bad + "\r\n\r\nhello")).allSatisfy { $0.error != nil && $0.body.isEmpty })
        }
        check("the same content-length twice", everySplit(bytes("HTTP/1.1 200 OK\r\nContent-Length: 5\r\nContent-Length: 5\r\n\r\nhello")).allSatisfy { $0.error == nil && $0.ended })
        check("the zero chunk alone has not ended", everySplit(bytes(open + "0\r\n")).allSatisfy { $0.error == nil && !$0.ended })
        check("an unfinished trailer has not ended", everySplit(bytes(open + "0\r\nA: b\r\n")).allSatisfy { $0.error == nil && !$0.ended })
        check("final CRLF ends", everySplit(bytes(open + "2\r\nab\r\n0\r\n\r\n")).allSatisfy { $0.error == nil && $0.ended && $0.body == Data(bytes("ab")) })
        check("trailers then CRLF end", everySplit(bytes(open + "0;x=y\r\nA: b\r\nC: d\r\n\r\n")).allSatisfy { $0.error == nil && $0.ended })
        check("trailers too long", run([bytes(open + "0\r\n" + String(repeating: "A: b\r\n", count: 4000))]).error != nil)
        check("size line too long", run([bytes(open + "2;" + String(repeating: "x", count: 5000))]).error != nil)
        check("exact CRLF after chunk at every split", everySplit(bytes(chunkHead + "\r\n0\r\n\r\n"))
            .allSatisfy { $0.error == nil && $0.body == Data(bytes("ab")) && $0.ended })

        // 401 and 500, with bodies.
        r = run([bytes("HTTP/1.1 401 Unauthorized\r\nContent-Length: 2\r\n\r\n{}")])
        check("401", r.error == nil && r.head?.status == 401 && r.body == Data(bytes("{}")) && r.ended)
        check("500 at every split", everySplit(bytes("HTTP/1.1 500 Internal Server Error\r\ncontent-length: 0\r\n\r\n"))
            .allSatisfy { $0.error == nil && $0.head?.status == 500 && $0.body.isEmpty && $0.ended })
        r = run([bytes("HTTP/1.0 204\r\n\r\n")])
        check("status line without a reason", r.error == nil && r.head?.status == 204)
        r = run([bytes("ICY 200 OK\r\n\r\n")])
        check("not HTTP", r.error != nil)
        r = run([bytes("HTTP/1.1 20 OK\r\n\r\n")])
        check("two-digit status", r.error != nil)

        // No framing: the body passes through until the connection closes; Content-Length ends it.
        let raw = bytes("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n") + sseBytes
        allGood = true
        for result in everySplit(raw) where !(result.error == nil && result.body == Data(sseBytes) && !result.ended) {
            allGood = false
        }
        check("passthrough at every split", allGood)
        r = run([bytes("HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhel"), bytes("loEXTRA")])
        check("content-length", r.error == nil && r.body == Data(bytes("hello")) && r.ended)

        // The head is capped at 16 KB, terminator included.
        let filler = String(repeating: "a", count: HTTPStreamDecoder.maxHeadBytes)
        r = run([bytes("HTTP/1.1 200 OK\r\nX-Big: " + filler)])
        check("oversized head without its end", r.error != nil)
        r = run(bytes("HTTP/1.1 200 OK\r\nX-Big: " + filler + "\r\n\r\n").map { [$0] })
        check("oversized head byte by byte", r.error != nil && r.head == nil)
        let prefix = "HTTP/1.1 200 OK\r\nX-Fit: "
        let exact = prefix + String(repeating: "b", count: HTTPStreamDecoder.maxHeadBytes - prefix.utf8.count - 4) + "\r\n\r\n"
        r = run([bytes(exact)])
        check("head of exactly 16 KB", r.error == nil && r.head?.status == 200)
        let over = prefix + String(repeating: "b", count: HTTPStreamDecoder.maxHeadBytes - prefix.utf8.count - 3) + "\r\n\r\n"
        r = run([bytes(over)])
        check("head one byte over", r.error != nil)

        if failed > 0 {
            print("\(failed) failed")
            exit(1)
        }
        print("HTTPStreamDecoder: all checks passed")
    }
}
