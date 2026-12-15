# Getting started with ContextStack

This page walks you from zero to your first chat on an Apple Silicon Mac. For caveats and security notes, read [known issues](alpha-known-issues.md) first.

## Before you start

- **Mac:** Apple silicon (M1 or later). Intel Macs are refused by the installer.
- **Coding agent:** Install at least one CLI and sign in before or during setup. `cs init` looks for:
  - **Claude Code** (`claude`) — sign in with `claude`, then `/login`
  - **Codex** (`codex`) — `codex login`
  - **Gemini CLI** (`gemini`) — Individual accounts require Antigravity (`agy`), but Google Cloud project users can select Gemini CLI explicitly with `cs init --agent gemini`.
  - **Cursor** (`cursor-agent`) — `cursor-agent login`
  - **OpenCode**, **Pi**, **Goose**, and **Grok** are reported too; the first job uses Claude, Codex, Cursor, Antigravity, Pi, Goose, or Grok when signed in
- **Disk:** At least about **2 GB** free where `~/.contextstack` will live (the installer checks this).
- **Tools:** `curl` and `shasum` (or `sha256sum`) on your PATH.

## Install

Install the latest stable release:

```sh
curl -fsSL https://github.com/contextstack/contextstack/releases/latest/download/install.sh | sh
```

To install a pre-release such as a release candidate, use the `latest` channel:

```sh
curl -fsSL https://github.com/contextstack/contextstack/releases/download/channel-latest/install.sh | sh -s -- --channel latest
```

Releases are fetched from GitHub. The installer does not use `sudo` and does not send telemetry.

You should see named stages: **Checking release…**, **Downloading ContextStack** *version*, **Verifying…**, **Installing…**, then `cs init` runs automatically. The installer reports the activated release, any missing optional runtimes, and the services configured by setup. Pass `--json` to see the full activation record.

If you need a coding agent, the installer prints the next step and exits successfully. Standalone `cs init` still returns a nonzero exit status when it cannot complete the first job.

`cs` is linked under `~/.local/bin`; new shells pick it up if that directory is on your PATH.

## `cs init`

Run `cs init` yourself if you installed without the full pipe, or to retry after a partial run. Each stage prints its name and how long it took:

1. **Disk encryption** — if FileVault is off, one warning line and how to turn it on (API keys and tokens are plain files under `~/.contextstack`; `--verbose` explains).
2. **Agents** — lists each CLI as found, signed in, or not; in a terminal it can offer to start login for Claude, Codex, Cursor, Antigravity, or an explicitly selected Gemini CLI. Otherwise it prints `To sign in later, run: …` using each tool’s real command.
3. **Services** — registers this Mac as a machine of your Director, and starts the local Director, gateway and machine services.
4. **First job** — sends a one-line hello through the first signed-in agent the gateway can run; on success it saves that agent as your default.
5. **Welcome** — creates a “Welcome to ContextStack” conversation and tells you to open the desktop app.

A successful run ends with:

```text
ContextStack is ready.
Open the ContextStack desktop app. On this Mac it connects by itself; to pair another device, run: cs pair <name>
Later: cs lead create sets up the hosted lead · cs doctor checks for problems
```

Add `--verbose` to see service details, the Director's address and your release id.

No signed-in agent? Use a provider API key instead: `cs init --api-key PROVIDER` (anthropic, openai, groq, together, lambda, openrouter, gemini).

Register your project before starting a task lane: `cs repo add ~/path/to/project`. This uses its current branch; `--gate CMD` adds a landing check (default: repo commit hooks only). `cs repo list` shows local repos; the lead sees machine reports through `list_repos`.

To clone and register a project in one step, run `cs repo add --clone URL DIR`. Use `--branch BRANCH` to select a branch and `--name NAME` to override the project directory name used for registration. The destination must be absent or empty.

Set your repository preferences in `settings.json` beside the repos file. The default is
`~/.contextstack/config/settings.json`. If you set `CS_CONFIG_ROOT`, use that directory.
If you set `CS_REPOS_FILE`, use the directory containing that file.

- `repo_layout` defaults to `"project"`. Clones store Git data in `DIR/.bare` and check out the selected branch in `DIR/<branch>`, so lane worktrees stay inside `DIR`. Set it to `"sibling"` to clone a plain checkout into `DIR` and put lanes alongside it. Either setting allows you to register an existing checkout with `cs repo add PATH`.
- `projects_root` is unset by default, so cloning requires `DIR`. Set it to a path such as `"~/src"` to allow `cs repo add --clone URL` to derive a project directory from the remote repository name.

To prepare each new lane, edit the repo's entry in `~/.contextstack/config/repos.json` (or the file selected by
`CS_CONFIG_ROOT` or `CS_REPOS_FILE`). Set `lane_setup` to a list of argument arrays. ContextStack runs them
on the host in order from the new worktree before any agent or check starts. Each command has five minutes
to complete. Output is recorded in `lane-setup.log`.
Gitignored setup files stay out of lane commits and are allowed when landing.

