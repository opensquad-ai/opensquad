// @vitest-environment jsdom
/** Watching stays read-only. Only explicit ownership allows input, on the same page. */
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import i18n from '../../i18n';
import { BrowserPanel } from './BrowserPanel';

declare global {
  // eslint-disable-next-line no-var
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const h = React.createElement;

// The panel talks to the launcher over HTTP; keep it off the network.
const { open, frame, click, type, press, input, control } = vi.hoisted(() => ({
  open: vi.fn(),
  frame: vi.fn(),
  click: vi.fn(),
  type: vi.fn(),
  press: vi.fn(),
  input: vi.fn(),
  control: vi.fn(),
}));
vi.mock('../../services/api', () => ({ browserAPI: { open, frame, click, type, press, input, control } }));

let container: HTMLDivElement;
let root: Root;

beforeEach(async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  open.mockReset().mockResolvedValue({ ok: true, session_id: 'agent-ai002' });
  frame.mockReset().mockResolvedValue({
    ok: true,
    png: 'UE5H',
    url: 'https://example.com/',
    title: 'Example',
    headed: false,
    window_note: '',
  });
  click.mockReset();
  type.mockReset();
  press.mockReset();
  await act(async () => {
    await i18n.changeLanguage('zh');
  });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe('the agent browser preview', () => {
  it('mirrors the agent session, and forwards nothing back', async () => {
    await act(async () => {
      root.render(h(BrowserPanel, { agentId: 'ai002' }));
    });

    const agentTab = container.querySelector<HTMLButtonElement>('[data-testid="browser-mode-agent"]');
    expect(agentTab).toBeTruthy();

    await act(async () => {
      agentTab?.click();
    });

    // the agent's own session, headless: watching must not put a window on this desktop
    expect(open).toHaveBeenCalledWith('ai002', 'agent-ai002', true);
    expect(frame).toHaveBeenCalledWith('ai002', 'agent-ai002');

    const img = container.querySelector<HTMLImageElement>('[data-testid="browser-agent-frame"]');
    expect(img).toBeTruthy();
    expect(img?.getAttribute('src')).toBe('data:image/png;base64,UE5H');

    // read-only: a click on the picture never reaches the session
    await act(async () => {
      img?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    });
    expect(click).not.toHaveBeenCalled();
    expect(type).not.toHaveBeenCalled();
    expect(press).not.toHaveBeenCalled();
  });

  it('offers no preview tab when there is no agent to mirror', async () => {
    await act(async () => {
      root.render(h(BrowserPanel, {}));
    });

    expect(container.querySelector('[data-testid="browser-mode-agent"]')).toBeNull();
    // …and the user's own view is what is left
    expect(container.querySelector('[data-testid="browser-address"]')).toBeTruthy();
    expect(frame).not.toHaveBeenCalled();
  });
});

describe('explicit shared-browser handoff', () => {
  const button = (id: string) =>
    container.querySelector<HTMLButtonElement>(`[data-testid="browser-${id}"]`)!;
  const img = () => container.querySelector<HTMLImageElement>('[data-testid="browser-agent-frame"]');
  const base = {
    ok: true, session_id: 'agent-ai002', url: 'https://example.com/start', title: 'Shared',
    viewport: { width: 1280, height: 800 }, frame_id: 'f1', document_id: 'd1', png: 'UE5H',
    control: { paused: false, available: true, mine: false },
  };
  const mine = {
    ...base, frame_id: 'f2', document_id: 'd2', jpeg: 'SlBFRw==',
    control: { paused: true, available: true, mine: true },
  };
  const mount = async () => {
    await act(async () => { root.render(h(BrowserPanel, { agentId: 'ai002' })); });
  };
  const tap = async (id: string) => {
    await act(async () => { button(id).click(); });
  };
  const pointer = (target: Element, type: string, x: number, y: number) => {
    const e = new MouseEvent(type, { bubbles: true, clientX: x, clientY: y });
    Object.defineProperties(e, { pointerId: { value: 1 }, pointerType: { value: 'mouse' }, isPrimary: { value: true } });
    target.dispatchEvent(e);
  };
  beforeEach(() => {
    vi.useFakeTimers();
    frame.mockResolvedValue(base);
    control.mockReset().mockImplementation(async (_a, _s, _o, op) =>
      ({ ok: true, control: op === 'take' ? mine.control : base.control }));
    input.mockReset().mockResolvedValue({ ...mine, frame_id: 'f3', jpeg: 'TmV3' });
  });
  afterEach(() => { vi.useRealTimers(); });

  it('waits for open, defaults to the shared page and never sends an implicit click', async () => {
    let resolve!: (value: unknown) => void;
    open.mockReturnValueOnce(new Promise((r) => { resolve = r; }));
    await mount();
    expect(frame).not.toHaveBeenCalled();
    await act(async () => { resolve({ ok: true }); });
    expect(img()?.alt).toBe('Shared');
    expect(button('mode-agent').getAttribute('aria-pressed')).toBe('true');
    pointer(img()!, 'pointerdown', 14, 15);
    pointer(img()!, 'pointerup', 14, 15);
    await act(async () => { await vi.advanceTimersByTimeAsync(610); });
    expect(frame).toHaveBeenLastCalledWith('ai002', 'agent-ai002', 'f1', undefined);
    expect(control).not.toHaveBeenCalled();
    expect(input).not.toHaveBeenCalled();
    await tap('mode-mine');
    expect(img()).toBeNull();
    const count = frame.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(frame).toHaveBeenCalledTimes(count);
  });

  it('keeps the previous tab visible and read-only while waiting for the first controlled frame', async () => {
    await mount();
    let finish!: (value: typeof mine) => void;
    frame.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    await tap('take');
    expect(img()?.src).toBe('data:image/png;base64,UE5H');
    expect(container.querySelector('[data-testid="browser-agent-url"]')?.textContent).toContain(base.url);
    expect(container.querySelector('[data-testid="browser-agent-address"]')).toBeNull();
    await act(async () => {
      pointer(img()!, 'pointerdown', 50, 100);
      pointer(img()!, 'pointerup', 50, 100);
      await vi.advanceTimersByTimeAsync(120);
    });
    expect(input).not.toHaveBeenCalled();
    await act(async () => { finish(mine); });
    expect(img()?.src).toBe('data:image/jpeg;base64,SlBFRw==');
    expect(container.querySelector<HTMLInputElement>('[data-testid="browser-agent-address"]')?.value).toBe(base.url);
    let release!: (value: typeof base) => void;
    frame.mockReturnValueOnce(new Promise((resolve) => { release = resolve; }));
    await tap('release');
    expect(img()).toBeNull();
    await act(async () => { release(base); });
    expect(img()?.src).toBe('data:image/png;base64,UE5H');
  });

  it('keeps the pointer-down frame when a new image arrives before pointer-up', async () => {
    await mount();
    frame.mockResolvedValue(mine);
    await tap('take');
    const surface = img()!;
    surface.getBoundingClientRect = () => new DOMRect(0, 0, 640, 400);
    pointer(surface, 'pointerdown', 160, 150);
    frame.mockResolvedValue({ ...mine, frame_id: 'replaced', jpeg: 'TmV3' });
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    expect(img()?.src).toBe('data:image/jpeg;base64,TmV3');
    await act(async () => {
      pointer(surface, 'pointerup', 160, 150);
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(input.mock.calls[0].slice(4, 6)).toEqual(['d2', 'f2']);
  });

  it('maps CSS coordinates, commits Chinese input once and stops sending on handback', async () => {
    await mount();
    frame.mockResolvedValue(mine);
    await tap('take');
    const owner = control.mock.calls[0][2];
    expect(owner).toMatch(/^[0-9a-f]{32}$/);
    expect(img()?.src).toBe('data:image/jpeg;base64,SlBFRw==');
    expect(button('mode-mine').disabled).toBe(true);
    const surface = img()!;
    surface.getBoundingClientRect = () => new DOMRect(10, 50, 640, 400);
    await act(async () => {
      pointer(surface, 'pointerdown', 330, 250);
      pointer(surface, 'pointerup', 330, 250);
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(input).toHaveBeenCalledWith('ai002', 'agent-ai002', owner, 1, 'd2', 'f2',
      [{ kind: 'click', x: 640, y: 400, double: false }]);
    expect(img()?.src).toBe('data:image/jpeg;base64,TmV3');
    const keyboard = container.querySelector<HTMLTextAreaElement>('[data-testid="browser-agent-keyboard"]')!;
    await act(async () => {
      keyboard.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
      keyboard.value = '协作';
      keyboard.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: true }));
      keyboard.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: '协作' }));
      await vi.advanceTimersByTimeAsync(30);
    });
    expect(input).toHaveBeenCalledTimes(2);
    expect(input.mock.calls[1][6]).toEqual([{ kind: 'text', text: '协作' }]);
    expect(keyboard.value).toBe('');
    frame.mockResolvedValue(base);
    await tap('release');
    expect(control).toHaveBeenLastCalledWith('ai002', 'agent-ai002', owner, 'release');
    expect(container.querySelector('[data-testid="browser-agent-keyboard"]')).toBeNull();
    expect(button('mode-mine').disabled).toBe(false);
    expect(img()?.src).toBe('data:image/png;base64,UE5H');
  });

  it('retains an unchanged image, pauses hidden polls and clears it when another viewer takes control', async () => {
    await mount();
    frame.mockResolvedValue({ ...base, png: undefined, unchanged: true, title: 'Updated' });
    await act(async () => { await vi.advanceTimersByTimeAsync(620); });
    expect(img()?.alt).toBe('Updated');
    expect(img()?.src).toBe('data:image/png;base64,UE5H');
    const panel = container.querySelector('[data-testid="browser-panel"]')!;
    await act(async () => { panel.setAttribute('aria-hidden', 'true'); });
    const count = frame.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(frame).toHaveBeenCalledTimes(count);
    frame.mockResolvedValue({ ok: true, control: { paused: true, mine: false, available: false } });
    await act(async () => { panel.removeAttribute('aria-hidden'); });
    expect(img()).toBeNull();
    expect(button('take').disabled).toBe(true);
    expect(container.textContent).not.toContain('example.com');
  });

  it('never shows frames or forwards queued input from a previous agent', async () => {
    await mount();
    frame.mockResolvedValue(mine);
    await tap('take');
    const owner = control.mock.calls[0][2];
    let resolve!: (value: unknown) => void;
    frame.mockReturnValueOnce(new Promise((r) => { resolve = r; }));
    await act(async () => { await vi.advanceTimersByTimeAsync(240); });
    frame.mockResolvedValue({ ...base, session_id: 'agent-other', url: 'https://other.example/', title: 'Other' });
    await act(async () => { root.render(h(BrowserPanel, { agentId: 'other' })); });
    expect(control).toHaveBeenLastCalledWith('ai002', 'agent-ai002', owner, 'detach');
    await act(async () => { resolve(mine); });
    expect(img()?.alt).toBe('Other');
    expect(button('release')).toBeNull();
    expect(frame).toHaveBeenLastCalledWith('other', 'agent-other');
    expect(input).not.toHaveBeenCalled();
  });
});
