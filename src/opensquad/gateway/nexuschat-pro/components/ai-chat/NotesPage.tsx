/**
 * NotesPage — the operator's scratchpad, rendered as a normal content TAB.
 *
 * Why a tab and not a drawer (changed 2026-11-09): the scheduled-tasks and
 * task panels are tabs, and notes are the same kind of surface — a place you
 * come back to, keep open next to a chat, and switch to from the rail. A modal
 * drawer covered the conversation and could not be kept open.
 *
 * The scope is carried in the tab id (`notes:user`, `notes:agent:<id>`,
 * `notes:group:<id>`), so several pads can be open at once and each tab keeps
 * its own filter.
 *
 * Same store as the agent's `notes` tool: a note typed here is visible there.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Check, ImagePlus, Loader2, Pencil, Plus, Search, StickyNote, Trash2, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { agentSessionAPI, notesAPI, type NoteItem } from '../../services/api';

export interface NotesPageProps {
  /** Tab id minus the `notes:` prefix: "" (all) | "user" | "agent:<id>" | "group:<id>". */
  scope: string;
  /** Needed for the image upload endpoint; without it the pad is text-only. */
  agentId?: string;
}

/** Mirrors MAX_IMAGES in opensquad/tools/notes.py — the server drops the rest. */
const MAX_PENDING_IMAGES = 8;

const scopeKind = (scope: string): 'user' | 'agent' | 'group' | 'all' => {
  if (!scope) return 'all';
  if (scope === 'user') return 'user';
  if (scope.startsWith('agent:')) return 'agent';
  if (scope.startsWith('group:')) return 'group';
  return 'all';
};

const scopeLabel = (scope: string, allLabel: string, userLabel: string): string => {
  const kind = scopeKind(scope);
  if (kind === 'all') return allLabel;
  if (kind === 'user') return userLabel;
  const [, id = ''] = scope.split(/:(.*)/s);
  return id;
};

