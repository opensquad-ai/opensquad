/**
 * 版面切换：Work / Code 两段 + 一旁的「聊天」开关。
 *
 * 「聊天」不是第三个 Work/Code 面版 —— 它换掉整个 Web 版面（左侧变通讯录，
 * 右侧是聊天窗口），所以它是一个独立开关，而不是同一个 tablist 里的第三段。
 * 点回去即恢复原来的 Work/Code 会话列表版面。
 */
import React from 'react';
import { useTranslation } from 'react-i18next';
import { BookOpen, Code2, MessageCircle } from 'lucide-react';

export type UiMode = 'classic' | 'solo';

interface UiModeSwitchProps {
  uiMode: UiMode;
  onUiModeChange?: (mode: UiMode) => void;
  /** 聊天（通讯录）版面是否开启。 */
  chatUi: boolean;
  onChatUiChange?: (on: boolean) => void;
}

const MODES: Array<{ id: UiMode; icon: React.ReactNode; labelKey: string; hintKey: string }> = [
  {
    id: 'classic',
    icon: <BookOpen size={13} strokeWidth={1.75} className="shrink-0 opacity-80" />,
    labelKey: 'aiChat.uiModeClassic',
    hintKey: 'aiChat.uiModeClassicHint',
  },
  {
    id: 'solo',
    icon: <Code2 size={13} strokeWidth={1.75} className="shrink-0 opacity-80" />,
    labelKey: 'aiChat.uiModeSolo',
    hintKey: 'aiChat.uiModeSoloHint',
  },
];

export const UiModeSwitch: React.FC<UiModeSwitchProps> = ({
  uiMode,
  onUiModeChange,
  chatUi,
  onChatUiChange,
}) => {
  const { t } = useTranslation();
  return (
    <div className="os-mode-strip">
      <div role="tablist" className="flex min-w-0 flex-1 gap-0.5" aria-label={t('aiChat.uiModeLabel')}>
        {MODES.map(m => (
          <button key={m.id} type="button" role="tab"
            aria-selected={!chatUi && uiMode === m.id}
            onClick={() => onUiModeChange?.(m.id)} title={t(m.hintKey)}>
            {m.icon}
            <span className="truncate">{t(m.labelKey)}</span>
          </button>
        ))}
      </div>
      <button type="button" aria-pressed={chatUi} onClick={() => onChatUiChange?.(!chatUi)}
        title={t('aiChat.uiModeChatHint')}>
        <MessageCircle size={14} strokeWidth={1.75} className="shrink-0" />
        <span>{t('aiChat.uiModeChat')}</span>
      </button>
    </div>
  );
};

export default UiModeSwitch;