Lane agents and checks can read Git history and edit working files. ContextStack stages and commits
a passing writer’s changes on the host. Failed or timed-out runs leave edits in the worktree for retry.
Resolve any staged-only work from older runs before reusing a lane.

The repository’s Git directory is read-only in the sandbox. Staging, committing, switching branches,
fetching into this repository, installing hooks, and updating submodules or Git configuration can fail.
Builds can use private caches and create independent test repositories in the worktree or scratch directory.

Adding `lane_setup` does not affect existing lanes. When recreating a lane's worktree, ContextStack
skips setup if the branch isn't at main's current commit. Each run note flags the skip until setup
succeeds, you remove the lane or its setup configuration, or you clear the warning by hand.
After reviewing the code and running the commands in the lane, delete its `setup-skipped` file to clear
the warning: `DIR/.bare/cs-lanes/<lane>/setup-skipped` for a project made with `cs repo add --clone`, or
`.git/cs-lanes/<lane>/setup-skipped` in an ordinary main checkout.

**Setup commands run as you on the host, outside the sandbox.** The environment is cleaned and
excludes your SSH agent and user Git configuration. Commands can still read files in your home
directory, including credential files. Only run setup commands and project scripts you trust.

ContextStack copies dependencies only for its own `clients/web` layout. It does not copy your
project's `vendor` or `node_modules`. Install dependencies before running commands that need them.

```json
{
  "my-laravel-app": {
    "path": "/path/to/my-laravel-app",
    "branch": "main",
    "lane_setup": [
      ["cp", "-n", ".env.example", ".env"],
      ["composer", "install", "--no-interaction"],
      ["php", "artisan", "key:generate", "--force"],
      ["touch", "database/database.sqlite"]
    ]
  }
}
```

## Your first conversation

Open the **ContextStack desktop app** (a separate download; see [desktop app](desktop-app.md)). On the Mac where you ran `cs init` it connects by itself. In **Conversations**, your “Welcome to ContextStack” thread is in the list; use **New conversation**, pick a **Model**, add an optional first message, and send.

## Pair another device

The desktop app on another computer, or the phone app, pairs with a one-time code:

```sh
cs pair my-laptop
```

It prints the code, the Director address and a `contextstack://pair` link. In the desktop app, open **Settings** and enter the address and code. On the phone, enter the same two, or scan the QR code shown under **Devices** in the desktop app. A code works once, for 10 minutes. `cs device list` and `cs device revoke ID` (on the Director host) show and remove paired devices.

Another device must be able to reach the address. The Director listens only on `127.0.0.1` by default; to serve other devices, give it a Tailscale address as well ([Director install](../../director/README.md#install-it-as-a-service)), or set an advertised URL in the desktop app's Settings. `cs pair NAME --url ADDRESS` names the address for one code.

### When the Director is on another machine

To keep your installation and its history when changing hosts, follow
[Move the Director to another machine](../../director/README.md#move-the-director-to-another-machine).

`cs pair` asks the Director this machine is configured for. To give this command line its own credential, run `cs pair laptop-cli` on the Director host, then on this machine:

```sh
cs pair --accept CODE --director http://director-host:8780
cs pair my-phone --director http://director-host:8780
```

Pairing saves the credential and Director origin in `~/.contextstack/config/client-credential.json`. CLI commands use it automatically for that origin. You can leave out `--director` when this machine is a node of that Director.

### Seeing machines, jobs and conversations

- **Desktop app** — machines, jobs and conversations, local or remote, and sending messages.
- **`cs status`** and **`cs doctor`** — this machine's services and problems. **`cs jobs`** — jobs this machine is running or queueing.
- **`cs mcp`** — the Director's tasks and jobs as tools for a lead agent (`list_tasks`). For a remote Director, pair the CLI and pass `--director` if the node configuration does not already name it.

## Optional next steps

- **`cs lead create`** — starts the hosted lead: a Director conversation with the shipped lead bundle, a scoped credential on disk, and usually a welcome message and reply. Continue it in the desktop app.
- **Task lanes** — a task together with its lane (an isolated git branch and worktree); **land** the result with `cs land REPO LANE` after the check passes.
- **`cs doctor`** — problems seen so far, each with a one-line fix.
- **`cs update`** — install a newer release from the same channel as `install.sh` (stable by default).

## If something goes wrong

Run **`cs doctor`**, then **`cs logs`** on a service name (`director`, `gateway`, `node`, …) for recent output. `cs release list` shows your release id.
Read [known issues](alpha-known-issues.md) for current limitations and where to report problems (include doctor output and relevant logs).
