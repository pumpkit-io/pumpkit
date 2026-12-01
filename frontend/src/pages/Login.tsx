import { useState, useEffect } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { Button } from '../components/ui/button';
import { CTA_CLASSES } from '@/components/blocks/cta-classes';
import { cn } from '@/lib/utils';
import { XLogo } from '@/components/XLogo';
import { CompanyFooter } from '@/features/legal/CompanyFooter';
import { useInstance } from '@/features/instance/useInstance';
import { PRIVACY_PATH, TERMS_PATH } from '@/features/legal/documents';
import { TEXT_LINK_CLASS } from '@/features/legal/textLink';
import { xSignInService } from '@/services/xSignInService';
import { redirectTo } from '@/lib/navigation';
import { track } from '../lib/analytics';
import { anonymousId } from '@/lib/analyticsClient';
import mascot from '@/assets/brand/mascot.svg';
import mascotHopWave from '@/assets/brand/mascot-hop-wave.gif';
import {
  ACCOUNT_DELETED_NOTICE,
  isSignInErrorCode,
  SIGN_IN_ERROR,
  type SignInErrorCode,
} from '../lib/session';

const SIGN_IN_ERROR_MESSAGES: Record<SignInErrorCode, string> = {
  [SIGN_IN_ERROR.invalidMagicLink]: 'That sign-in link is no longer available. Continue with X.',
  [SIGN_IN_ERROR.accountSuspended]: 'Your account has been suspended, so you cannot sign in.',
  [SIGN_IN_ERROR.signInFailed]: "We couldn't sign you in. Try again.",
  [SIGN_IN_ERROR.xEmailRequired]: 'Confirm an email address on X, then try signing in again.',
  [SIGN_IN_ERROR.xAuthorizationInvalid]:
    'This X authorization expired or is invalid. Continue with X again.',
  [SIGN_IN_ERROR.xAuthorizationCancelled]:
    'You cancelled X authorization. Continue with X when you are ready.',
  [SIGN_IN_ERROR.xPermissionsRequired]:
    'Allow all requested X permissions so Pumpkit can sign you in and publish your posts.',
  [SIGN_IN_ERROR.xAccountUnavailable]: 'This X account cannot sign in right now. Contact support.',
  [SIGN_IN_ERROR.xProviderFailed]: 'X is not answering right now. Try signing in again shortly.',
  [SIGN_IN_ERROR.emailNotAllowed]: "This site doesn't accept sign-ins from that email address.",
};

export function Login() {
  const location = useLocation();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [accountDeleted, setAccountDeleted] = useState(false);
  const { operator, app_name } = useInstance();
  const hasTerms = operator !== null;

  useEffect(() => {
    const params = new URLSearchParams(location.search);
    const code = params.get('error');
    if (isSignInErrorCode(code)) setError(SIGN_IN_ERROR_MESSAGES[code]);
    else if (params.get('notice') === ACCOUNT_DELETED_NOTICE) setAccountDeleted(true);
    else return;
    // Drop the query from the URL so a reload doesn't show the message again.
    window.history.replaceState({}, document.title, location.pathname);
  }, [location.search, location.pathname]);

  const continueWithX = async () => {
    setLoading(true);
    setError(null);
    track('login_x_clicked');
    try {
      redirectTo(await xSignInService.start(anonymousId()));
    } catch {
      setError("Couldn't open X. Try again.");
      setLoading(false);
    }
  };

  return (
    <div className="login grid min-h-screen bg-background text-foreground lg:grid-cols-2">
      <div className="flex flex-col">
        <main className="flex flex-1 items-center justify-center px-4 py-12">
          <div className="w-full max-w-[440px]">
            <div className="rounded-2xl border border-border bg-card p-8 shadow-raised sm:p-10">
              <img src={mascot} alt="" className="h-10 w-auto select-none" draggable={false} />
              <h1 className="mt-6 text-3xl font-normal leading-tight tracking-tight text-foreground">
                Welcome to {app_name}
              </h1>
              <p className="mt-3 text-base leading-relaxed text-muted-foreground">
                Write X posts that fit who you are and who you write for.
              </p>

              <div className="mt-8 grid gap-6">
                {accountDeleted && !error && (
                  <p
                    role="status"
                    className="rounded-lg border border-border bg-muted p-3 text-sm font-medium text-foreground"
                  >
                    Your account is deleted.
                  </p>
                )}
                {error && (
                  <div
                    role="alert"
                    className="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm font-medium text-destructive"
                  >
                    {error}
                  </div>
                )}
                <Button
                  variant="solid"
                  className={cn(CTA_CLASSES, 'h-11 w-full gap-[0.4em]')}
                  disabled={loading}
                  aria-busy={loading}
                  aria-label="Continue with X"
                  onClick={() => void continueWithX()}
                >
                  {loading ? 'Opening' : 'Continue with'}
                  <span className="inline-flex items-center">
                    <XLogo decorative />
                    {loading && '…'}
                  </span>
                </Button>
              </div>
            </div>
            {/* Informational only: Users accept the Terms at checkout (ADR 0010). */}
            {hasTerms && (
              <p className="mt-6 text-center text-xs leading-5 text-muted-foreground">
                By continuing, you agree to the{' '}
                <Link to={TERMS_PATH} className={TEXT_LINK_CLASS}>
                  Terms
                </Link>{' '}
                and acknowledge the{' '}
                <Link to={PRIVACY_PATH} className={TEXT_LINK_CLASS}>
                  Privacy Policy
                </Link>
                .
              </p>
            )}
          </div>
        </main>
        <CompanyFooter />
      </div>
      <aside className="hidden items-center justify-center border-l border-border bg-muted lg:flex">
        <picture>
          <source srcSet={mascot} media="(prefers-reduced-motion: reduce)" />
          <img
            src={mascotHopWave}
            alt=""
            className="w-72 select-none [image-rendering:pixelated]"
            draggable={false}
          />
        </picture>
      </aside>
    </div>
  );
}
