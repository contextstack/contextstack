// Checks ReplayCursor on its own (Swift can't run in Pest). From packages/director-events:
//   swiftc -parse-as-library -o /tmp/cursor-check resources/ios/ReplayCursor.swift tests/ReplayCursorCheck.swift && /tmp/cursor-check
import Foundation

@main
struct ReplayCursorCheck {
    static var failures = 0

    static func check(_ name: String, _ ok: Bool) {
        if !ok {
            failures += 1
            print("FAIL \(name)")
        }
    }

    static func main() {
        let url = "http://director.test/api/v1/client/events"
        var c = ReplayCursor()
        c.start(url: url, token: "a")
        check("starts without one", c.lastEventId == nil)
        c.connected()
        c.hello(replay: false)
        c.saw(id: "E1:7")
        c.saw(id: nil)
        c.saw(id: "")
        check("keeps the last id, opaque", c.lastEventId == "E1:7")
        for bad in ["E1:8\r\nX: y", "E1:8\n", "E1:8\r", "E1:8\0", "E1:\u{E9}"] {
            c.saw(id: bad)
            check("not kept: \(bad.debugDescription)", c.lastEventId == "E1:7")
        }

        // Background or a stop, then a start with the same URL and token: it resumes.
        c.start(url: url, token: "a")
        check("survives a restart", c.lastEventId == "E1:7")
        var other = c
        other.start(url: url, token: "b")
        check("another token forgets", other.lastEventId == nil)
        other.start(url: url, token: "a")
        check("going back does not bring it back", other.lastEventId == nil)
        other = c
        other.start(url: url + "2", token: "a")
        check("another URL forgets", other.lastEventId == nil)
        // The URL and token are not just glued together.
        other = ReplayCursor()
        other.start(url: "ab", token: "c")
        other.saw(id: "1")
        other.start(url: "a", token: "bc")
        check("URL and token are kept apart", other.lastEventId == nil)

        // reset: after a fresh hello the screens already reloaded; after a replay they have not.
        c.connected()
        c.hello(replay: false)
        check("reset after fresh does not reload again", !c.reset() && c.lastEventId == nil)
        c.saw(id: "E2:1")
        check("live events after reset move it on", c.lastEventId == "E2:1")
        c.connected()
        c.hello(replay: true)
        check("reset during replay reloads", c.reset() && c.lastEventId == nil)
        check("only once", !c.reset())
        c.connected()
        check("reset before hello does not reload", !c.reset())

        c.saw(id: "E2:9")
        c.forget()
        c.start(url: url, token: "a")
        check("an end forgets", c.lastEventId == nil)

        print(failures == 0 ? "ReplayCursor: all checks passed" : "ReplayCursor: \(failures) failed")
        exit(failures == 0 ? 0 : 1)
    }
}
