# ContextStack known issues

**Install.** Follow [Getting started](getting-started.md) for the stable and release candidate install commands. Before downloading it checks your platform, free disk space and that curl is present; then it shows named stages with a progress bar and retries, picks the bundle for your CPU, checks the published SHA-256, unpacks into `~/.contextstack`, and runs setup. Re-running upgrades or repairs; it does not use `sudo` or phone home for telemetry (`cs/scripts/install.sh`).

**`cs init`.** After install, init warns if disk encryption is off, lists which coding-agent CLIs it can see and whether they look signed in, starts the local Director and model gateway as your user agents, and runs a tiny "hello" job through the first agent that passes its checks (it will try the next signed-in agent if one fails). It never asks about paid API keys; if no agent is signed in it prints one hint (`cs init --api-key PROVIDER`) (`cs/scripts/cs_init.py`).

**Conversations.** Use the desktop app, a separate download, or **client-web** (Laravel), the same pages in a browser: New conversation, model picker, streaming replies. client-web is not started by default; the release must include it and activation must pass `--serve-client-web` plus a local PHP 8.3+ (`cs/scripts/cs_init.py`, `clients/web/`). The Director has no browser UI of its own.

**Hosted lead (`cs lead create`).** Creates a Director conversation on your machine with the shipped lead bundle, mints a scoped credential, checks the chosen model is signed in (and can prompt you through that CLI's login), sends a welcome message, prints the reply, and tells you to open the conversation in the desktop app (`cs/scripts/cs_lead.py`).

**Task lanes.** A task with its lane: an isolated git branch and worktree. Jobs name `repo` and `lane`; your machine runs the agent in that worktree; **`cs land REPO LANE`** lands the lane's result on main after the repo's check passes (`cs/ops/bin/_lanes.py`, `cs/scripts/cs`). The hosted lead starts task lanes through **`cs mcp`** (`start_task`, etc.) when you use it from a configured lead session.

**Supported for first-time setup today: Apple Silicon Mac (macOS on `arm64`).**

- **Intel Mac:** the installer stops before downloading: "ContextStack's setup requires an Apple Silicon Mac (this Mac has an Intel processor)."
- **Linux:** the installer stops before downloading: "ContextStack's setup currently supports Apple Silicon Macs. Linux support is coming." Release tarballs exist for Linux, and `--force-platform` exists for developer test hosts only (`cs/scripts/install.sh`, `cs/scripts/_install_setup.py`).

## Security note

On macOS, agent tool calls run inside **Seatbelt** via `cs-sandbox`: deny-by-default file access with allow-lists rooted in your home directory, the workspace, policy-defined read paths, and named Unix sockets (for example the model gateway socket) (`sandbox/README.md`, `cs/policy/sandbox.json`).

That is **sandboxing on your Mac**, not a VM. A determined agent or a malicious repo may still reach data the policy allows, hit gaps we know about, or abuse your own login sessions.

Main open classes (from internal tracking; not exhaustive):

- **Secrets in git** (stash, tags, reflog) and **incomplete log redaction** for API keys and tokens.
- **Config files** agents were not meant to touch (many dotfiles and tool folders still readable).
- **Writable system temp areas** (`/private/tmp`, `/var/folders`) and some git internals.
- **Process and supervisor escapes** (detached children, some macOS spawn patterns) — accounting helps but does not fully confine a hostile process.
- **Land and review checks** still run tooling you did not write in contexts that assume you trust the lane output (`cs/ops/bin/_lanes.py`).
- **Credentials** for providers live as **plain files**, not the macOS Keychain (see below).

**Use ContextStack only on machines and repositories you trust**, with agent accounts you are willing to expose to automated tooling. Turn on **FileVault** (init checks it). Keep shared and production secrets out of the environments you use with ContextStack.

## Known rough edges

- **Pairing a phone from the command line** prints a code, address and link, but no QR code; the desktop app's Devices page shows one.
- **The desktop app takes the address and code** in Settings; it does not accept a pasted `contextstack://pair` link yet.
- **client-web** is optional in the bundle; PHP and extra activation flags are on you.
- **Task lanes and `cs land`** assume you review agent-written code; landing runs your repo's check (`cs/ops/bin/_lanes.py`).
- **Releases may be unsigned** when signing secrets are absent (see below).
- **No hosted account signup**; pairing or a local owner credential is the access model.

## Where keys live

Provider API keys and similar values go in **`~/.contextstack/credentials/<provider>`**, mode **0600**, when the gateway uses the file store (`CSGATEWAY_CREDENTIALS` empty or `file`). Init defaults activation to **`--credentials file`**, not Keychain (`gateway/src/credentials.rs`, `cs/scripts/cs_init.py`).

The machine's Director token and other install secrets are also **plain 0600 files** under `~/.contextstack` (init's FileVault warning). Encrypt the disk.

## Unsigned builds

CI signs and notarizes macOS bundles when Apple signing secrets are set. If they are missing, the bundle is marked **`signing.status: unsigned`** (`.github/scripts/sign-macos-bundle.py`).

- **`curl | sh` installs** normally do not set quarantine; Gatekeeper often stays out of the way.
- **Browser-downloaded** copies may be quarantined; macOS may show that the developer cannot be verified and block launch until you allow it in **Privacy & Security** (or remove quarantine yourself if you trust the file).
- Local check: `spctl -a -vvv -t install` on a binary may report rejection for unsigned builds.

