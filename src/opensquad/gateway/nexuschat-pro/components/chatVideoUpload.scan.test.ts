/**
 * 群聊手机端发视频 —— 选择器、失败提示、发送闸门。
 *
 * 2026-10-31 反馈「群聊手机端无法发送视频文件」。两个独立原因：
 *   1. 服务端 /api/upload 白名单只有 mp4/webm，iPhone 的 .mov（video/quicktime）
 *      直接 415（后端守卫：tests/test_gateway_upload_types.py）；
 *   2. 前端「相册」输入只接受 image/*，handler 还会把非图片文件悄悄过滤掉，
 *      视频根本进不了暂存区。
 * 另外上传失败时只画一个红 chip，用户看不到原因；全部失败后点发送还会发出一条
 * 没有附件的空消息。
 *
 * 这里锁住前端这一半：
 *   R1 相册输入同时接受图片与视频；
 *   R2 handler 不再丢弃视频；
 *   R3 上传失败要说出原因（415/413 的 detail）；
 *   R4 所有附件都失败时不允许发送空消息；
 *   R5 纯视频消息用 MessageType.VIDEO（列表预览不再是 [FILE]）。
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const ROOT = path.resolve(__dirname, '..');
const SRC = fs.readFileSync(path.join(ROOT, 'components/ChatWindow.tsx'), 'utf8');
const INPUT = fs.readFileSync(path.join(ROOT, 'components/MessageInput.tsx'), 'utf8');
const code = (src: string) => src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
const CODE = code(SRC);

const slice = (from: string, to: string) => {
  const start = CODE.indexOf(from);
  return start < 0 ? '' : CODE.slice(start, CODE.indexOf(to, start));
};

// NOTE: cannot slice the comment-stripped source here — the `accept` value
// itself contains `/*`, which the stripper eats. Anchor on the raw file.
const MEDIA_INPUT = /ref=\{imageInputRef\}[\s\S]{0,160}?onChange=\{handleImageSelect\}/.exec(SRC)?.[0] || '';
const MEDIA_HANDLER = slice('const handleImageSelect', 'const compressImage');
const STAGE_CATCH = slice("} catch (err) {", 'const handleFileSelect');
const SEND = slice('const handleSend = (text: string)', 'const handleSendRef');

describe('R1 — the gallery input accepts videos', () => {
  it('accept covers both images and videos', () => {
    expect(MEDIA_INPUT).toMatch(/accept="image\/\*,video\/\*"/);
  });

  it('the media button is labelled for photos AND videos', () => {
    expect(INPUT).toContain("t('chat.sendMedia')");
  });
});

describe('R2 — the handler no longer drops videos', () => {
  it('keeps image/ and video/ files', () => {
    expect(MEDIA_HANDLER).toMatch(/startsWith\('image\/'\)\s*\|\|\s*[\w.]+\.type\.startsWith\('video\/'\)/);
  });

  it('no image-only filter survives in the picker path', () => {
    expect(MEDIA_HANDLER).not.toMatch(/filter\(f => f\.type\.startsWith\('image\/'\)\)/);
  });
});

describe('R3 — upload failures explain themselves', () => {
  it('the failure branch surfaces the server detail', () => {
    expect(STAGE_CATCH).toContain("t('chat.uploadFailedReason'");
  });
});

describe('R4 — a fully-failed staging cannot send an empty message', () => {
  it('handleSend refuses when staged items produced zero attachments', () => {
    expect(SEND).toMatch(/hasStaged && attachments\.length === 0/);
    expect(SEND).toMatch(/t\('chat\.uploadFailed'\)/);
  });
});

describe('R6 — a video-only message renders without bubble chrome', () => {
  it('the video branch drops the card when the message is media-only', () => {
    expect(SRC, 'video borderless branch is gone').toContain(
      "<div className={attachmentOnlyBubble ? 'max-w-full' : 'rounded-lg overflow-hidden max-w-xs'}>",
    );
    expect(SRC, 'video keeps the small in-bubble radius').toContain(
      "attachmentOnlyBubble ? 'rounded-xl' : 'rounded-lg'",
    );
    expect(SRC, 'legacy FILE-type videos must stay covered').toMatch(
      /a\.type === 'image' \|\| a\.type === 'video'/,
    );
  });
});

describe('R5 — video-only messages use MessageType.VIDEO', () => {
  it('the type picker has an all-video branch', () => {
    expect(SEND).toMatch(/allVideos\s*=\s*attachments\.length > 0 && attachments\.every\(a => a\.type === 'video'\)/);
    expect(SEND).toMatch(/msgType = allVideos \? MessageType\.VIDEO/);
  });
});
