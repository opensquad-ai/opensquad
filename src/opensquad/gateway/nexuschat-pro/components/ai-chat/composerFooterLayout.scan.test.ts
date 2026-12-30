/**
 * 输入框底部状态行 —— 长工作区名不能画到「本地模式」上。
 *
 * 2026-11-11 报（手机截图）：底部一行里 `opensquad_deploy_test` 和 `本地模式`
 * 叠在一起。真因是文件夹名那一格只有 `max-w-[min(28%,180px)]`，而里面的
 * <span> 没有 `min-w-0`、<button> 也没有 `w-full` —— flex 盒子被 max-width 限住，
 * 内容却按 max-content 画出去，直接盖到右边的模式/分支 chip 上（flex 不会裁切）。
 *
 * 用真实编译后的 Tailwind CSS 做过 A/B（容器 340px、名字 `opensquad_deploy_test_worktree_2026`）：
 *   旧：span 207px，右缘 219 > 邻居 106 → overlap true
 *   新：span 145px 且出现省略号，右缘 157 < 邻居 163 → overlap false
 *
 * 这里锁住四个类：span 的 `min-w-0 flex-1`、wrapper 的 `overflow-hidden`、
 * button 的 `w-full`，以及手机上把上限放宽到 46%/200px（桌面仍 28%/180px）。
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const ROOT = path.resolve(__dirname, '../..');
const SRC = fs.readFileSync(path.join(ROOT, 'components/ai-chat/SoloContextFooter.tsx'), 'utf8');

describe('composer footer · long workspace name', () => {
  it('the cwd wrapper clips its content and widens on phones', () => {
    expect(SRC, 'wrapper lost its phone width cap').toMatch(
      /max-w-\[min\(46%,200px\)\] md:max-w-\[min\(28%,180px\)\] shrink overflow-hidden/,
    );
  });

  it('the cwd button fills the wrapper', () => {
    expect(SRC, 'the button no longer fills the capped wrapper').toMatch(
      /flex w-full items-center gap-1 min-w-0 text-left border-0 bg-transparent p-0 group/,
    );
  });

  it('the folder-name span can shrink and ellipsize', () => {
    expect(SRC, 'the span cannot shrink (truncate never kicks in)').toMatch(
      /<span className="min-w-0 flex-1 [^"]*\btruncate\b/,
    );
  });
});
