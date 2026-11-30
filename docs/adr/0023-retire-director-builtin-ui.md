# 0023 — Retire the Director's built-in browser UI

Status: Accepted
Date: 2026-11-29
Supersedes: 0022

## Context

The embedded UI of ADR 0022 only works for someone on the Director's own machine. The owner decided on 2026-11-29
that the desktop app and the command-line tools come first, and that everything the built-in UI did must be possible
from them, including with a remote Director. Pairing a client matters most and must work from the command line.

## Decision

Remove the `/ui/` routes, their assets, the browser login codes and cookie sessions, and `cs-director ui-link`.
Add `cs pair`, a client of the Client API's pairing routes. `cs ui` was removed in 0.4.
`cs init` and `cs lead create` name the desktop app and `cs pair`.

| Built-in UI capability | Where it lives now |
|---|---|
| Log in (`cs ui`, `cs-director ui-link`, one-time URL) | Desktop app: connects by itself on the Director host. Elsewhere `cs pair NAME`, then address and code in Settings |
| Pair a device, local or remote Director | `cs pair NAME`; also the desktop app's Devices page, `cs device pair NAME` and `cs-director pair NAME` on the host |
| Give a remote command line a credential | `cs pair --accept CODE --director URL` |
| Log out, end a session | `cs device list` and `cs device revoke ID` on the host; the desktop app's Devices page and Forget this device |
| First run: welcome conversation | Still created by `cs init`; read it in the desktop app |
| First run: opening the new hosted lead | Desktop app; `cs lead create` prints the welcome reply |
| Status: machines | Desktop app (Fleet); `cs status` and `cs doctor` on a machine; `cs mcp` |
| Status: recent jobs | Desktop app; `cs jobs` (this machine); `cs mcp` `list_tasks` (the Director) |
| List and read conversations, live replies | Desktop app |
| Start a conversation, pick a model, post a turn | Desktop app |

No new command lists jobs or conversations: neither was available only in the built-in UI.

## Consequences

Reading and writing conversations from a terminal is not offered; it needs the desktop or phone app. The desktop
app is a separate download, so a fresh install has no screen until it is installed. The `ui_codes` and
`ui_sessions` tables stay in the schema, unread, so that existing databases and a release rollback keep working.
Old `/ui/` addresses are refused like any unknown route.
