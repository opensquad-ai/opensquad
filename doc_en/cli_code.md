# Terminal chat with opensquad code

Run `opensquad code` in your project directory. To choose an agent, replace `my-agent` in `opensquad code my-agent` with its name or ID. Use `/agent` if there is no configured default. On first use, a Chinese system locale selects Chinese. Choose `/language zh` or `/language en` to save a preference.

If the workspace has no web users, follow the first-run prompt to register. Starting the gateway no longer creates a preset web login or resets existing passwords. An account created by an older version remains in place. Check for any such accounts and change default passwords.

## Writing a message

| Action | Keys and behavior |
|---|---|
| Send | Press Enter. If a Windows IME commits text just after the keypress, review the draft and press Enter again. |
| Insert a newline | Press Ctrl+J. Shift+Enter and Alt+Enter also work in terminals that report them separately. |
| Submit immediately | Press Ctrl+Enter if your terminal recognizes it. Only committed text is submitted. |
| Paste multiple lines | Use your terminal's paste command. Edit the pasted block before sending. Indentation and internal blank lines are preserved. A leading `/` or `+` in a multiline prompt is treated as text. |
| Recall history | Press ↑ on the first visual line or ↓ on the last. Inside a multiline draft, the arrows move the cursor. Returning to the newest entry restores your draft. |
| Answer a decision | Select with ↑↓ and Enter or type a valid option number. Esc declines or ignores the request. Your draft returns when all pending decisions are resolved. |

The last 500 ordinary entries are saved locally in `~/.opensquad/tui_input_history`. Open terminals keep their own recall lists and merge entries on disk in the background. New terminals load the saved history. Password and provider key fields mask input and skip this history. Keep credentials out of normal messages.

## Working directory and local records

Start `opensquad code` in the project folder. With a loopback gateway, interactive chat and `-m` wait for the gateway to confirm the launch directory for that session. Single-message mode prints the directory on stderr so scripts can read the answer on stdout. If confirmation fails, check that the agent can access the folder before retrying. Remote agents use a server-side workspace. Sign in to the target gateway again after switching host, scheme, port or deployment path.

Set these environment variables before starting the relevant process.

| Variable | Behavior |
|---|---|
| `OPENSQUAD_CLI_HISTORY_LIMIT` | Maximum local input history entries, up to 500 by default. Set to `0` to disable local history reads and writes. |
| `OPENSQUAD_RECALL_LOG` | Applies to the agent process. The default `summary` omits query text and matched keywords. Use `off` to disable new entries or `full` for a temporary diagnostic session. |

In PowerShell, run `$env:OPENSQUAD_CLI_HISTORY_LIMIT = "0"` before `opensquad code` to disable new history entries. Existing records remain on disk. Agent session archives have separate settings. To check whether Playwright can launch Chromium locally, run `opensquad doctor` in the Python environment used by the launcher.

## Tool feedback

- Each tool row shows its target, status, duration and a short failure reason when available. Concurrent calls update their own rows even when results arrive out of order.
- Press **Ctrl+O** to toggle details. Previews are limited to 4,000 characters for arguments and 12,000 for output. Common credential formats are masked. Check for sensitive data before sharing a transcript.
- Press **Ctrl+X** to view shell or sub-agent output, ↑↓ to switch tasks, and Esc or Ctrl+X to return. Tasks appear when they emit output. Each task retains up to 2,000 recent lines and 131,072 characters. Very long lines are clipped. Scroll up to read earlier output without jumping to the bottom on new events.
- When a browser tool shows **User in control**, finish the manual step in the [Agent Web shared browser](shared_browser.md) and return control. **Page changed** means the agent needs to read the page again before clicking.
- A label such as `exit 7` is the process exit code. On Windows, non-ASCII CMD commands run in a temporary UTF-8 batch file. Use batch syntax for percent escapes or select PowerShell.

## Sessions and interruptions

The default terminal and `opensquad code -m` request an independent session. Opening the terminal keeps Agent Web on its existing conversation. Choose `/session` to browse conversations or `/session <ID>` to join an existing one. Messages and stop actions then target that session. Use `/new` to start another conversation and `/clear` to clear the display.

- Submit while the agent connects or runs a task. Prompts and their attachments are queued in order.
- Ctrl+C first copies a selection or clears the draft. With an empty editor and no selection, it stops the current session's task and holds the queue. The next submission combines held messages with your new text. Press Ctrl+C again within two seconds or press Ctrl+Q to quit.
- `/stop` stops the current task and discards queued messages. If sending has paused after a failure, Ctrl+R resumes the queue and `/stop` discards it.
- If sending fails before handoff, the original draft returns or stays in the queue when the editor is occupied. Sent messages that lack confirmation are never retried automatically. Check the session before resending.

## Scripts and compatibility

```sh
opensquad code my-agent -m "Summarize this project's directory structure"
opensquad code --help
```

Sign in with `opensquad login` before using `-m`. It does not prompt for credentials. Connection errors, unsuccessful session negotiation, agent errors and a 300-second wait without completion produce a nonzero exit status. A timeout may leave a task running remotely.

In a Windows checkout, use `Get-Command opensquad -All` to check for multiple installations. To run the project environment from the repository root, use `.\.venv\Scripts\opensquad.exe code`. A desktop build older than the terminal protocol files yields to the current Python package by default. Set `OPENSQUAD_SOURCE_MODE=1` to select the source explicitly.

A remote `--gateway` or another local port is contacted directly. The terminal leaves a different running stack in place. Use `--no-start` to connect to an existing OpenSquad gateway without trying to start local services.

Update the CLI, gateway and agent together. For shared browsing, also update the launcher and web frontend. If a terminal session is unconfirmed, restart the updated services or select an existing conversation with `/session <ID>` in interactive mode. The shortcuts in this guide apply to the default interface. The `--legacy` option opens the older shell.
