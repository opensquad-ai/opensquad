/**
 * Two touch-only failures, both invisible on a desktop browser:
 *
 * 1. **hover-only controls.** Tailwind's `group-hover:` never fires on touch, so
 *    an `opacity-0 group-hover:opacity-100` button is invisible on a phone — but
 *    it still occupies its box and still wins hit-testing. The result was worse
 *    than "no entry point": tapping the right edge of a session row hit an
 *    invisible *Archive* instead of opening the session, and a staged image
 *    could not be removed at all. `ContentTabBar` already fixed this for the tab
 *    × (see agentWebMobileChrome R3b); these are the four agent-web sites that
 *    were missed.
 *
 * 2. **the `agent-starting` overlay.** It covers the phone chrome and the
 *    composer with no close affordance, and it is driven by a WS status the
 *    client only leaves on a successful handshake (code 1013 → `agent-starting`,
 *    reconnect forever, no timeout). A backend that keeps answering 1013 leaves
 *    the page untouchable indefinitely — "手机上点哪儿都没反应".
 *
 * Rules:
 *   T1 every hover-revealed control in agent web is always visible in compact.
 *   T2 the desktop affordance is preserved (dense lists stay readable).
 *   T3 the starting overlay degrades to a strip after a bounded wait.
 *   T4 the composer stays disabled while the agent is starting — a degraded
 *      overlay must not imply the agent can take a message.
 *
 * Mutations verified:
 *   MT1 restore a bare `opacity-0 group-hover:opacity-100` on a row action → T1
 *   MT2 drop the non-compact branch so desktop loses hover reveal          → T2
 *   MT3 remove the degrade timer                                            → T3
 *   MT4 drop `|| agentStarting` from the composer's disabled prop           → T4
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const ROOT = path.resolve(__dirname, '..');
const read = (...parts: string[]) => fs.readFileSync(path.join(ROOT, ...parts), 'utf8');
const strip = (src: string) =>
  src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');

const SIDEBAR = strip(read('components', 'ai-chat', 'SessionSidebar.tsx'));
const COMPOSER = strip(read('components', 'ai-chat', 'AgentWebComposer.tsx'));
const BUBBLE = strip(read('components', 'ai-chat', 'MessageBubble.tsx'));
const FILES = strip(read('components', 'ai-chat', 'ProjectFilesPanel.tsx'));
const PAGE = strip(read('components', 'AIChatPage.tsx'));
const HUD = read('components', 'ai-chat', 'ChatScrollHud.tsx');

/** Slice from `open` to the first `close` after it (inclusive). */
const between = (src: string, open: string, close: string) => {
  const at = src.indexOf(open);
  if (at < 0) return '';
  const end = src.indexOf(close, at);
  return end < 0 ? src.slice(at, at + 2000) : src.slice(at, end + close.length);
};

