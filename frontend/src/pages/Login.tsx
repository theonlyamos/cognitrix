import { useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { KeyRound, MonitorSmartphone, Network, X } from 'lucide-react';
import { signInFromTailnet } from '@/lib/tailscale';
import { Link, useNavigate } from 'react-router-dom';
import { AuthShell, Choice } from '@/components/auth/AuthShell';
import { Constellation, type Link as StarLink, type Star } from '@/components/auth/Constellation';
import { appWindowHeaders } from '@/lib/appWindow';
import { forgetPerson, initials, knownPeople, signedOutHere } from '@/lib/knownPeople';
import Welcome from '@/pages/Welcome';
import { useUser } from '@/context/AppContext';
import { api, errorMessage } from '@/lib/api';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import OAuthButtons from '@/components/OAuthButtons';
import { useT, tr } from '@/lib/i18n';
import { takeAfterSignIn } from '@/lib/afterSignIn';
import { codeFromAddress, formatCode } from '@/lib/signIns';
import { desktop, isDesktop } from '@/lib/desktop';
import {
  autofillAvailable, browserStepStatus, browserStepUrl, canUsePasskeysHere, cancelBrowserStep, localhostAddress, otherAddress,
  signInWithPasskey, startBrowserStep, wasCanceled, type BrowserStep, type SignedIn,
} from '@/lib/passkeys';
import { cn } from '@/lib/utils';

/** Fresh autofill challenge before the server's 5 minutes run out. */
const AUTOFILL_RENEW_MS = 4 * 60 * 1000;

export default function Login() {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const { login } = useUser();
  const navigate = useNavigate();
  const t = useT();
  const [options, setOptions] = useState({
    signup_open: true, password_reset_by_email: false, code_sign_in: true, passkeys: false, passkey_handoff: false, passkey_address: '',
    tailscale_login: '', first_run: false, open_here: false, this_device: '', devices: 1,
  });
  const [loaded, setLoaded] = useState(false);
  const [people, setPeople] = useState(knownPeople);
  const [usePassword, setUsePassword] = useState(false);
  const [opening, setOpening] = useState(false);
  // Only the desktop app's own window can open without signing in; a browser on
  // the same engine keeps the ordinary sign-in.
  const openHereOk = options.open_here && isDesktop();
  const [initialCode] = useState(codeFromAddress);
  const [mode, setMode] = useState<'password' | 'code'>(initialCode ? 'code' : 'password');
  const [code, setCode] = useState(initialCode);

  // A scanned QR code puts the code in the address: keep it out of history once read.
  useEffect(() => {
    if (initialCode) window.history.replaceState(null, '', window.location.pathname + window.location.search);
  }, [initialCode]);
  const [forgotEmail, setForgotEmail] = useState('');
  const [forgotOpen, setForgotOpen] = useState(false);
  const [forgotState, setForgotState] = useState<'idle' | 'sending' | 'sent' | 'failed'>('idle');

  useEffect(() => {
    api.get('/auth/options').then(({ data }) => {
      // A new server: say where its database and job queue are first.
      if (data.server_setup) navigate('/setup', { replace: true });
      else setOptions((o) => ({ ...o, ...data }));
      setLoaded(true);
    }).catch(() => setLoaded(true));
  }, [navigate]);

  const sendReset = async (e: React.FormEvent) => {
    e.preventDefault();
    setForgotState('sending');
    try {
      await api.post('/auth/forgot', { email: forgotEmail || email });
      setForgotState('sent');
    } catch {
      setForgotState('failed');
    }
  };

  // ---- Passkeys -------------------------------------------------------------
  const passkeyHere = canUsePasskeysHere();
  const showPasskey = options.passkeys && (passkeyHere || options.passkey_handoff);
  const [passkeyBusy, setPasskeyBusy] = useState(false);
  const [browserStep, setBrowserStep] = useState<BrowserStep | null>(null);
  const autofill = useRef<AbortController | null>(null);

  const signedIn = (data: SignedIn) => {
    login(data.user as unknown as Parameters<typeof login>[0], data.access_token);
    navigate(takeAfterSignIn());
  };

  // The browser offers saved passkeys in the email field's autofill. The
  // server's challenge lasts 5 minutes, so a page left open gets a fresh one
  // every 4 minutes (and after an expired answer) instead of going dead.
  useEffect(() => {
    if (!options.passkeys || !passkeyHere || mode !== 'password') return;
    const page = new AbortController();
    autofill.current = page;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const round = () => {
      if (page.signal.aborted) return;
      const ctrl = new AbortController();
      page.signal.addEventListener('abort', () => ctrl.abort(), { once: true });
      clearTimeout(timer);
      timer = setTimeout(() => { ctrl.abort(); round(); }, AUTOFILL_RENEW_MS);
      signInWithPasskey({ conditional: true, signal: ctrl.signal }).then(signedIn).catch((err) => {
        if (page.signal.aborted || ctrl.signal.aborted) return;
        // Only the server's answer is worth showing here: the browser's own autofill
        // errors (no passkey, prompt dismissed) are not something the person asked for.
        if (axios.isAxiosError(err)) {
          const detail = String((err.response?.data as { detail?: string })?.detail ?? '');
          if (/expired/i.test(detail)) { round(); return; }
          setError(errorMessage(err, tr('ui.login.thatPasskeyDidNotWork')));
        }
      });
    };
    autofillAvailable().then((ok) => { if (ok) round(); });
    return () => { clearTimeout(timer); page.abort(); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [options.passkeys, passkeyHere, mode]);

  const handlePasskey = async () => {
    setError('');
    autofill.current?.abort();
    if (!passkeyHere) {
      // The desktop app's window can't show the prompt: finish in the browser.
      setPasskeyBusy(true);
      try {
        setBrowserStep(await startBrowserStep('sign_in'));
      } catch (err) {
        setError(errorMessage(err, tr('ui.login.couldNotOpenTheBrowser')));
      } finally {
        setPasskeyBusy(false);
      }
      return;
    }
    setPasskeyBusy(true);
    try {
      signedIn(await signInWithPasskey());
    } catch (err) {
      if (!wasCanceled(err)) setError(errorMessage(err, tr('ui.login.thatPasskeyDidNotWork')));
    } finally {
      setPasskeyBusy(false);
    }
  };

  // Desktop app: wait for the browser to finish the passkey step.
  useEffect(() => {
    if (!browserStep) return;
    let alive = true;
    const timer = setInterval(() => {
      browserStepStatus(browserStep.secret).then((s) => {
        if (!alive) return;
        if (s.status === 'done' && s.kind === 'sign_in') {
          alive = false;
          setBrowserStep(null);
          signedIn(s);
        } else if (s.status === 'expired') {
          setBrowserStep(null);
          setError(tr('ui.login.thePasskeyStepExpiredTry'));
        }
      }).catch(() => {});
    }, 1500);
    return () => { alive = false; clearInterval(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [browserStep]);

  const cancelStep = () => {
    if (browserStep) void cancelBrowserStep(browserStep.secret).catch(() => {});
    setBrowserStep(null);
  };

  const passkeyButton = showPasskey ? (
    <button
      type="button"
      onClick={() => void handlePasskey()}
      disabled={passkeyBusy || !!browserStep}
      className={cn('flex h-12 w-full items-center justify-center gap-2.5 rounded-[10px] text-[15px] font-bold transition-colors disabled:opacity-60',
        openHereOk ? 'border border-line bg-panel hover:bg-panel-2' : 'bg-accent text-accent-foreground hover:bg-accent/90')}
    >
      <KeyRound size={17} aria-hidden />
      {passkeyBusy ? tr('ui.login.waitingForYourPasskey') : tr('ui.login.signInWithAPasskey')}
    </button>
  ) : null;
  // ---- Tailscale: this browser's Tailscale login is linked to an account ------
  const [tailnetBusy, setTailnetBusy] = useState(false);
  const handleTailnet = async () => {
    setError('');
    setTailnetBusy(true);
    try {
      signedIn(await signInFromTailnet());
    } catch (err) {
      setError(errorMessage(err, tr('ui.login.couldNotSignInFromTailnet')));
    } finally {
      setTailnetBusy(false);
    }
  };
  const tailnetButton = options.tailscale_login ? (
    <button
      type="button"
      onClick={() => void handleTailnet()}
      disabled={tailnetBusy}
      className="flex h-11 w-full items-center justify-center gap-2.5 rounded-md border border-line bg-panel px-3 text-[14px] font-medium transition-colors hover:bg-panel-2 disabled:opacity-60"
    >
      <Network size={16} aria-hidden className="flex-none" />
      <span className="min-w-0 truncate">{tailnetBusy ? tr('ui.login.signingInFromTailnet') : tr('ui.login.continueAsLogin', { login: options.tailscale_login })}</span>
    </button>
  ) : null;
  const atLocalhost = options.passkeys && !isDesktop() && !passkeyHere ? localhostAddress() : '';
  // Opened at an IP address or over plain http: passkeys work at the server's secure address.
  const secureAddress = options.passkeys && !isDesktop() && !passkeyHere && !atLocalhost ? otherAddress(options.passkey_address) : '';

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setLoading(true);
    try {
      const { data } = await api.post('/auth/login', {
        username: email, password, ...(isDesktop() ? { device_name: 'Cognitrix desktop app', device_kind: 'desktop' } : {}),
      });
      login(data.user, data.access_token);
      navigate(takeAfterSignIn());
    } catch (err) {
      setError(errorMessage(err, t('login.wrong')));
    } finally {
      setLoading(false);
    }
  };

  const handleCode = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setLoading(true);
    try {
      const { data } = await api.post('/auth/code-sign-in', {
        code, ...(isDesktop() ? { device_name: 'Cognitrix desktop app', device_kind: 'desktop' } : {}),
      });
      login(data.user, data.access_token);
      navigate(takeAfterSignIn());
    } catch (err) {
      setError(errorMessage(err, tr('ui.login.thatCodeDidNotWork')));
    } finally {
      setLoading(false);
    }
  };

  // ---- The desktop app opens straight in for the one person using this device ----
  const openHere = async () => {
    setError('');
    setOpening(true);
    try {
      const { data } = await api.post('/auth/this-device', {}, { headers: await appWindowHeaders() });
      signedIn(data);
    } catch (err) {
      setError(errorMessage(err, tr('ui.login.couldNotOpenThisDevice')));
      setOpening(false);
    }
  };
  useEffect(() => {
    // Not right after someone signed out here: then it waits for the button.
    if (loaded && openHereOk && !signedOutHere()) void openHere();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loaded, openHereOk]);

  if (loaded && options.first_run) return <Welcome options={options} />;

  const device = (options.this_device || '').length > 22 ? `${options.this_device.slice(0, 21)}…` : options.this_device;
  const others = Math.max(0, Math.min(5, (options.devices || 1) - 1));
  const spots: [number, number][] = [[470, 190], [160, 560], [460, 600], [120, 200], [600, 420]];
  const stars: Star[] = [
    { x: 300, y: 330, label: device || tr('ui.login.thisDevice'), sub: options.devices > 1 ? tr('ui.login.countDevicesPaired', { count: options.devices }) : tr('ui.login.thisDevice'), state: 'me' },
    ...spots.map(([x, y], i): Star => ({ x, y, state: i < others ? 'on' : 'ghost' })).slice(0, Math.max(others, 3)),
  ];
  const links: StarLink[] = stars.slice(1).map((s, i): StarLink => [0, i + 1, s.state === 'ghost' ? 'ghost' : undefined]);
  const showPasswordForm = !showPasskey || usePassword || !!email && !passkeyHere;
  const approveChoice = options.code_sign_in && mode !== 'code' ? (
    <Choice icon={<MonitorSmartphone size={19} aria-hidden />} onClick={() => { setMode('code'); setError(''); }}
      title={tr('ui.login.approveFromAnotherDevice')} detail={tr('ui.login.makeACodeOnADevice')} />
  ) : null;
  const pick = (who: string) => { setEmail(who); setMode('password'); setError(''); };

  return (
    <AuthShell
      sky={<Constellation stars={stars} links={links} />}
      footer={<p className="font-mono text-[11.5px] text-fg-dim">{t('login.terms')}</p>}
    >
      <h1 className="text-[34px] font-bold leading-[1.05] tracking-tight sm:text-[40px]">
        {openHereOk ? tr('ui.login.welcomeBack') : people.length ? tr('ui.login.whoSHere') : t('login.title')}
      </h1>
      <p className="mt-2.5 text-fg-dim">
        {device ? tr('ui.login.signInOnDevice', { device }) : t('login.subtitle')}
      </p>

      {people.length > 0 && !openHereOk && (
        <div role="radiogroup" aria-label={tr('ui.login.peopleWhoSignedInHere')} className="mt-6 flex flex-wrap gap-4">
          {people.map((p) => {
            const on = email.toLowerCase() === p.email.toLowerCase();
            return (
              <div key={p.email} className="group relative w-16 text-center">
                <button type="button" role="radio" aria-checked={on} onClick={() => pick(p.email)} title={p.email}
                  className="flex w-full flex-col items-center gap-1.5 rounded-lg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent">
                  <span className={cn('grid h-14 w-14 place-items-center rounded-full text-[19px] font-bold',
                    on ? 'bg-accent text-accent-foreground ring-[3px] ring-accent/35' : 'bg-panel-2 text-fg')}>{initials(p.name, p.email)}</span>
                  <span className={cn('block w-full truncate text-[13px]', on ? 'font-bold' : 'text-fg-dim')}>{p.name || p.email.split('@')[0]}</span>
                </button>
                {/* A mouse gets a small x on the corner when it hovers. A touch
                    screen gets its own Forget button under the name instead,
                    so a tap on the picture can never land on it. */}
                <button type="button" aria-label={tr('ui.login.forgetName', { name: p.name || p.email })}
                  onClick={() => { forgetPerson(p.email); setPeople(knownPeople()); if (on) setEmail(''); }}
                  className="absolute -right-1 -top-1 hidden h-6 w-6 place-items-center rounded-full border border-line bg-panel text-fg-dim hover:text-fg group-hover:grid group-focus-within:grid [@media(pointer:coarse)]:!hidden">
                  <X size={12} aria-hidden />
                </button>
                <button type="button" aria-label={tr('ui.login.forgetName', { name: p.name || p.email })}
                  onClick={() => { forgetPerson(p.email); setPeople(knownPeople()); if (on) setEmail(''); }}
                  className="mt-0.5 hidden min-h-9 w-full items-center justify-center rounded-md text-[12px] text-fg-dim hover:text-fg [@media(pointer:coarse)]:flex">
                  {tr('ui.login.forget')}
                </button>
              </div>
            );
          })}
          <button type="button" onClick={() => { setEmail(''); setMode('password'); setUsePassword(true); }}
            className="flex w-16 flex-col items-center gap-1.5 text-[13px] text-fg-dim hover:text-fg">
            <span className="grid h-14 w-14 place-items-center rounded-full border-2 border-dashed border-line text-[20px]" aria-hidden>+</span>
            {tr('ui.login.someoneElse')}
          </button>
        </div>
      )}

      <div className="mt-6 space-y-2.5">
        {openHereOk && (
          <Button type="button" onClick={() => void openHere()} disabled={opening} className="h-12 w-full text-[16px]">
            {opening ? tr('ui.login.opening') : tr('ui.login.openCognitrix')}
          </Button>
        )}
        <OAuthButtons mode="signin" first={tailnetButton || passkeyButton || approveChoice ? <>{passkeyButton}{tailnetButton}{approveChoice}</> : null} />
        {browserStep && (
          <div role="status" className="rounded-lg border border-line bg-panel-2 px-3.5 py-3 text-[13px] leading-snug">
            <p className="font-medium">{tr('ui.login.finishInYourBrowser')}</p>
            <p className="mt-1 text-fg-dim">{tr('ui.login.weOpenedYourBrowserUse')}</p>
            <div className="mt-2 flex flex-wrap gap-3">
              <button type="button" className="text-accent-ink hover:underline"
                onClick={() => void desktop.openExternal(browserStepUrl(browserStep))}>{tr('ui.login.openItAgain')}</button>
              <button type="button" className="text-fg-dim hover:underline" onClick={cancelStep}>{tr('ui.login.cancel')}</button>
            </div>
          </div>
        )}
      </div>

      {atLocalhost && (
        <p className="mt-5 text-[12.5px] leading-snug text-fg-dim">
          {tr('ui.login.passkeysDonTWorkOn')}{' '}
          <a href={atLocalhost} className="text-accent-ink hover:underline">{tr('ui.login.openThisPageAtLocalhost')}</a>
        </p>
      )}
      {secureAddress && (
        <p className="mt-5 text-[12.5px] leading-snug text-fg-dim">
          {tr('ui.login.passkeysNeedASecureAddress')}{' '}
          <a href={secureAddress} className="text-accent-ink hover:underline">{tr('ui.login.openThisPageAtAddress', { address: secureAddress })}</a>
        </p>
      )}

      {mode === 'code' && options.code_sign_in ? (
        <form onSubmit={handleCode} className="mt-6 space-y-4">
          <div className="space-y-1.5">
            <label htmlFor="signin-code" className="block text-[13px] font-medium">{tr('ui.login.codeFromASignedInDevice')}</label>
            <Input id="signin-code" value={code} onChange={(e) => setCode(formatCode(e.target.value))}
              placeholder="XXXX-XXXX" required autoComplete="one-time-code" autoCapitalize="characters" spellCheck={false}
              inputMode="text" autoFocus className="h-12 text-center font-mono text-[20px] tracking-[0.2em]" />
          </div>
          <p className="text-[13px] leading-relaxed text-fg-dim">{tr('ui.login.onADeviceWhereYou')}</p>
          {error && (
            <p role="alert" className="border-l-2 border-danger bg-danger/5 px-3 py-2 text-[13px] text-danger-ink">{error}</p>
          )}
          <Button type="submit" disabled={loading || code.length !== 9} className="h-12 w-full">
            {loading ? (
              <span className="inline-flex items-center gap-2"><Spinner /> {t('login.submitting')}</span>
            ) : (
              <>{t('login.submit')} <span aria-hidden>→</span></>
            )}
          </Button>
          <button type="button" onClick={() => { setMode('password'); setError(''); }} className="min-h-11 text-[14px] text-accent-ink hover:underline md:min-h-0">
            {tr('ui.login.otherWaysToSignIn')}
          </button>
        </form>
      ) : (
        <form onSubmit={handleLogin} className="mt-6 space-y-4">
          <div className="space-y-1.5">
            <label htmlFor="email" className="block text-[13px] font-medium">{tr('ui.welcome.email')}</label>
            <Input id="email" type="email" value={email} onChange={(e) => setEmail(e.target.value)}
              placeholder="you@example.com" required autoComplete="username webauthn" autoFocus={!people.length && !openHereOk} />
          </div>
          {showPasswordForm ? (
            <>
              <div className="space-y-1.5">
                <label htmlFor="password" className="block text-[13px] font-medium">{tr('ui.welcome.password')}</label>
                <Input id="password" type="password" value={password} onChange={(e) => setPassword(e.target.value)}
                  required autoComplete="current-password" autoFocus={usePassword && !!email} />
              </div>
              {error && (
                <p role="alert" className="border-l-2 border-danger bg-danger/5 px-3 py-2 text-[13px] text-danger-ink">{error}</p>
              )}
              <Button type="submit" variant={showPasskey || openHereOk ? 'outline' : 'primary'} disabled={loading} className="h-12 w-full">
                {loading ? (
                  <span className="inline-flex items-center gap-2"><Spinner /> {t('login.submitting')}</span>
                ) : (
                  <>{t('login.submit')} <span aria-hidden>→</span></>
                )}
              </Button>
              {loading && <span role="status" className="sr-only">{t('login.submitting')}</span>}
            </>
          ) : (
            <>
              {error && (
                <p role="alert" className="border-l-2 border-danger bg-danger/5 px-3 py-2 text-[13px] text-danger-ink">{error}</p>
              )}
              <button type="button" onClick={() => setUsePassword(true)} className="min-h-11 text-[14px] font-medium text-accent-ink hover:underline md:min-h-0">
                {tr('ui.login.usePasswordInstead')}
              </button>
            </>
          )}
        </form>
      )}

      {showPasswordForm && mode !== 'code' && (
        <div className="mt-4 text-sm text-fg-dim">
          <button type="button" aria-expanded={forgotOpen} onClick={() => setForgotOpen((v) => !v)}
            className="min-h-11 text-accent-ink underline-offset-2 hover:underline md:min-h-0">
            {t('login.forgot')}
          </button>
          {!forgotOpen ? null : options.password_reset_by_email ? (
            forgotState === 'sent' ? (
              <p role="status" className="mt-2 leading-relaxed">
                {t('login.forgot.sent')}
              </p>
            ) : (
              <form onSubmit={sendReset} className="mt-2 space-y-2" aria-label={tr('ui.login.resetPasswordByEmail')}>
                <Input type="email" required aria-label={tr('ui.login.yourAccountEmail')} placeholder="you@example.com"
                  value={forgotEmail || email} onChange={(e) => setForgotEmail(e.target.value)} autoComplete="email" />
                <Button type="submit" variant="outline" disabled={forgotState === 'sending'} className="w-full">
                  {forgotState === 'sending' ? t('login.forgot.sending') : t('login.forgot.send')}
                </Button>
                {forgotState === 'failed' && (
                  <p role="alert" className="font-mono text-[12px] text-danger-ink">{t('login.forgot.failed')}</p>
                )}
              </form>
            )
          ) : (
            <p className="mt-2 leading-relaxed">
              {t('login.forgot.noEmail')}{' '}
              <code className="rounded bg-panel-2 px-1 py-0.5 font-mono text-[12px] text-fg">cognitrix reset-password you@example.com</code>.
            </p>
          )}
        </div>
      )}

      {options.signup_open ? (
        <p className="mt-6 text-sm text-fg-dim">
          {tr('ui.login.newHere')}{' '}
          <Link to="/signup" className="font-medium text-accent-ink underline-offset-4 hover:underline">{tr('ui.login.joinWithAnInvite')}</Link>
        </p>
      ) : (
        <p className="mt-6 text-sm text-fg-dim">{t('login.inviteOnly')}</p>
      )}
    </AuthShell>
  );
}

function Spinner() {
  return (
    <svg className="h-4 w-4 animate-spin" viewBox="0 0 24 24" aria-hidden>
      <circle cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="3" fill="none" className="opacity-25" />
      <path d="M4 12a8 8 0 0 1 8-8" stroke="currentColor" strokeWidth="3" fill="none" strokeLinecap="round" />
    </svg>
  );
}
