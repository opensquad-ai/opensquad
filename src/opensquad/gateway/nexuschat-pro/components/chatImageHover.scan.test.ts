/**
 * 群聊图片缩略图的 hover 样式 — 图片不该跟着「整行」亮起来。
 *
 * 消息行的根节点带 `group`（整行宽度，1248px @1280 视口），图片缩略图是它的
 * 后代。Tailwind 的 `group-hover:` 匹配的是**任意** `.group` 祖先，所以当初挂在
 * 图片上的那层 `absolute inset-0 ... group-hover:bg-black/20` 遮罩，会在鼠标停
 * 在行内空白处（离图片上千像素）时把图片压暗、并亮出放大镜徽标 ——
 * 实测：指针距图片 999px，图片区 99.45% 的像素变色。
 *
 * 用户要的是「点击交互不变，但不要这种背景色变化的提示」，所以遮罩整层删除，
 * 只留下 wrapper 上的 `cursor-pointer` 与打开灯箱的 onClick。
 *
 *   R1  图片分支里不得再出现任何 hover 触发的视觉（`group-hover` / `hover:opacity`
 *       / `absolute inset-0` 遮罩）；
 *   R2  前提：消息行仍是 `group`（正因如此，后代加 `group-hover` 才会被整行触发；
 *       这条锁住「为什么不能放回图片上」）；
 *   R3  点击交互不变：wrapper 仍是 `cursor-pointer`，onClick 仍打开灯箱；
 *   R4  行级 hover 交互没被误删：操作菜单仍在行 hover 时显现。
 *
 * Mutations verified:
 *   MA1 把 `group-hover:bg-black/20` 遮罩加回图片分支   → R1
 *   MA2 删掉 wrapper 上的 onClick 灯箱                  → R3
 *   MA3 去掉行根节点的 `group`                          → R2
 *   MA4 操作菜单改成常显（`opacity-100`，无 hover 态）  → R4
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const ROOT = path.resolve(__dirname, '..');
const SRC = fs.readFileSync(path.join(ROOT, 'components/ChatWindow.tsx'), 'utf8');
/** Comments are prose about the fix, not the fix. */
const code = (src: string) => src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
const SRCCODE = code(SRC);

const slice = (from: string, to: string) => {
  const start = SRCCODE.indexOf(from);
  return start < 0 ? '' : SRCCODE.slice(start, SRCCODE.indexOf(to, start));
};

/** The `att.type === 'image'` branch of the attachment renderer. */
const IMAGE_BRANCH = slice("att.type === 'image' ? (", ") : att.type === 'voice' ? (");
/** The message row root — the `.group` every descendant hover hangs off. */
const ROW_ROOT = slice('className={`group flex gap-2', 'style={{').split('}')[0];
/** The action menu under the bubble (its `Action Menu` marker is a comment, and
 *  comments are stripped before slicing, so anchor on the code around it). */
const ACTION_MENU = slice('{!isEditing && (', '{!msg.isDeleted && (');

describe('R1 — the chat image has no hover chrome of its own', () => {
  it('slices the image branch and the row root (not vacuously empty)', () => {
    expect(IMAGE_BRANCH).toMatch(/alt=\{att\.name\}/);
    expect(IMAGE_BRANCH).toMatch(/setShowLightbox\(true\)/);
    expect(ROW_ROOT).toMatch(/group/);
  });

  it('no group-hover anywhere in the image branch', () => {
    expect(IMAGE_BRANCH).not.toMatch(/group-hover/);
  });

  it('no overlay layer either (that is what painted the grey)', () => {
    expect(IMAGE_BRANCH).not.toMatch(/absolute inset-0/);
  });

  it('and no hover opacity swap on the img itself', () => {
    expect(IMAGE_BRANCH).not.toMatch(/hover:opacity/);
    // The className is a template literal now (radius depends on image-only), but
    // the img must keep the same sizing contract and no hover utilities.
    expect(IMAGE_BRANCH).toMatch(/block max-w-full max-h-80 object-cover/);
  });
});

