# Agent Web shared browser

From chat, choose **Code** or **Work**. The app opens your current agent contact or the agent you previously selected. On first use it opens the only ready agent, if there is just one. If the agent list appears, select the agent you want to work with.

Open **Browser → Shared browser** in the workspace. This view follows the active tab and starts read-only. **Personal browser** uses separate browsing state. The agent cannot see your activity in the personal view.

If you started the task with [opensquad code](cli_code.md), connect both clients to the same gateway and select the same agent. Separate conversations share that agent’s default built-in browser. Specifying another browser session or launching a separate browser opens a different view.

## Working on the same page

1. Ask the agent to use its built-in browser, or click **Take control** and enter an HTTP or HTTPS address.
2. While you have control, built-in browser tools and integrated Playwright calls pause. Click a field to type, paste or use keyboard shortcuts. Enter credentials on the website and keep them out of chat.
3. Scroll using the wheel or a swipe. Use the tab strip, zoom, full screen or **Fit page layout to panel**. Fitting the layout changes the actual shared viewport. This size persists after handback. Use the same button to restore desktop size.
4. Leave sensitive pages before clicking **Hand back**. The agent must read the current page before acting. If its previous turn has finished, tell it what you completed and ask it to continue.

## Troubleshooting

- On a phone, tap a field and then the keyboard icon.
- Only one panel controls a page. Other panels stop showing the page during takeover. Choose **Resume control** after leaving the panel. If the network dropped, allow up to 30 seconds to reclaim control. A disconnect leaves automation paused.
- Navigation, tab changes and layout changes invalidate input for the previous view. Check what happened before resubmitting a form after a connection error.
- If the session already has a desktop window, the panel stays read-only. Interact in that window. New panel sessions run in the background.
- Control applies to this shared session's built-in tools and integrated Playwright calls. It does not pause the entire agent or govern unrelated desktop applications or independent browsers. The agent can access visible content and use the logged-in session after handback.
