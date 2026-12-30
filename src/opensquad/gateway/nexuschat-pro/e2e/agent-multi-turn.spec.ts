import { expect, test, type Page } from '@playwright/test';
import { clearSession, loginAsSmokeUser } from './helpers';

const AGENT_ID = process.env.E2E_AGENT_ID;
const AGENT_NAME = process.env.E2E_AGENT_NAME;
const TURNS = Number(process.env.E2E_TURNS || '2');
const MESSAGES = (
  process.env.E2E_MESSAGES ||
  '你好，请简单介绍一下你自己，不要使用工具。|记住你刚才说的，然后回答：2+2等于多少？不要使用工具。'
).split('|');

type WsFrame = {
  ts: number;
  type: string;
  sid?: string;
  content?: string;
};

function recordWsFrames(page: Page, frames: WsFrame[]) {
  page.on('websocket', (ws) => {
    ws.on('framereceived', (event) => {
      const payload = event.payload;
      if (typeof payload !== 'string') return;
      try {
        const data = JSON.parse(payload);
        if (!data || typeof data.type !== 'string') return;
        frames.push({
          ts: Date.now(),
          type: data.type,
          sid: data.sid || data.session_id || undefined,
          content: typeof data.content === 'string' ? data.content : undefined,
        });
      } catch {
        /* non-JSON ping/frame */
      }
    });
  });
}

async function waitForNewFinal(frameBaseline: number, frames: WsFrame[], timeoutMs = 120_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const finals = frames.filter(
      (f) => f.ts >= 0 && f.type === 'message' && f.content && f.content.trim().length > 0,
    );
    if (finals.length > frameBaseline) {
      return finals[finals.length - 1];
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error(`No new final message after ${timeoutMs}ms (baseline=${frameBaseline})`);
}

test('Agent new session + multi-turn chat', async ({ page }) => {
  test.setTimeout(300_000);
  const wsFrames: WsFrame[] = [];
  const timeline: Array<{ event: string; ms: number; detail?: string }> = [];
  const mark = (event: string, detail?: string) => {
    timeline.push({ event, ms: Date.now(), detail });
    console.log(`[E2E_TIMELINE] ${event} ${detail || ''}`);
  };

  recordWsFrames(page, wsFrames);
  await clearSession(page);
  mark('login_start');
  await loginAsSmokeUser(page);
  mark('login_done');

  const agents = page.getByTestId('contacts-rail-agent-row');
  const shortcut = AGENT_ID
    ? page.locator('[data-testid="contacts-rail-agent-row"][data-agent-id=' + JSON.stringify(AGENT_ID) + ']').first()
    : (AGENT_NAME ? agents.filter({ hasText: AGENT_NAME }) : agents).first();
  await expect(shortcut).toBeVisible({ timeout: 30_000 });
  mark('agent_shortcut_visible');
  await shortcut.click();

  const code = page.getByText('Code', { exact: true }).filter({ visible: true }).first();
  if (await code.isVisible()) await code.click();
  const newSession = page.getByText(/^(新建对话|New conversation|New chat)$/i).filter({ visible: true }).first();
  await expect(newSession).toBeVisible({timeout: 30_000});
  await newSession.click();
  mark('new_session_clicked');
  const composer = page.locator('textarea:visible').first();
  await expect(composer).toBeVisible({timeout: 30_000});

  await expect(composer).toBeEnabled({ timeout: 30_000 });

  for (let i = 0; i < Math.min(TURNS, MESSAGES.length); i++) {
    const message = MESSAGES[i];
    const frameBaseline = wsFrames.filter((f) => f.type === 'message' && f.content).length;
    mark(`turn_${i + 1}_send_start`);
    await expect(composer).toBeVisible({ timeout: 30_000 });
    await expect(composer).toBeEnabled({ timeout: 30_000 });
    await composer.fill(message);
    await composer.press('Enter');

    const finalFrame = await waitForNewFinal(frameBaseline, wsFrames);
    mark(`turn_${i + 1}_final_received`);

    const sendStart = timeline[timeline.length - 2].ms;
    const latency = finalFrame.ts - sendStart;
    console.log(`[E2E_TURN] turn=${i + 1} latency_ms=${latency} final_len=${finalFrame.content?.length || 0}`);

    // Let streaming/workflow settle before the next turn.
    await page.waitForTimeout(1500);
  }

  const finalMessages = wsFrames.filter((f) => f.type === 'message' && f.content);
  console.log(`[E2E_RESULT] turns=${Math.min(TURNS, MESSAGES.length)} final_messages=${finalMessages.length}`);
  console.log(`[E2E_TIMELINE_JSON] ${JSON.stringify(timeline)}`);
  expect(finalMessages.length).toBeGreaterThanOrEqual(Math.min(TURNS, MESSAGES.length));
});
