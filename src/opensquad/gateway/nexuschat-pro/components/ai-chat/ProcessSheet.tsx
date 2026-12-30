import React, { useEffect } from 'react';
import { createPortal } from 'react-dom';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

/**
 * ProcessSheet — 手机端的「过程」抽屉：回合结束后，思考 + 工具流折成一行，
 * 点开从底部滑出一整块看细节（参考 TRAE 的过程面板）。
 *
 * 只有手机端用它：桌面端行内展开就够，多一层抽屉反而挡住上下文。
 */
export interface ProcessSheetProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: React.ReactNode;
}

export const ProcessSheet: React.FC<ProcessSheetProps> = ({ open, title, onClose, children }) => {
  const { t } = useTranslation();

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  if (!open) return null;

  return createPortal(
    <div className="fixed inset-0 z-[70]" data-testid="process-sheet">
      <div
        className="os-sheet-backdrop absolute inset-0 bg-black/40"
        onClick={onClose}
        aria-hidden
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={title}
        className="os-sheet-panel absolute inset-x-0 bottom-0 flex max-h-[85vh] flex-col rounded-t-2xl bg-panel shadow-2xl"
        style={{ paddingBottom: 'env(safe-area-inset-bottom)' }}
      >
        <div className="shrink-0 pt-2">
          <div className="mx-auto h-1 w-9 rounded-full bg-black/15 dark:bg-white/20" />
          <div className="mt-1.5 flex items-center gap-2 px-3 pb-2">
            <span className="shrink-0 text-[13px] font-semibold text-textMain">
              {t('aiChat.toolFlow.sheetTitle')}
            </span>
            <span className="min-w-0 flex-1 truncate text-[11px] text-textMuted">{title}</span>
            <button
              type="button"
              onClick={onClose}
              data-testid="process-sheet-close"
              aria-label={t('common.close')}
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-textMuted active:bg-black/[0.06] dark:active:bg-white/10"
            >
              <X size={16} />
            </button>
          </div>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-3 pb-3">{children}</div>
      </div>
    </div>,
    document.body,
  );
};

export default ProcessSheet;
