// @vitest-environment node
/**
 * Static guard: the 聊天（通讯录）版面 on a phone is a two-level layout.
 *
 * WHY THIS EXISTS
 * ---------------
 * The rail used to be a hard-coded 264px inline width (`RAIL_WIDTH`) with no
 * breakpoint, while the right pane is `hidden md:flex` when nothing is
 * selected — so on a 390px phone the list occupied 264px and the remaining
 * ~120px was blank stage (reported 2026-10-28 with a photo of the phone).
 * WeChat/QQ do it as master–detail: the list fills the screen, picking a
 * conversation slides to a full-screen chat with a back affordance.
 *
 * WHAT THIS FILE LOCKS
 * --------------------
 *   R1  the rail width is a CSS variable the stylesheet can override
 *   R2  below `md` an open rail is 100% wide and drops its inter-pane margin
 *   R3  App hides the rail for a group OR a DM on phones, and lets it take the
 *       full stage width there
 *   R4  the DM window has a phone-only back control and App wires `onBack`
 *   R5  the DM “详细” drawer overlays the pane on phones instead of sitting
 *       next to it (360px pane + 360px drawer = a sliver of chat)
 *
 * Known limits: reads class strings and CSS text, not rendered geometry.
 */
import { describe, expect, it } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(__dirname, '..');
const read = (rel: string) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

const RAIL = read(path.join('components', 'ContactsRail.tsx'));
const DM = read(path.join('components', 'DirectChatWindow.tsx'));
const APP = read('App.tsx');
const CSS = read('index.css');

/** Every `@media (max-width: 767px)` block in the sheet, concatenated. */
function phoneBlocks(css: string): string {
  let out = '';
  for (const m of css.matchAll(/@media \(max-width: 767px\)\s*\{/g)) {
    let depth = 1;
    let i = m.index! + m[0].length;
    const start = i;
    for (; i < css.length && depth > 0; i += 1) {
      if (css[i] === '{') depth += 1;
      else if (css[i] === '}') depth -= 1;
    }
    out += `${css.slice(start, i)}\n`;
  }
  expect(out, 'no max-width:767px block in index.css').not.toBe('');
  return out;
}

describe('phone chat layout guard', () => {
  it('R1: the rail width comes from --os-chat-rail-w, not a JS constant', () => {
    expect(RAIL, 'the rail is back to a hard-coded width — a phone cannot override it').not.toMatch(
      /const RAIL_WIDTH\s*=/,
    );
    expect(RAIL, 'the rail root no longer reads the CSS width variable').toMatch(
      /os-chat-rail[\s\S]{0,200}var\(--os-chat-rail-w\)/,
    );
    expect(
      (RAIL.match(/var\(--os-chat-rail-w\)/g) || []).length,
      'both the animated shell and the inner card must share the width variable',
    ).toBe(2);
  });

  it('R2: below md an open rail fills the stage and keeps no gap', () => {
    expect(CSS, 'no desktop fallback width for the chat rail').toMatch(
      /\.os-chat-rail\s*\{[^}]*--os-chat-rail-w:\s*264px/,
    );
    const phone = phoneBlocks(CSS);
    expect(phone, 'the open rail still keeps its 264px width on a phone').toMatch(
      /\.os-chat-rail\.is-open\s*\{[^}]*--os-chat-rail-w:\s*100%/,
    );
    expect(phone, 'the rail keeps its inter-pane margin and overflows the stage').toMatch(
      /\.os-chat-rail\.is-open\s*\{[^}]*margin-inline-end:\s*0/,
    );
  });

  it('R3: App hides the rail for a group or a DM, and the rail takes the stage width', () => {
    expect(APP, 'rail wrapper lost its full-width-below-md class').toMatch(
      /w-full md:w-auto shrink-0 h-full/,
    );
    expect(
      APP,
      'a DM still leaves the rail beside the chat on a phone',
    ).toMatch(/state\.activeGroupId \|\| dmContact \? 'hidden md:flex' : 'flex'/);
  });

  it('R4: the DM window has a phone-only back control, wired by App', () => {
    expect(APP, 'App no longer lets the DM window leave back to the rail').toMatch(
      /<DirectChatWindow[\s\S]{0,400}onBack=\{\(\) => setDmContact\(null\)\}/,
    );
    expect(DM, 'the DM back control is missing or no longer phone-only').toMatch(
      /data-testid="dm-back"[\s\S]{0,400}className="md:hidden /,
    );
  });

  it('R5: the DM detail drawer overlays the pane below md', () => {
    const phone = phoneBlocks(CSS);
    expect(phone, 'the detail drawer no longer overlays the DM pane').toMatch(
      /\.os-chat-detail-drawer\s*\{[^}]*position:\s*absolute/,
    );
    expect(phone, 'the drawer card keeps its 360px inline width on a phone').toMatch(
      /\.os-chat-detail-drawer > \.os-chat-detail-drawer-card\s*\{[^}]*width:\s*100% !important/,
    );
  });
});
