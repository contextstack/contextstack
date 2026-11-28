---
host_only: requires applying a fresh macOS Seatbelt profile and binding fake localhost listeners
---

# Land-check sandbox

Run a hostile child under the rendered Seatbelt profile. It must be able to
write only to its granted build directories, use a random localhost port and
use Unix sockets under its short private TMPDIR. It must be denied writes to HOME and the
main checkout, reads of stand-in credentials, and access to reserved ports,
external IP addresses, and Unix sockets outside TMPDIR.

Hard links work within TMPDIR and scratch. Linking a read-only or protected
file into them, or linking anywhere else, is refused. The child can query its
own processes and not the host process that started it.