## Landing checks

By default, **`cs land`** runs your repository's gate on the host with the owner's user privileges. `"land_check": "sandbox"` in the repo's entry in `~/.contextstack/config/repos.json` (or the file selected by `CS_REPOS_FILE`) opts it into the sandboxed land check, which runs the gate in a detached checkout under Seatbelt on macOS or bubblewrap on Linux. Before the check, it pre-fetches registry dependencies for each npm, Composer, uv and Cargo project it finds in the checkout (at most 20; ignored and installed folders are skipped), with install scripts off; the check has no network. `"land_prefetch"` in the same entry, a list such as `[{"kind": "npm", "path": "web"}]`, replaces discovery, and `[]` pre-fetches nothing. Dependencies from Git, files or URLs stop the land. A discovered Composer project that needs a private Composer repository is skipped and recorded, except in a folder where a build step runs. A sandboxed land stops if the sandbox cannot run. Unattended sandboxed lands that touch paths in the owner probe list also stop and request owner host probes.

After the pre-fetch and before the check, `"land_build"` in the same entry names npm scripts to run in the sandbox, offline and in the order listed; a failing step stops the land, and the land record lists each step and its result. Each `path` must be an npm project the pre-fetch covers, and `run` is a script name, not a shell command. ContextStack's own repo is:

```json
"land_build": [{"path": "clients/web", "run": "build"}]
```

Omit `land_build` or set it to `[]` to skip build steps. A step is skipped, and recorded as skipped, when its folder also has a Composer project and `composer`, `php` or `npm` is missing.

To return an opted-in repo to the host check, set `"land_check": "host"` or remove the key. An executable custom pre-commit hook requires host mode because only the ContextStack hook can skip a gate already run in confinement. `cs doctor` shows sandbox readiness, the probe list location, and each repo's effective mode, with the projects a sandboxed repo would pre-fetch and its build steps.

For now, review a task's changes before landing (`git diff main...lane/<name>` in the repository), especially in repositories whose checks run arbitrary scripts.

Report a problem with logs and what you expected: [GitHub Issues](https://github.com/contextstack/contextstack/issues)

Include `cs doctor` output, relevant `cs logs` lines, and your release id (`cs init` prints it).

### Opt a repo in

Edit the repo's entry in `repos.json` (use the object form), and give it a `gate`: a sandboxed land of another repo with no `gate` checks nothing.

```json
{"my-app": {"path": "/Users/me/src/my-app/main",
            "land_check": "sandbox",
            "gate": "php tests/run.php",
            "land_build": [{"path": ".", "run": "build"}]}}
```

Commit each project's lockfile beside its manifest, and write the gate to run offline, for example `npm test --offline`, `uv run --offline --frozen ...` or `cargo test --offline`. Composer installs without development dependencies (`--no-dev`), and npm, Composer and uv run no install scripts or source builds during the pre-fetch. Samples for each kind are in `tests/land-samples/`; on a host with network, `scripts/land-sample-validate` lands them through the installed release with a temporary HOME, repos file and state root.

### What is refused, and why

The pre-fetch runs on the host, outside the sandbox, on files the lane's author controls. So it downloads only pinned packages from known registries, and stops the land otherwise. The message names the project's path (`.` is the repo root) and says to use `land_check: host`.

| Refused | Why |
| --- | --- |
| npm dependencies or overrides that are Git URLs, `file:` or other paths, `link:`, `workspace:`, other URLs, or tags such as `latest`; a lockfile that is not version 3, or a package not pinned to `registry.npmjs.org` with an integrity hash (bundled packages are allowed) | The install would run Git or read host files, or fetch from an unknown server |
| `composer.lock` packages that are not ZIPs from GitHub or Flux | Same (the private-repository skip above is the one exception) |
| uv direct-URL requirements, `[tool.uv]` settings other than `package` and `python-preference`, and `uv.lock` packages not from PyPI | Same |
| `Cargo.lock` packages not from crates.io | Same |
| A symlinked manifest or lockfile, or a project path through a symlink | It could name a file outside the checkout |
| A checked-in `node_modules`, `vendor` or Cargo `target` where the pre-fetch puts its own | The check must use what the pre-fetch installed |
| More than 20 discovered projects | List the ones the check needs in `land_prefetch` |
| A `land_prefetch` project without its manifest and lockfile; a root `Cargo.toml` without `Cargo.lock` | There is nothing pinned to fetch |
| A malformed `land_prefetch` or `land_build` entry, an absolute or `..` path, a `run` that is not a bare script name, a repeated entry, or a build path that is not a pre-fetched npm project | The repo configuration is wrong |

Discovery does not treat any other manifest without a lockfile as a project: nothing is fetched for it, and a gate that needs its dependencies fails. List it in `land_prefetch` to get a refusal that names the missing file.

## Sources

- `cs/scripts/install.sh`, `cs/scripts/cs_init.py`, `cs/scripts/cs` — installation and platform gate
- `cs/scripts/cs_lead.py`, `cs/scripts/cs_mcp.py`, `cs/ops/bin/_lanes.py` — lead, MCP and task lanes
- `sandbox/README.md`, `gateway/src/credentials.rs` — confinement and credential storage
- `.github/scripts/sign-macos-bundle.py` — signing and unsigned releases
- `clients/web/` — desktop app and web UI
