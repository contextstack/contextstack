# Remote Director CLI

Repoint an isolated install at a fake Director and verify that the running node listener is
restarted with the new receiver configuration. Verify that the CLI refuses missing and
mismatched client credentials and uses only the token obtained by pairing at the new origin.
Check that an MCP session retries an unreachable Director and that a legacy pairing
records its first verified installation ID and refuses a later mismatch.