describe('R2 — the row is a `group`, so a descendant hover would fire from the whole row', () => {
  it('the message row root still carries `group`', () => {
    expect(ROW_ROOT).toMatch(/`group flex gap-2/);
  });

  it('the row is full-width — i.e. most of its area is NOT the image', () => {
    expect(ROW_ROOT).toMatch(/flex gap-2 md:gap-3/);
  });
});

describe('R3 — click interactions are unchanged', () => {
  it('the wrapper stays a pointer target', () => {
    expect(IMAGE_BRANCH).toMatch(/className="relative cursor-pointer"/);
  });

  it('and a click still opens the lightbox', () => {
    expect(IMAGE_BRANCH).toMatch(/actions\.setLightboxImages\(images\)/);
    expect(IMAGE_BRANCH).toMatch(/actions\.setLightboxIndex\(imgIndex\)/);
    expect(IMAGE_BRANCH).toMatch(/actions\.setShowLightbox\(true\)/);
  });
});

describe('R4 — the row-hover interaction itself is still there', () => {
  it('the action menu is revealed by hovering the row', () => {
    expect(ACTION_MENU).toMatch(/opacity-0 group-hover:opacity-100/);
  });
});

/**
 * R5 —— 纯媒体消息（图片 / 视频）「媒体即气泡」。
 *
 * 2026-10-29 报：群聊里每条图片外面还套着一层灰底色 + 边框 + 内边距，像相框；
 * 2026-10-31 视频同样。微信/QQ 的媒体消息没有气泡，媒体自己就是气泡；只有带
 * 文字、引用或其它附件时才需要气泡承载。视频按附件类型判定（历史消息里视频是
 * FILE 类型发出的），所以判定条件不看 msg.type。
 *
 * Mutations verified:
 *   MA5 删掉 `attachmentOnlyBubble ? 'relative max-w-full'` 分支        → R5a
 *   MA6 `every` 改成 `some`（混排附件也会被当成纯媒体）            → R5b
 *   MA7 附件 wrapper 的 `mt-1` 恢复常显（无气泡时会多出空隙）       → R5c
 */
describe('R5 — media-only messages carry no bubble chrome', () => {
  const BUBBLE = slice('msg.isDeleted ? (', 'msg.replyToId && (');
  const FLAG = slice('const attachmentOnlyBubble =', 'return (');

  it('R5a: the borderless branch wins over the padded bubble', () => {
    expect(BUBBLE, 'the borderless bubble branch is gone').toMatch(
      /attachmentOnlyBubble\s*\?\s*'relative max-w-full'/,
    );
    // The padded branch must stay for text / replies / mixed attachments.
    expect(BUBBLE, 'the padded bubble disappeared').toMatch(/bg-chatBubbleSelf/);
    expect(BUBBLE, 'the padded bubble disappeared').toMatch(/border border-border/);
    const borderless = BUBBLE.slice(BUBBLE.indexOf("attachmentOnlyBubble"));
    expect(borderless.slice(0, 60)).not.toMatch(/px-3|py-2|border|bg-chatBubble|shadow/);
  });

  it('R5b: the flag requires no quote, no text and every attachment image-or-video', () => {
    expect(FLAG, 'media-only detection is gone').toMatch(/attachmentOnlyBubble/);
    expect(FLAG, 'a quoted image would lose the bubble that carries the quote').toMatch(
      /!msg\.replyToId/,
    );
    expect(FLAG, 'a caption would lose the bubble that carries it').toMatch(
      /!\(msg\.content \|\| ''\)\.trim\(\)/,
    );
    expect(FLAG, 'the attachment kinds are not the shared bubble-less set').toMatch(
      /every\(\(a\) => ATTACHMENT_ONLY_KINDS\.has\(a\.type\)\)/,
    );
    // Files/folders belong to that set too; voice keeps its own bubble shape.
    expect(SRCCODE, 'file/folder attachments still get a bubble').toMatch(
      /ATTACHMENT_ONLY_KINDS = new Set\(\['image', 'video', 'file', 'folder'\]\)/,
    );
    expect(SRCCODE, 'voice was folded into the bubble-less set').not.toMatch(
      /ATTACHMENT_ONLY_KINDS = new Set\([^)]*'voice'/,
    );
  });

  it('R5d: the file/folder card loses its hairline (no frame at all)', () => {
    expect(SRCCODE, 'the attachment card still draws a border').not.toMatch(
      /flex items-center gap-3 p-3 bg-bgLight border border-border/,
    );
    expect(SRCCODE, 'the attachment card lost its surface').toContain(
      'flex items-center gap-3 p-3 bg-bgLight rounded-xl',
    );
  });

  it('R5c: the media loses the inner gap and gets its own radius', () => {
    expect(SRCCODE, 'media spacing still assumes a bubble inset').toMatch(
      /<div key=\{att\.id\} className=\{attachmentOnlyBubble \? '' : 'mt-1'\}>/,
    );
    expect(IMAGE_BRANCH, 'the borderless image keeps the small in-bubble radius').toContain(
      "attachmentOnlyBubble ? 'rounded-xl' : 'rounded-lg'",
    );
  });
});
