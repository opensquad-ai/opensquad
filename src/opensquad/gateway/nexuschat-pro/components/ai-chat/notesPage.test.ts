/**
 * Notes are a content TAB (2026-11-09, second pass).
 *
 * First pass shipped them as a drawer; the operator asked for the same
 * presentation as 定时任务 / 任务面板 — a tab you can keep open beside a chat.
 * These guards lock the tab wiring: kind registration, the render path, the
 * scope-in-tab-id convention, and the two entry points that open it.
 */
import { describe, expect, it } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

const read = (rel: string) => fs.readFileSync(path.resolve(__dirname, '../..', rel), 'utf8');

describe('notes page', () => {
  it('N1 the page talks to the shared notes API, same store as the agent tool', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain("from '../../services/api'");
    expect(src).toContain('notesAPI.list(');
    expect(src).toMatch(/notesAPI\.list\(showAll \? '' : scope, q, 200\)/);
    expect(src).toContain('notesAPI.create(');
    expect(src).toContain('notesAPI.update(note.id');
    expect(src).toContain('notesAPI.remove(note.id');
  });

  it('N2 an unscoped tab writes to the global pad, never to an invisible scope', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toMatch(/const target = showAll \? 'user' : scope;/);
  });

  it('N3 keyboard: Ctrl/Cmd+Enter saves', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain("e.key === 'Enter' && (e.metaKey || e.ctrlKey)");
  });

  it('N4 no locale files were touched for this panel', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain('defaultValue');
  });
});

describe('tab registration', () => {
  it('N5 notes is a first-class content tab kind — type AND runtime whitelist', () => {
    const src = read('utils/workspaceStore.ts');
    expect(src).toMatch(/export type ContentTabKind =[\s\S]{0,220}\| 'notes'/);
    // parseContentTabKey rejects kinds missing from CONTENT_TAB_KINDS, which
    // renders the "nothing open" hint with the tab still in the list.
    expect(src).toMatch(/const CONTENT_TAB_KINDS: readonly ContentTabKind\[\] = \[[\s\S]{0,200}'notes'/);
  });

  it('N5b parseContentTabKey keeps the scope suffix intact', async () => {
    const { parseContentTabKey } = await import('../../utils/workspaceStore');
    expect(parseContentTabKey('notes:user')).toEqual({ kind: 'notes', id: 'user' });
    expect(parseContentTabKey('notes:agent:game_designer')).toEqual({
      kind: 'notes',
      id: 'agent:game_designer',
    });
  });

  it('N6 the pane shell renders NotesPage for that kind', () => {
    const src = read('components/ai-chat/WorkspacePaneShell.tsx');
    expect(src).toContain("import { NotesPage } from './NotesPage'");
    expect(src).toContain("active.kind === 'notes'");
    // Bound to the render branch: a `showNotes` flag that nothing uses still
    // passes a plain "contains" check but leaves the pane blank.
    expect(src).toMatch(/\{showNotes \? \([\s\S]{0,300}<NotesPage/);
    expect(src).toMatch(/<NotesPage[\s\S]{0,200}scope=\{String\(active\?\.id \|\| ''\)\.replace\(\/\^notes:\/, ''\)\}/);
  });

  it('N7 the tab bar gives the pad an icon and a scope-aware title', () => {
    const bar = read('components/ai-chat/ContentTabBar.tsx');
    expect(bar).toContain("kind === 'notes'");
    const shell = read('components/ai-chat/WorkspacePaneShell.tsx');
    expect(shell).toContain("tab.id.replace(/^notes:/, '')");
  });
});

describe('entry points', () => {
  it('N8 the rail rows ask for a tab, and the scope carries the row id', () => {
    const src = read('components/ContactsRail.tsx');
    expect(src).toContain("data-testid=\"contacts-rail-agent-notes\"");
    expect(src).toContain("data-testid=\"contacts-rail-group-notes\"");
    expect(src).toContain('openNotesTab(`agent:${a.agent_id || a.dir_name}`, label)');
    expect(src).toContain('openNotesTab(`group:${g.id}`, g.name)');
  });

  it('N9 the buttons stop propagation so they do not also open the chat', () => {
    const src = read('components/ContactsRail.tsx');
    for (const id of ['contacts-rail-agent-notes', 'contacts-rail-group-notes']) {
      const block = src.slice(src.indexOf(id) - 400, src.indexOf(id) + 600);
      expect(block, id).toContain('e.stopPropagation()');
    }
  });

  it('N10 the entries are always visible, not hover-only', () => {
    // Reported 2026-11-09: "你ui放哪了我怎么看不到". An entry nobody sees is
    // the same as no entry.
    const src = read('components/ContactsRail.tsx');
    for (const id of ['contacts-rail-agent-notes', 'contacts-rail-group-notes']) {
      const start = src.indexOf(id);
      const cls = src.slice(start, start + 900).match(/className="([^"]+)"/)?.[1] ?? '';
      expect(cls, id).not.toContain('md:opacity-0');
      expect(cls, id).not.toContain('group-hover');
    }
  });

  it('N11 the sidebar has a global pad row', () => {
    const src = read('components/ai-chat/SessionSidebar.tsx');
    expect(src).toContain('data-testid="sidebar-notes"');
    expect(src).toContain("openNotesTab('all')");
  });

  it('N12 the page opens through openContentTab with the scope in the tab id', () => {
    const src = read('components/AIChatPage.tsx');
    expect(src).toContain('OPEN_NOTES_TAB_EVENT');
    expect(src).toMatch(/kind: 'notes', id: `notes:\$\{scope\}`/);
  });

  it('N13 the drawer is gone — one presentation, not two', () => {
    expect(fs.existsSync(path.resolve(__dirname, 'NotesDrawer.tsx'))).toBe(false);
    const rail = read('components/ContactsRail.tsx');
    expect(rail).not.toContain('NotesDrawer');
  });
});

describe('image attachments', () => {
  it('N14 the pad uploads through the existing chat image endpoint', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain("import { agentSessionAPI, notesAPI, type NoteItem }");
    expect(src).toContain('agentSessionAPI.uploadImage(agentId, file)');
  });

  it('N15 a screenshot pasted into the composer becomes an attachment', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain('onPaste=');
    expect(src).toContain("f.type.startsWith('image/')");
    expect(src).toMatch(/void uploadFiles\(files\)/);
  });

  it('N16 an image-only note can be saved (caption not required)', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain('(!content && pending.length === 0)');
    expect(src).toContain('notesAPI.create(target, content, [], pending)');
  });

  it('N17 cards render thumbnails and open a preview overlay', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain('n.images.map((url)');
    expect(src).toContain('data-testid="notes-image-preview"');
    expect(src).toContain('setPreview(url)');
  });

  it('N18 the pane passes the agent id needed by the upload endpoint', () => {
    const src = read('components/ai-chat/WorkspacePaneShell.tsx');
    expect(src).toMatch(/<NotesPage[\s\S]{0,160}agentId=\{agentId\}/);
  });

  it('N19 the API sends images on create and can replace them on update', () => {
    const src = read('services/api.ts');
    expect(src).toContain('images: string[] = [],');
    expect(src).toContain('JSON.stringify({ scope, content, tags, images })');
    expect(src).toMatch(/patch: \{ content\?: string; done\?: boolean; tags\?: string\[\]; images\?: string\[\] \}/);
  });
});

