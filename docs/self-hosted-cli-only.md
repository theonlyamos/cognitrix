# Self-Hosted CLI-Only Deployment (Single-User VPS / Docker)

Cognitrix can run on a private Linux VPS or Docker host using **only** signed-in
coding-agent CLI harnesses (`claude-code`, `codex`, `copilot-cli`, `opencode`,
`antigravity-cli`) — no provider API keys required.

## Host CLI Authority Policy (Decision 2B)

Host CLI execution is governed by `signed_in_host_process_mode()`
(`cognitrix/tools/utils.py`):

| Condition | Result |
| --- | --- |
| Public share link or guest context | Always **`DENY`** |
| `COGNITRIX_ALLOW_HOST_CLIS=0` (`false` / `no` / `off`) | Always **`DENY`** (hard kill-switch) |
| `COGNITRIX_DESKTOP=1` or `COGNITRIX_ALLOW_HOST_CLIS=1` (`true` / `yes` / `on`) | **`TRUSTED_LOCAL`** (for signed-in user turns) |
| Single-user install with signup closed (SQLite user count `<= 1` and `COGNITRIX_ALLOW_SIGNUP` not truthy) | Auto-allows **`TRUSTED_LOCAL`** |
| Open signup (`COGNITRIX_ALLOW_SIGNUP=1`) or `> 1` registered users | Fail-closed **`DENY`** |

By default, Cognitrix closes public signup automatically after the first account
is created (unless `COGNITRIX_ALLOW_SIGNUP` is explicitly enabled). On a
single-user VPS, that means signed-in turns automatically receive
`TRUSTED_LOCAL` once you create your sole admin account — no extra environment
variable is required.

Use `COGNITRIX_ALLOW_HOST_CLIS=0` to disable host CLIs unconditionally, or
`COGNITRIX_ALLOW_HOST_CLIS=1` to force-enable them for signed-in turns when
needed (e.g., non-SQLite databases on a private single-owner deployment).

### Security Boundaries

- **Public share links & guest contexts always stay `DENY`**, even if
  `COGNITRIX_ALLOW_HOST_CLIS=1` is set.
- **Multi-user and open-signup deployments stay `DENY`** under Decision 2B. Do
  not set `COGNITRIX_ALLOW_HOST_CLIS=1` on a host with untrusted users — host
  CLIs execute as the engine OS user.
- **`ctx_...` API-key requests default to `DENY`**: API keys cannot escalate to
  host process authority unless the key is explicitly created with
  `allow_host_clis` enabled on a trusted host (where host CLIs are otherwise
  permitted by Decision 2B).
- **Unowned scheduler runs and read-only helpers stay `DENY`**.
- **Network exposure**: keep port `8000` behind TLS + authentication or on a
  private Tailscale tailnet (`docs/tailscale.md`); never expose the engine
  directly to the public internet without a reverse proxy.

---

## Signing Into the 5 CLI Harnesses on a Headless Linux VPS

Run every login command as the **same Linux user** that runs Cognitrix (e.g.,
`cognitrix` inside `Dockerfile.cli`, or your systemd service user) so credential
files land in that user's `$HOME`.

### 1. Claude Code (`claude-code`)

```sh
npm install -g @anthropic-ai/claude-code
claude
```

For headless SSH sessions without a local browser on the VPS:

- Follow the printed OAuth URL in your laptop's browser and paste the
  authorization code back into the terminal, **or**
- Generate a long-lived setup token on any machine with `claude setup-token`
  (`sk-ant-oat01-...`) and export `CLAUDE_CODE_OAUTH_TOKEN` (or save it in
  **Settings > Models and keys > Coding agent CLIs** for sandbox runs).

### 2. Codex (`codex`)

```sh
npm install -g @openai/codex
codex login --device-auth
```

Open the displayed verification URL in your local browser and enter the
one-time device code. (Alternatively, run `codex login` with SSH local port
forwarding `ssh -L 1455:127.0.0.1:1455 user@vps`.)

### 3. GitHub Copilot CLI (`copilot-cli`)

```sh
npm install -g @github/copilot
copilot login
```

`copilot login` uses GitHub's device code flow and works directly over headless
SSH. You can also authenticate headlessly with `COPILOT_GITHUB_TOKEN`.

### 4. OpenCode (`opencode`)

```sh
npm install -g opencode-ai
opencode auth login
```

Select your provider in the interactive terminal prompt to complete OAuth or
enter an API key. Credentials are stored under `~/.local/share/opencode` /
`~/.config/opencode`.

### 5. Antigravity CLI (`antigravity-cli`)

```sh
curl -fsSL https://antigravity.google/cli/install.sh | bash
agy
```

Ensure `~/.antigravity/bin` (or `/usr/local/bin`) is on `PATH`. Over SSH,
complete the browser sign-in flow using SSH port forwarding for the localhost
OAuth callback if prompted, or configure `GEMINI_API_KEY` for API-key mode.

---

## Using `Dockerfile.cli`

`Dockerfile.cli` extends the standard Cognitrix container with Node.js 22 and
build-time install hooks for all 5 CLI harnesses.

### Build

```sh
# All 5 CLIs (default)
docker build -f Dockerfile.cli -t cognitrix-cli .

# Subset of CLIs (skip unused ones to reduce image size)
docker build -f Dockerfile.cli \
  --build-arg INSTALL_NPM_CLIS="@anthropic-ai/claude-code @openai/codex" \
  --build-arg INSTALL_AGY=0 \
  -t cognitrix-cli .
```

### Run

Mount a persistent volume at `/home/cognitrix` so both Cognitrix state
(`~/.cognitrix`) and CLI sign-in directories (`~/.claude`, `~/.codex`,
`~/.copilot`, `~/.config/opencode`, `~/.local/share/opencode`, `~/.gemini`)
persist across restarts:

```sh
docker run -d \
  --name cognitrix \
  --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -v cognitrix-home:/home/cognitrix \
  cognitrix-cli
```

To explicitly lock down or enable host CLIs:

```sh
# Force off (kill-switch)
-e COGNITRIX_ALLOW_HOST_CLIS=0

# Force on (single-owner deployment)
-e COGNITRIX_ALLOW_HOST_CLIS=1
```

### Sign In Inside the Container

After the container starts, run the CLI login commands as the `cognitrix` user:

```sh
docker exec -it -u cognitrix cognitrix claude
docker exec -it -u cognitrix cognitrix codex login --device-auth
docker exec -it -u cognitrix cognitrix copilot login
docker exec -it -u cognitrix cognitrix opencode auth login
docker exec -it -u cognitrix cognitrix agy
```

### Optional: Authenticated Host-to-Sandbox MCP Bridge

When running sandboxed coding CLIs that need access to Cognitrix's MCP tools
from inside a Docker sandbox container, enable the authenticated bridge:

```sh
export COGNITRIX_SANDBOX_MCP_BRIDGE=1
# Optional overrides (defaults to Docker Desktop host.docker.internal or Linux bridge gateway):
# export COGNITRIX_SANDBOX_MCP_BRIDGE_BIND=172.17.0.1
# export COGNITRIX_SANDBOX_MCP_BRIDGE_HOST=172.17.0.1
```

Every non-loopback bridge enforces a random per-turn `Authorization: Bearer`
token in addition to the per-turn URL path token; requests without a matching
bearer token receive `401 Unauthorized`.