export const NotesPage: React.FC<NotesPageProps> = ({ scope, agentId = '' }) => {
  const { t } = useTranslation();
  const [notes, setNotes] = useState<NoteItem[]>([]);
  const [draft, setDraft] = useState('');
  const [query, setQuery] = useState('');
  const [kindFilter, setKindFilter] = useState<'all' | 'user' | 'agent' | 'group'>('all');
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  /** Uploaded-but-not-yet-saved attachments for the composer. */
  const [pending, setPending] = useState<string[]>([]);
  const [uploading, setUploading] = useState(0);
  const [preview, setPreview] = useState<string | null>(null);
  /** Inline re-edit of one card (content + its attachments). */
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editDraft, setEditDraft] = useState('');
  const [editImages, setEditImages] = useState<string[]>([]);
  const [editSaving, setEditSaving] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const editFileRef = useRef<HTMLInputElement>(null);

  // Two modes:
  //   scope === 'all'  → the global index: every pad, with scope badges + filters
  //   scope === 'user' | 'agent:<id>' | 'group:<id>' → just that pad
  const showAll = !scope || scope === 'all';

  const load = useCallback(
    async (q = '') => {
      setLoading(true);
      setError('');
      try {
        // Empty scope = every pad, so the global index can show them together.
        const res = await notesAPI.list(showAll ? '' : scope, q, 200);
        if (res.success === false) throw new Error(res.error || 'load failed');
        setNotes(res.notes || []);
      } catch (e: any) {
        setError(e?.message || String(e));
      } finally {
        setLoading(false);
      }
    },
    [scope, showAll],
  );

  useEffect(() => {
    void load('');
    const t0 = window.setTimeout(() => inputRef.current?.focus(), 40);
    return () => window.clearTimeout(t0);
  }, [load]);

  const uploadFiles = useCallback(
    async (files: File[], target: 'compose' | 'edit' = 'compose') => {
      const images = files.filter((f) => f.type.startsWith('image/'));
      if (images.length === 0) return;
      if (!agentId) {
        setError(t('notes.uploadNeedsAgent', { defaultValue: '当前面板缺少 agent 标识，无法上传图片' }));
        return;
      }
      setError('');
      setUploading((n) => n + images.length);
      try {
        for (const file of images.slice(0, MAX_PENDING_IMAGES)) {
          const res = await agentSessionAPI.uploadImage(agentId, file);
          const url = res?.url || (res?.filename ? `/uploads/${res.filename}` : '');
          if (!url) continue;
          if (target === 'edit') {
            setEditImages((prev) => (prev.includes(url) ? prev : [...prev, url].slice(0, MAX_PENDING_IMAGES)));
          } else {
            setPending((prev) => (prev.includes(url) ? prev : [...prev, url].slice(0, MAX_PENDING_IMAGES)));
          }
        }
      } catch (e: any) {
        setError(e?.message || String(e));
      } finally {
        setUploading((n) => Math.max(0, n - images.length));
      }
    },
    [agentId, t],
  );

  const startEdit = useCallback((note: NoteItem) => {
    setEditingId(note.id);
    setEditDraft(note.content || '');
    setEditImages([...(note.images || [])]);
  }, []);

  const cancelEdit = useCallback(() => {
    setEditingId(null);
    setEditDraft('');
    setEditImages([]);
  }, []);

  const saveEdit = useCallback(
    async (note: NoteItem) => {
      const content = editDraft.trim();
      // Mirrors the server guard: text or at least one image must survive.
      if ((!content && editImages.length === 0) || editSaving) return;
      setEditSaving(true);
      setError('');
      try {
        const res = await notesAPI.update(note.id, { content, images: editImages });
        if (res.success === false) throw new Error(res.error || 'save failed');
        const saved = res.note || note;
        setNotes((prev) =>
          prev.map((n) =>
            n.id === note.id
              ? { ...n, content: saved.content ?? content, images: saved.images ?? editImages, updated_at: saved.updated_at || n.updated_at }
              : n,
          ),
        );
        setEditingId(null);
        setEditDraft('');
        setEditImages([]);
      } catch (e: any) {
        setError(e?.message || String(e));
      } finally {
        setEditSaving(false);
      }
    },
    [editDraft, editImages, editSaving],
  );

  const save = useCallback(async () => {
    const content = draft.trim();
    if ((!content && pending.length === 0) || saving || uploading > 0) return;
    setSaving(true);
    setError('');
    try {
      // A scoped tab always writes to its own scope; the global index writes to
      // the global pad so a note never disappears into a scope you cannot see.
      const target = showAll ? 'user' : scope;
      const res = await notesAPI.create(target, content, [], pending);
      if (res.success === false) throw new Error(res.error || 'save failed');
      setDraft('');
      setPending([]);
      await load(query);
    } catch (e: any) {
      setError(e?.message || String(e));
    } finally {
      setSaving(false);
    }
  }, [draft, pending, saving, uploading, showAll, scope, load, query]);

  const toggleDone = useCallback(
    async (note: NoteItem) => {
      try {
        await notesAPI.update(note.id, { done: !note.done });
        setNotes((prev) => prev.map((n) => (n.id === note.id ? { ...n, done: !n.done } : n)));
      } catch (e: any) {
        setError(e?.message || String(e));
      }
    },
    [],
  );

  const remove = useCallback(async (note: NoteItem) => {
    try {
      await notesAPI.remove(note.id);
      setNotes((prev) => prev.filter((n) => n.id !== note.id));
    } catch (e: any) {
      setError(e?.message || String(e));
    }
  }, []);

  const visible = useMemo(() => {
    if (!showAll || kindFilter === 'all') return notes;
    return notes.filter((n) => scopeKind(n.scope) === kindFilter);
  }, [notes, kindFilter, showAll]);

  const allLabel = t('notes.scopeAll', { defaultValue: '全部' });
  const userLabel = t('notes.scopeUser', { defaultValue: '全局' });
  const currentLabel = scopeLabel(scope, allLabel, userLabel);
  const showScopeBadge = showAll && kindFilter === 'all';

  const chips: { id: 'all' | 'user' | 'agent' | 'group'; label: string }[] = [
    { id: 'all', label: allLabel },
    { id: 'user', label: userLabel },
    { id: 'agent', label: t('notes.scopeAgent', { defaultValue: '智能体' }) },
    { id: 'group', label: t('notes.scopeGroup', { defaultValue: '群' }) },
  ];

  return (
    <div className="flex-1 min-h-0 flex flex-col bg-panel" data-testid="notes-page">
      <div className="h-11 px-3 flex items-center gap-2 border-b border-border shrink-0">
        <StickyNote size={15} className="text-primary shrink-0" />
        <div className="text-[13px] font-medium text-textMain shrink-0">
          {t('notes.padTitle', { defaultValue: '便签' })}
        </div>
        {!showAll ? (
          <span className="rounded-full bg-primary/10 px-2 py-[1px] text-[10px] text-primary shrink-0">
            {currentLabel}
          </span>
        ) : null}
        <div className="flex-1" />
        <div className="flex items-center gap-1 rounded-lg border border-border px-2 py-1">
          <Search size={12} className="text-textMuted shrink-0" />
          <input
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              void load(e.target.value);
            }}
            placeholder={t('notes.searchPlaceholder', { defaultValue: '搜索便签…' })}
            className="w-40 bg-transparent text-[12px] text-textMain outline-none placeholder:text-textMuted/60"
          />
        </div>
      </div>

      <div
        className={`px-3 py-2 flex items-center gap-1.5 border-b border-border/60 shrink-0 ${
          showAll ? '' : 'hidden'
        }`}
      >
        {chips.map((c) => (
          <button
            key={c.id}
            type="button"
            onClick={() => setKindFilter(c.id)}
            className={`rounded-full px-2.5 py-1 text-[11px] transition-colors ${
              kindFilter === c.id
                ? 'bg-primary/10 text-primary'
                : 'text-textMuted hover:bg-black/[0.04] dark:hover:bg-white/[0.06]'
            }`}
          >
            {c.label}
          </button>
        ))}
      </div>

      <div className="flex-1 min-h-0 overflow-y-auto px-3 py-3">
        <div className="mx-auto max-w-2xl space-y-2">
          <div className="rounded-xl border border-border bg-panel p-2.5">
            <textarea
              ref={inputRef}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                  e.preventDefault();
                  void save();
                }
              }}
              onPaste={(e) => {
                // Screenshot → Ctrl+V is the fastest way to note a UI bug.
                const files = Array.from(e.clipboardData?.files || []);
                if (files.some((f) => f.type.startsWith('image/'))) {
                  e.preventDefault();
                  void uploadFiles(files);
                }
              }}
              rows={2}
              placeholder={t('notes.placeholder', { defaultValue: '随手记点什么…（⌘/Ctrl+Enter 保存）' })}
              className="w-full resize-none bg-transparent text-[13px] leading-relaxed text-textMain outline-none placeholder:text-textMuted/60"
            />
            {pending.length > 0 || uploading > 0 ? (
              <div className="mb-1.5 flex flex-wrap items-center gap-1.5">
                {pending.map((url) => (
                  <div key={url} className="group/shot relative h-14 w-14 overflow-hidden rounded-lg border border-border">
                    <img src={url} alt="" className="h-full w-full object-cover" />
                    <button
                      type="button"
                      aria-label={t('notes.removeImage', { defaultValue: '移除图片' })}
                      onClick={() => setPending((prev) => prev.filter((u) => u !== url))}
                      className="absolute right-0.5 top-0.5 rounded-full bg-black/60 p-0.5 text-white opacity-100 md:opacity-0 md:group-hover/shot:opacity-100"
                    >
                      <X size={10} />
                    </button>
                  </div>
                ))}
                {uploading > 0 ? (
                  <div className="flex h-14 w-14 items-center justify-center rounded-lg border border-dashed border-border text-textMuted">
                    <Loader2 size={14} className="animate-spin" />
                  </div>
                ) : null}
              </div>
            ) : null}
            <div className="flex items-center justify-between">
              <span className="text-[10px] text-textMuted/70">
                {showAll
                  ? t('notes.savesToGlobal', { defaultValue: '保存到「全局」便签' })
                  : currentLabel}
              </span>
              <div className="flex items-center gap-1.5">
              <input
                ref={fileRef}
                type="file"
                accept="image/*"
                multiple
                className="hidden"
                onChange={(e) => {
                  void uploadFiles(Array.from(e.target.files || []));
                  e.target.value = '';
                }}
              />
              <button
                type="button"
                disabled={uploading > 0 || pending.length >= MAX_PENDING_IMAGES}
                onClick={() => fileRef.current?.click()}
                title={t('notes.addImage', { defaultValue: '添加图片（也可直接粘贴截图）' })}
                className="inline-flex items-center gap-1 rounded-lg border border-border px-2 py-1 text-[11px] text-textMuted transition-colors hover:text-textMain disabled:opacity-40"
              >
                <ImagePlus size={11} />
                {t('notes.image', { defaultValue: '图片' })}
              </button>
              <button
                type="button"
                disabled={(!draft.trim() && pending.length === 0) || saving || uploading > 0}
                onClick={() => void save()}
                className="inline-flex items-center gap-1 rounded-lg bg-primary px-2.5 py-1 text-[11px] font-medium text-white disabled:opacity-40"
              >
                {saving ? <Loader2 size={11} className="animate-spin" /> : <Plus size={11} />}
                {t('notes.save', { defaultValue: '保存' })}
              </button>
              </div>
            </div>
          </div>

          {error ? <div className="text-[11px] text-red-500">{error}</div> : null}

          {loading && notes.length === 0 ? (
            <div className="flex items-center gap-2 py-6 text-[12px] text-textMuted">
              <Loader2 size={13} className="animate-spin" />
              {t('notes.loading', { defaultValue: '加载中…' })}
            </div>
          ) : null}

          {!loading && visible.length === 0 ? (
            <div className="py-10 text-center text-[12px] text-textMuted/70">
              {t('notes.empty', { defaultValue: '还没有便签' })}
            </div>
          ) : null}

          {visible.map((n) => (
            <div
              key={n.id}
              className="group/note rounded-xl border border-border bg-panel p-2.5 transition-colors hover:border-primary/30"
            >
              <div className="flex items-start gap-2">
                <button
                  type="button"
                  onClick={() => void toggleDone(n)}
                  aria-label={n.done ? 'undo' : 'done'}
                  className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
                    n.done
                      ? 'border-primary bg-primary text-white'
                      : 'border-border text-transparent hover:border-primary/60'
                  }`}
                >
                  <Check size={10} />
                </button>
                {editingId === n.id ? (
                  <div className="min-w-0 flex-1">
                    <textarea
                      value={editDraft}
                      onChange={(e) => setEditDraft(e.target.value)}
                      onPaste={(e) => {
                        const files = Array.from(e.clipboardData?.files || []);
                        if (files.some((f) => f.type.startsWith('image/'))) {
                          e.preventDefault();
                          void uploadFiles(files, 'edit');
                        }
                      }}
                      rows={3}
                      className="w-full resize-none rounded-lg border border-border bg-panel p-2 text-[13px] leading-relaxed text-textMain outline-none focus:border-primary/50"
                    />
                    {editImages.length > 0 || uploading > 0 ? (
                      <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                        {editImages.map((url) => (
                          <div key={url} className="group/eshot relative h-14 w-14 overflow-hidden rounded-lg border border-border">
                            <img src={url} alt="" className="h-full w-full object-cover" />
                            <button
                              type="button"
                              aria-label={t('notes.removeImage', { defaultValue: '移除图片' })}
                              onClick={() => setEditImages((prev) => prev.filter((u) => u !== url))}
                              className="absolute right-0.5 top-0.5 rounded-full bg-black/60 p-0.5 text-white"
                            >
                              <X size={10} />
                            </button>
                          </div>
                        ))}
                        {uploading > 0 ? (
                          <div className="flex h-14 w-14 items-center justify-center rounded-lg border border-dashed border-border text-textMuted">
                            <Loader2 size={14} className="animate-spin" />
                          </div>
                        ) : null}
                      </div>
                    ) : null}
                    <div className="mt-1.5 flex items-center gap-1.5">
                      <input
                        ref={editFileRef}
                        type="file"
                        accept="image/*"
                        multiple
                        className="hidden"
                        onChange={(e) => {
                          void uploadFiles(Array.from(e.target.files || []), 'edit');
                          e.target.value = '';
                        }}
                      />
                      <button
                        type="button"
                        onClick={() => editFileRef.current?.click()}
                        className="inline-flex items-center gap-1 rounded-lg border border-border px-2 py-1 text-[11px] text-textMuted transition-colors hover:text-textMain"
                      >
                        <ImagePlus size={11} />
                        {t('notes.image', { defaultValue: '图片' })}
                      </button>
                      <button
                        type="button"
                        data-testid="notes-edit-save"
                        disabled={(!editDraft.trim() && editImages.length === 0) || editSaving || uploading > 0}
                        onClick={() => void saveEdit(n)}
                        className="inline-flex items-center gap-1 rounded-lg bg-primary px-2.5 py-1 text-[11px] font-medium text-white disabled:opacity-40"
                      >
                        {editSaving ? <Loader2 size={11} className="animate-spin" /> : <Check size={11} />}
                        {t('notes.saveEdit', { defaultValue: '保存' })}
                      </button>
                      <button
                        type="button"
                        onClick={cancelEdit}
                        className="rounded-lg border border-border px-2.5 py-1 text-[11px] text-textMuted transition-colors hover:text-textMain"
                      >
                        {t('notes.cancelEdit', { defaultValue: '取消' })}
                      </button>
                    </div>
                  </div>
                ) : (
                <div className="min-w-0 flex-1">
                  <div
                    className={`whitespace-pre-wrap break-words text-[13px] leading-relaxed ${
                      n.done ? 'text-textMuted line-through' : 'text-textMain'
                    }`}
                  >
                    {n.content}
                  </div>
                  {n.images && n.images.length > 0 ? (
                    <div className="mt-1.5 flex flex-wrap gap-1.5">
                      {n.images.map((url) => (
                        <button
                          key={url}
                          type="button"
                          onClick={() => setPreview(url)}
                          className="h-20 w-20 overflow-hidden rounded-lg border border-border transition-transform hover:scale-[1.02]"
                          title={t('notes.viewImage', { defaultValue: '查看大图' })}
                        >
                          <img src={url} alt="" loading="lazy" className="h-full w-full object-cover" />
                        </button>
                      ))}
                    </div>
                  ) : null}
                  <div className="mt-1 flex items-center gap-1.5 text-[10px] text-textMuted/70">
                    {showScopeBadge ? (
                      <span className="rounded bg-black/[0.05] px-1.5 py-[1px] dark:bg-white/[0.08]">
                        {scopeLabel(n.scope, allLabel, userLabel)}
                      </span>
                    ) : null}
                    <span>{n.updated_at || n.created_at}</span>
                  </div>
                </div>
                )}
                <div className="flex shrink-0 flex-col gap-0.5">
                <button
                  type="button"
                  data-testid="notes-edit"
                  onClick={() => (editingId === n.id ? cancelEdit() : startEdit(n))}
                  aria-label={t('notes.edit', { defaultValue: '编辑' })}
                  title={t('notes.edit', { defaultValue: '编辑' })}
                  className="rounded-lg p-1 text-textMuted/50 transition-colors hover:bg-primary/10 hover:text-primary"
                >
                  <Pencil size={12} />
                </button>
                <button
                  type="button"
                  onClick={() => void remove(n)}
                  aria-label={t('notes.delete', { defaultValue: '删除' })}
                  className="rounded-lg p-1 text-textMuted/40 transition-colors hover:bg-red-500/10 hover:text-red-500"
                >
                  <Trash2 size={13} />
                </button>
                </div>
              </div>
            </div>
          ))}
        </div>
      </div>

      {preview ? (
        <div
          className="fixed inset-0 z-[60] flex items-center justify-center bg-black/70 p-6"
          onClick={() => setPreview(null)}
          data-testid="notes-image-preview"
        >
          <img
            src={preview}
            alt=""
            className="max-h-full max-w-full rounded-lg bg-white object-contain shadow-2xl"
          />
        </div>
      ) : null}
    </div>
  );
};
