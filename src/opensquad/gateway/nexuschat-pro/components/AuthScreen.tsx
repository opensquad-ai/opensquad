import React, { useState, useEffect } from 'react';
import { User as UserIcon, Lock, ArrowRight, Mail, Eye, EyeOff, Languages } from 'lucide-react';
import { WorkspaceLandscape } from './WorkspaceLandscape';
import { useTranslation } from 'react-i18next';
import { setLanguage } from '../i18n';

interface AuthScreenProps {
  onLogin: (email: string, password: string) => Promise<void>;
  onRegister: (name: string, email: string, password: string) => Promise<void>;
  /**
   * True on a fresh deployment where no web account exists yet — the form
   * opens in sign-up mode and the "switch to login" link is hidden (no
   * point telling the user to log in to a system with no users).
   */
  isFirstTime?: boolean;
  /**
   * True when a web account already exists, or when the status probe
   * failed. The form is locked to sign-in mode and the "switch to sign
   * up" link is hidden (the backend would 403 a second registration
   * anyway).
   */
  registrationClosed?: boolean;
}

export const AuthScreen: React.FC<AuthScreenProps> = ({
  onLogin,
  onRegister,
  isFirstTime = false,
  registrationClosed = false,
}) => {
  const { t, i18n } = useTranslation();
  // First-time flow forces sign-up mode; registration-closed flow forces
  // sign-in mode. The setter is exposed so the (rare) "neither" case
  // — a system that allows manual account creation but isn't fresh — can
  // still let the user toggle between the two.
  const [isLogin, setIsLogin] = useState<boolean>(!isFirstTime);
  const [showPassword, setShowPassword] = useState(false);

  // When the first-time / closed flags change after mount (e.g. the
  // status endpoint resolves late on a refresh), keep the form in sync
  // with what the parent knows about the backend state.
  useEffect(() => {
    if (isFirstTime) setIsLogin(false);
    else if (registrationClosed) setIsLogin(true);
  }, [isFirstTime, registrationClosed]);
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState<string>('');

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setIsSubmitting(true);

    try {
      if (isLogin) {
        await onLogin(email, password);
      } else {
        if (!name.trim()) {
          setError(t('auth.nameRequired'));
          setIsSubmitting(false);
          return;
        }
        await onRegister(name, email, password);
      }
    } catch (err: any) {
      const rawMsg = (err && typeof err.message === 'string') ? err.message : '';
      // Map server-side "Registration closed" to a localized message so the
      // error banner is not language-mixed (backend default is English).
      if (/registration closed/i.test(rawMsg)) {
        setError(t('auth.registrationClosed'));
      } else {
        setError(rawMsg && rawMsg.trim() ? rawMsg : t('auth.authFailed'));
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className="os-auth h-full w-full relative overflow-y-auto bg-stage text-textMain">
      <header className="flex items-center justify-between px-5 sm:px-9 py-5">
        <div className="flex items-center gap-2.5 font-semibold tracking-tight text-[18px]">
          <svg viewBox="0 0 32 32" width="32" height="32" aria-hidden="true" className="text-onPrimary bg-primary rounded-[9px]">
            <path d="M10 10H22V22H10ZM10 10l12 12M22 10 10 22" fill="none" stroke="currentColor" opacity=".63" />
            {[10, 22].flatMap(x => [10, 22].map(y => <circle key={x * 32 + y} cx={x} cy={y} r="2.8" fill="currentColor"/>))}
          </svg>
          OpenSquad
        </div>
        <button type="button" onClick={() => setLanguage(i18n.language === 'zh' ? 'en' : 'zh')}
          className="flex items-center gap-1.5 px-3 py-2 rounded-lg text-[13px] font-medium text-textMuted hover:text-primary hover:bg-primary/5">
          <Languages size={16} />{i18n.language === 'zh' ? 'English' : '中文'}
        </button>
      </header>
      <main className="os-auth-main px-4">
        <div className="os-auth-panel border border-border bg-panel w-full rounded-2xl">
          <WorkspaceLandscape className="os-auth-art text-primary" />
          <div className="os-auth-form">
            <div className="mb-6 text-center">
              <h1 className="text-2xl font-semibold tracking-tight">{isLogin ? t('auth.welcomeBack') : t('auth.createAccount')}</h1>
              <p className="text-textMuted text-sm mt-2">{t(isLogin ? 'auth.continueLogin' : 'auth.continueRegister')}</p>
            </div>

            {error && (
              <div role="alert" className="mb-4 p-3 rounded-lg border border-red-500/25 bg-red-500/5 text-red-700 dark:text-red-300 text-sm">
                {error}
              </div>
            )}

            <form onSubmit={handleSubmit} className="space-y-4" noValidate>
              {/* Name field for Sign Up */}
              {!isLogin && (
                <div className="space-y-1">
                  <label htmlFor="os-auth-name" className="text-[13px] font-medium">{t('auth.nameLabel')}</label>
                  <div className="relative">
                    <UserIcon className="absolute left-3 top-3 text-textMuted" size={18} />
                    <input
                      type="text"
                      id="os-auth-name" autoComplete="name" value={name}
                      onChange={(e) => setName(e.target.value)}
                      className="w-full pl-10 pr-4 py-2.5 bg-panel border border-border rounded-lg focus:outline-none focus:border-primary focus:ring-2 focus:ring-primary/10 transition-colors text-sm text-textMain placeholder:text-textMuted/50"
                      placeholder={t('auth.namePlaceholder')}
                      required={!isLogin}
                    />
                  </div>
                </div>
              )}

              <div className="space-y-1">
                <label htmlFor="os-auth-email" className="text-[13px] font-medium">{t('auth.emailLabel')}</label>
                <div className="relative">
                  <Mail className="absolute left-3 top-3 text-textMuted" size={18} />
                    <input
                      type="text"
                      id="os-auth-email" inputMode="email"
                      autoComplete="username"
                      data-testid="auth-email"
                      value={email}
                      onChange={(e) => setEmail(e.target.value)}
                      className="w-full pl-10 pr-4 py-2.5 bg-panel border border-border rounded-lg focus:outline-none focus:border-primary focus:ring-2 focus:ring-primary/10 transition-colors text-sm text-textMain placeholder:text-textMuted/50"
                      placeholder={t('auth.emailPlaceholder')}
                      required
                      autoFocus
                    />
                </div>
              </div>

              <div className="space-y-1">
                <label htmlFor="os-auth-password" className="text-[13px] font-medium">{t('auth.passwordLabel')}</label>
                <div className="relative">
                  <Lock className="absolute left-3 top-3 text-textMuted" size={18} />
                  <input
                    id="os-auth-password"
                    type={showPassword ? 'text' : 'password'}
                    autoComplete={isLogin ? 'current-password' : 'new-password'}
                    data-testid="auth-password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    className="w-full pl-10 pr-4 py-2.5 bg-panel border border-border rounded-lg focus:outline-none focus:border-primary focus:ring-2 focus:ring-primary/10 transition-colors text-sm text-textMain placeholder:text-textMuted/50"
                    placeholder={t('auth.passwordPlaceholder')}
                    required
                    minLength={6}
                  />
                  <button type="button"
                    className="absolute inset-y-0 right-0 px-3 text-textMuted hover:text-primary rounded-lg"
                    onClick={() => setShowPassword(current => !current)}
                    aria-label={t(showPassword ? 'auth.conceal' : 'auth.reveal')}>
                    {showPassword ? <EyeOff size={17} /> : <Eye size={17} />}
                  </button>
                </div>
              </div>

              <button
                type="submit"
                data-testid="auth-submit"
                disabled={isSubmitting}
                className="w-full py-3 bg-primary hover:bg-primary/90 text-onPrimary rounded-lg font-semibold transition-colors flex items-center justify-center gap-2 mt-2 disabled:opacity-70 disabled:cursor-not-allowed"
              >
                {isSubmitting ? t('auth.processing') : (isLogin ? t('auth.signIn') : t('auth.register'))} <ArrowRight size={18} />
              </button>
            </form>

            {/* Mode toggle: hidden when the backend state forces one direction
                (first-time forces sign-up, registration-closed forces sign-in). */}
            {!isFirstTime && !registrationClosed && (
              <div className="mt-6 text-center">
                <p className="text-sm text-textMuted">
                  {isLogin ? t('auth.noAccount') : t('auth.hasAccount')}
                  <button
                    onClick={() => {
                      setShowPassword(false);
                      setIsLogin(!isLogin);
                      setError('');
                    }}
                    className="text-primary font-semibold ml-1 hover:underline"
                  >
                    {isLogin ? t('auth.signUp') : t('auth.logIn')}
                  </button>
                </p>
              </div>
            )}
          </div>
        </div>
      </main>
    </div>
  );
};
