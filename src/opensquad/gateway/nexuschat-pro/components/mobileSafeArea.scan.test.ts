// @vitest-environment node
/**
 * Static guard: fullscreen panels on a phone must clear the status bar.
 *
 * WHY THIS EXISTS
 * ---------------
 * `index.html` opts into `viewport-fit=cover` +
 * `apple-mobile-web-app-status-bar-style: black-translucent`, so on iOS the page
 * is laid out *under* the clock/battery. The app shell compensates with
 * `.mobile-safe-shell` (padding-top: safe-area + 10px), but any panel that is
 * `position: fixed; inset: 0` escapes that padding — it becomes its own
 * viewport-sized box starting at y=0.
 *
 * Reported 2026-10-31: "移动端 add model 点进去后全屏了，返回都点不了". The model
 * card page inside the settings modal renders a title row with ✕ / ← at the top
 * of exactly such a panel; on the phone that row sat behind 05:56, so the
 * controls existed but the status bar swallowed the taps.
 *
 * WHAT THIS FILE LOCKS
 * --------------------
 *   R1  the two safe-area utility classes exist and are phone-only
 *   R2  the settings shell (fullscreen below md) consumes the top inset
 *   R3  the model editor drawer (fixed inset-0 below md) consumes it too
 *   R4  the agent detail panel (fixed inset-0, fullscreen below md) consumes it
 *
 * Known limits: it checks the class is present on the panel, not the computed
 * padding — a `padding: 0 !important` in a later rule would still win.
 */
import { describe, expect, it } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(__dirname, '..');
const read = (rel: string) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

const HTML = read('index.html');
const SETTINGS = read(path.join('components', 'SystemConfigPage.tsx'));
const MODELS = read(path.join('components', 'ModelsPage.tsx'));
const AGENTS = read(path.join('components', 'AgentManagerPage.tsx'));

/** Class tokens of the first `className="…"` whose value starts with `prefix`. */
function tokensStartingWith(src: string, prefix: string): string[] {
  const i = src.indexOf(`className="${prefix}`);
  expect(i, `no className starting with "${prefix}"`).toBeGreaterThan(-1);
  const end = src.indexOf('"', i + 11);
  return src
    .slice(i + 11, end)
    .split(/\s+/)
    .filter(Boolean);
}

describe('mobile safe-area guard', () => {
  it('R1: the safe-area utilities exist and only apply below md', () => {
    expect(HTML, 'the .mobile-safe-shell utility is gone').toContain('.mobile-safe-shell {');
    expect(HTML, 'the safe-area utilities are no longer phone-scoped').toMatch(
      /@media \(max-width: 767px\) \{[\s\S]{0,400}\.mobile-safe-shell \{/,
    );
    // The inset variable itself has to be the real env() value, not a constant.
    expect(HTML, 'the top inset stopped reading env(safe-area-inset-top)').toMatch(
      /--mobile-top-inset:\s*calc\(env\(safe-area-inset-top/,
    );
    // Without viewport-fit=cover iOS does not report a non-zero inset at all.
    expect(HTML, 'viewport-fit=cover was dropped — the inset would always be 0').toContain(
      'viewport-fit=cover',
    );
  });

  it('R2: the fullscreen settings shell clears the status bar', () => {
    const shell = tokensStartingWith(SETTINGS, 'os-modal-shell');
    expect(shell, 'the settings shell lost its safe-area padding').toContain(
      'mobile-safe-shell',
    );
    // It must stay fullscreen below md — that is why it needs the inset.
    expect(shell, 'the settings shell is no longer fullscreen on a phone').toContain(
      '!rounded-none',
    );
  });

  it('R3: the model editor drawer clears the status bar', () => {
    const i = MODELS.indexOf('fixed inset-0 md:left-auto md:right-0 md:w-[440px]');
    expect(i, 'the model drawer panel markup changed shape — re-anchor this rule').toBeGreaterThan(
      -1,
    );
    const cls = MODELS.slice(i, MODELS.indexOf('`}', i));
    expect(cls.split(/\s+/), 'the model drawer lost its safe-area padding').toContain(
      'mobile-safe-shell',
    );
  });

  it('R4: the agent detail panel clears the status bar', () => {
    // Same shape: `fixed inset-0` + a right-hand panel that is fullscreen below
    // md, so its header/✕ lands under the clock unless it pads itself.
    const panel = /className="(w-full max-w-lg[^"]*)"/.exec(AGENTS);
    expect(panel, 'the agent detail panel markup changed shape — re-anchor this rule').toBeTruthy();
    expect(panel![1].split(/\s+/), 'the agent detail panel lost its safe-area padding').toContain(
      'mobile-safe-shell',
    );
  });
});
