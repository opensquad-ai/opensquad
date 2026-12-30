/**
 * New-session hero: soft tip + time-of-day greeting above the centered composer.
 */
import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { WorkspaceLandscape } from '../WorkspaceLandscape';
import { getDayPeriod, pickGreeting, pickTip } from '../../utils/newChatGreetings';

export interface NewChatLandingProps {
  /** Stable seed so title/tip don't flicker while landing is open */
  seedKey?: string;
  className?: string;
}

export const NewChatLanding: React.FC<NewChatLandingProps> = ({ seedKey, className = '' }) => {
  const { i18n } = useTranslation();
  // Re-pick greeting/tip when language switches so Chinese ↔ English swap immediately.
  const langKey = i18n.language || 'zh';
  const period = useMemo(() => getDayPeriod(), [seedKey, langKey]);
  const tip = useMemo(() => pickTip(seedKey), [seedKey, langKey]);
  const title = useMemo(() => pickGreeting(period, seedKey), [period, seedKey, langKey]);

  return (
    <div
      className={`os-new-chat-landing flex flex-col items-center text-center px-4 select-none ${className}`}
      aria-hidden={false}
    >
      <WorkspaceLandscape className="os-panorama text-primary" />
      <h1 className="max-w-2xl font-semibold tracking-tight text-textMain leading-snug">
        {title}
      </h1>
      <p className="max-w-xl text-[13px] leading-relaxed text-textMuted mt-2">{tip}</p>
    </div>
  );
};
