import { expect, type Page } from '@playwright/test';

export const E2E_EMAIL = process.env.E2E_EMAIL || '';
export const E2E_PASSWORD = process.env.E2E_PASSWORD || '';

/** Clear browser state once, leaving refresh and reconnect tests meaningful. */
export async function clearSession(page: Page) {
  if (process.env.E2E_SAME_ORIGIN_ONLY === '1') {
    const origin = new URL(process.env.E2E_BASE_URL!).origin;
    await page.route('**/*', route =>
      new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    await page.routeWebSocket(url => url.host !== new URL(origin).host, socket => socket.close());
  }
  await page.goto('/');
  await page.evaluate(() => { localStorage.clear(); sessionStorage.clear(); });
}

export async function loginAsSmokeUser(page: Page) {
  if (!E2E_EMAIL || !E2E_PASSWORD) throw new Error('Set E2E_EMAIL and E2E_PASSWORD for an isolated test account.');
  await page.goto('/');
  await expect(page.getByTestId('auth-email')).toBeVisible({ timeout: 30_000 });
  await page.getByTestId('auth-email').fill(E2E_EMAIL);
  await page.getByTestId('auth-password').fill(E2E_PASSWORD);
  await page.getByTestId('auth-submit').click();
  // The account may restore Code mode from the host, even in a new browser context.
  const contacts = page.getByTestId('contacts-rail');
  const openChat = page.getByRole('button', { name: /^(聊天|Chat)$/i }).first();
  await expect(contacts.filter({ visible: true }).or(openChat).first()).toBeVisible({ timeout: 30_000 });
  if (!await contacts.isVisible()) await openChat.click();
  await expect(contacts).toBeVisible({ timeout: 30_000 });
}

export async function enterOrCreateGroup(page: Page) {
  const items = page.getByTestId('contacts-rail-group-row');
  if (!(await items.count())) {
    await page.getByTestId('contacts-rail-create').click();
    const field = page.getByTestId('contacts-rail-group-prompt').getByRole('textbox');
    await field.fill('e2e-' + Date.now());
    await field.press('Enter');
    await expect(items.first()).toBeVisible();
  }
  await items.first().click();
  await expect(page.getByTestId('chat-window')).toBeVisible({ timeout: 30_000 });
}