describe('inline re-edit', () => {
  it('N20 every card has an always-visible edit button', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain('data-testid="notes-edit"');
    const i = src.indexOf('data-testid="notes-edit"');
    const cls = src.slice(i, i + 500).match(/className="([^"]+)"/)?.[1] ?? '';
    expect(cls).not.toContain('md:opacity-0');
    expect(cls).not.toContain('group-hover');
  });

  it('N21 saving an edit sends the new text AND the attachments', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toMatch(/notesAPI\.update\(note\.id, \{ content, images: editImages \}\)/);
    expect(src).toContain('const saved = res.note || note;');
    expect(src).toContain('setEditingId(null)');
  });

  it('N22 cancel discards the draft without touching the list', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain('const cancelEdit = useCallback');
    expect(src).toContain('onClick={cancelEdit}');
    // cancelEdit must not call notesAPI
    const body = src.slice(src.indexOf('const cancelEdit'), src.indexOf('const saveEdit'));
    expect(body).not.toContain('notesAPI');
  });

  it('N23 an image-only note stays editable (text may be cleared)', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toContain('(!editDraft.trim() && editImages.length === 0)');
    expect(src).toContain("void uploadFiles(files, 'edit')");
  });

  it('N24 the editor keeps existing images, so an edit never silently drops them', () => {
    const src = read('components/ai-chat/NotesPage.tsx');
    expect(src).toMatch(/setEditImages\(\[\.\.\.\(note\.images \|\| \[\]\)\]\)/);
    expect(src).toContain('editImages.map((url)');
  });
});
