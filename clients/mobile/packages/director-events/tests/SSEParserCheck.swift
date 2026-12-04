// Checks SSEParser on its own (Swift can't run in Pest). From packages/director-events:
//   swiftc -parse-as-library -o /tmp/sse-check resources/ios/SSEParser.swift tests/SSEParserCheck.swift && /tmp/sse-check
// It lives outside resources/ios so the iOS build never copies it.
import Foundation

var failed = 0

func check(_ what: String, _ ok: Bool) {
    if !ok {
        failed += 1
        print("FAIL: \(what)")
    }
}

func parse(_ chunks: [String]) -> (SSEParser, [SSEMessage]) {
    var parser = SSEParser()
    var all: [SSEMessage] = []
    for chunk in chunks {
        all += parser.feed(Data(chunk.utf8))
    }
    return (parser, all)
}

@main
struct SSEParserCheck {
    static func main() {
        // The Director's opening, with its retry and a ping comment.
        var (parser, messages) = parse(["retry: 2000\n\nevent: hello\ndata: {\"revision\": 41}\n\n: ping\n\n"])
        check("retry is read", parser.retryMs == 2000)
        check("hello is one event", messages == [SSEMessage(event: "hello", data: "{\"revision\": 41}", id: nil)])

        // A change with an id, split across chunks mid-line and mid-CRLF.
        (parser, messages) = parse(["id: 42\r\nevent: cha", "nge\r\ndata: {\"kind\":", "\"job\"}\r", "\n\r\n"])
        check("chunked CRLF change", messages == [SSEMessage(event: "change", data: "{\"kind\":\"job\"}", id: "42")])

        // Multi-line data joins with \n; no event name means "message"; bare CR line endings.
        (parser, messages) = parse(["data: a\rdata:b\r\r"])
        check("multi-line data", messages == [SSEMessage(event: "message", data: "a\nb", id: nil)])

        // A frame without data dispatches nothing; a bad retry is ignored; unknown fields are ignored.
        (parser, messages) = parse(["event: nothing\n\nretry: 2s\nfoo: bar\n\n"])
        check("no data, no event", messages.isEmpty)
        check("bad retry ignored", parser.retryMs == nil)

        // Multi-byte text survives a chunk boundary inside a character.
        let bytes = Array("data: \"café\"\n\n".utf8)
        var split = SSEParser()
        var out = split.feed(Data(bytes[0..<10]))
        out += split.feed(Data(bytes[10...]))
        check("utf-8 across chunks", out == [SSEMessage(event: "message", data: "\"café\"", id: nil)])

        // retry: clamped to 250...30000; digits too many for an Int clamp too, and never trap.
        (parser, _) = parse(["retry: 10\n\n"])
        check("retry 10 clamps to 250", parser.retryMs == 250)
        (parser, _) = parse(["retry: 99999999999999999999\n\n"])
        check("retry past Int clamps to 30000", parser.retryMs == 30000)
        (parser, _) = parse(["retry: 9223372036854775807\n\n"])
        check("retry Int.max clamps to 30000", parser.retryMs == 30000)
        (parser, _) = parse(["retry: 45000\n\n"])
        check("retry 45000 clamps to 30000", parser.retryMs == 30000)

        // A line over the cap: the parser overflows and takes nothing more, even a good event after it.
        let mib = SSEParser.maxLineBytes
        var long = SSEParser()
        var got = long.feed(Data("data: ".utf8))
        got += long.feed(Data(repeating: 0x61, count: mib))
        check("line over the cap overflows", long.overflowed && got.isEmpty)
        got += long.feed(Data("\n\ndata: {}\n\n".utf8))
        check("nothing after an overflow", got.isEmpty)

        // A line exactly at the cap is fine.
        var edge = SSEParser()
        got = edge.feed(Data("data: ".utf8) + Data(repeating: 0x61, count: mib - 6) + Data("\n\n".utf8))
        check("line at the cap is read", !edge.overflowed && got.count == 1 && got.first?.data.utf8.count == mib - 6)

        // An event over the cap from many short data lines (no single line is long).
        var big = SSEParser()
        let line = Data(("data: " + String(repeating: "b", count: 1000) + "\n").utf8)
        got = []
        for _ in 0..<1100 {
            got += big.feed(line)
        }
        got += big.feed(Data("\n".utf8))
        check("event over the cap overflows", big.overflowed && got.isEmpty)

        // Events before the overflow in the same feed are still answered.
        var mixed = SSEParser()
        got = mixed.feed(Data("data: 1\n\ndata: ".utf8) + Data(repeating: 0x61, count: mib))
        check("events before an overflow survive", mixed.overflowed && got == [SSEMessage(event: "message", data: "1", id: nil)])

        if failed > 0 {
            print("\(failed) failed")
            exit(1)
        }
        print("SSEParser: all checks passed")
    }
}
