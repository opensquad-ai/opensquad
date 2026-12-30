# Playwright UI smoke (nexuschat-pro)

Critical-path browser tests for OpenSquad Web UI. **Not** the same as Python
`playwright` used by websearch / MCP.

## Prerequisites

1. Gateway is running and serving the built (or packaged) UI:

   ```bash
   # from repo root
   uv run opensquad start
   ```

   Default UI: `http://127.0.0.1:9555`

2. Use a dedicated test account on an isolated gateway. Set `E2E_EMAIL` and
   `E2E_PASSWORD` in the process environment. The credentials have no defaults.
   Set `E2E_BASE_URL` to select the gateway. Its default is `http://127.0.0.1:9555`.
   The multi-turn test sends real prompts. Point it at a test agent with
   `E2E_AGENT_ID` or `E2E_AGENT_NAME` and a controlled model.

3. Install browser once:

   ```bash
   cd src/opensquad/gateway/nexuschat-pro
   npm install
   npx playwright install chromium
   ```

## Run

```bash
cd src/opensquad/gateway/nexuschat-pro
npm run e2e:smoke          # @smoke tagged tests only
npm run e2e                # all e2e specs
```

## What is covered

1. **Login** — AuthScreen → chat list visible
2. **Enter group** — open first group (or create one if empty) → chat window visible

3. **Multi-turn chat** — create a conversation and verify agent responses.
   Override the prompts with pipe-separated `E2E_MESSAGES` and set `E2E_TURNS`.

## CI note

These tests are **not** wired into GitHub Actions yet — they require a live
Gateway. Run locally before release when touching auth / group chat UI.