describe('T1 — agent web 的 hover-only 控件在 compact 下常显', () => {
  it('session row actions use the compact-aware class', () => {
    // The row's six actions (pin / fix / archive / export / rename / delete) are
    // the ones that misfire: they sit on the right edge of the clickable row.
    expect(SIDEBAR).toMatch(/const rowActionsClass = compactChrome\s*\?/);
    expect(SIDEBAR).toMatch(/<div className=\{rowActionsClass\}>/);
    expect(SIDEBAR, 'the row action strip went back to hover-only').not.toMatch(
      /<div className="opacity-0 group-hover:opacity-100 flex items-center gap-0\.5 shrink-0">/,
    );
  });

  it('the composer remove buttons are visible in compact', () => {
    expect(COMPOSER).toMatch(/const removeBtnClass = compactChrome\s*\?/);
    // Quote / image / attachment × all route through it.
    const uses = COMPOSER.match(/className=\{removeBtnClass\}/g) || [];
    expect(uses.length, 'a staged-item remove button lost its compact class').toBeGreaterThanOrEqual(2);
    expect(COMPOSER).toMatch(/absolute -top-1 -right-1[\s\S]{0,200}?compactChrome \? '' : ' opacity-0 group-hover:opacity-100'/);
  });

  it('the classic message action row is visible in compact', () => {
    expect(BUBBLE).toMatch(/ttsState !== 'idle' \|\| compactChrome \? 'opacity-100'/);
  });

  it('file rows keep keep / revert / copy / more reachable in compact', () => {
    expect(FILES).toMatch(/const rowIconBtnClass = \(extra: string\) =>/);
    const uses = FILES.match(/className=\{rowIconBtnClass\(/g) || [];
    expect(uses.length, 'a file-row action went back to hover-only').toBe(4);
  });

  it('no agent-web row action is left as a bare hover reveal', () => {
    for (const [name, src] of [
      ['SessionSidebar', SIDEBAR],
      ['AgentWebComposer', COMPOSER],
      ['ProjectFilesPanel', FILES],
    ] as const) {
      const bare = src.match(/className="[^"]*\bopacity-0 group-hover:opacity-100\b[^"]*"/g) || [];
      expect(bare, `${name} still hides a control behind group-hover`).toHaveLength(0);
    }
  });
});

describe('T2 — 桌面保留 hover 浮现', () => {
  it('session rows still hide their actions until hover', () => {
    expect(SIDEBAR).toMatch(/opacity-0 group-hover:opacity-100 flex items-center gap-0\.5 shrink-0/);
  });

  it('the composer remove button still hides until hover', () => {
    expect(COMPOSER).toMatch(/opacity-0 group-hover:opacity-100 flex-shrink-0/);
  });

  it('the classic message row still hides until hover', () => {
    expect(BUBBLE).toMatch(/'opacity-0 group-hover:opacity-100'/);
  });

  it('file rows still hide until hover', () => {
    expect(FILES).toMatch(/opacity-0 group-hover:opacity-100 /);
  });

  it('all four read the shared breakpoint hook, not their own media query', () => {
    for (const [name, src] of [
      ['SessionSidebar', SIDEBAR],
      ['AgentWebComposer', COMPOSER],
      ['MessageBubble', BUBBLE],
      ['ProjectFilesPanel', FILES],
    ] as const) {
      expect(src, `${name} does not read useIsCompactAgentWeb`).toContain('useIsCompactAgentWeb');
    }
  });
});

describe('T3 — 启动遮罩在有限等待后降级', () => {
  it('a degrade timer exists and is bounded', () => {
    expect(PAGE).toMatch(/const \[agentStartDegraded, setAgentStartDegraded\] = useState\(false\)/);
    expect(PAGE).toMatch(/setTimeout\(\(\) => setAgentStartDegraded\(true\), \d+_?\d*\)/);
  });

  it('it resets when the agent leaves the starting state', () => {
    const body = between(PAGE, "const [agentStartDegraded", 'const agentStarting =');
    expect(body).toMatch(/if \(agentStatus !== 'agent-starting' && wsStatus !== 'agent-starting'\) \{/);
    expect(body).toContain('setAgentStartDegraded(false)');
    expect(body).toMatch(/clearTimeout\(timer\)/);
  });

  it('the full-screen layer is only rendered before the degrade', () => {
    expect(PAGE).toMatch(/\{agentStarting && !agentStartDegraded && \(/);
  });

  it('after the degrade a strip takes its place', () => {
    expect(PAGE).toMatch(/\{agentStarting && agentStartDegraded && \(/);
    expect(PAGE).toContain('data-testid="agent-starting-strip"');
  });

  it('the overlay no longer keys off the raw statuses inline', () => {
    expect(PAGE, 'the overlay went back to an unconditional full-screen block').not.toMatch(
      /\{\(agentStatus === 'agent-starting' \|\| wsStatus === 'agent-starting'\) && \(/,
    );
  });
});

describe('T4 — 降级不等于可用', () => {
  it('the composer is disabled while the agent is starting', () => {
    // Letting a send through here would queue it against an agent that cannot
    // answer — "点了但消息丢了", which is harder to diagnose than a disabled box.
    expect(PAGE).toMatch(/disabled=\{isLoadingSession[\s\S]{0,160}?\|\| agentStarting\}/);
  });
});

describe('H1 — 隐形的滚动按钮不得吃点击', () => {
  it('the HUD only becomes hit-testable while visible', () => {
    expect(HUD).toMatch(/active \? 'pointer-events-auto' : 'pointer-events-none'/);
  });
});
