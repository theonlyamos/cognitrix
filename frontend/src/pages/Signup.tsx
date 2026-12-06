import { useEffect, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { api, errorMessage } from '@/lib/api';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import { Field } from '@/components/form';
import { AuthShell } from '@/components/auth/AuthShell';
import { Constellation } from '@/components/auth/Constellation';
import OAuthButtons from '@/components/OAuthButtons';
import { useT, tr } from '@/lib/i18n';

export default function Signup() {
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const navigate = useNavigate();
  const t = useT();
  const invite = useSearchParams()[0].get('invite') || '';
  const [open, setOpen] = useState(true);

  useEffect(() => {
    api.get('/auth/options', { params: invite ? { invite } : undefined })
      .then(({ data }) => {
        if (data.server_setup && !invite) navigate('/setup', { replace: true });
        // Nobody here yet: the welcome makes this device's owner.
        else if (data.first_run && !invite) navigate('/', { replace: true });
        else setOpen(data.signup_open !== false);
      })
      .catch(() => {});
  }, [invite, navigate]);

  const handleSignup = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    if (!name.trim()) return setError(t('signup.nameRequired'));
    if (password.length < 8) return setError(t('auth.passwordTooShort'));
    if (password !== confirm) return setError(t('auth.passwordMismatch'));

    setLoading(true);
    try {
      await api.post('/auth/signup', { name, email, password }, { params: invite ? { invite } : undefined });
      navigate('/');
    } catch (err) {
      setError(errorMessage(err, t('signup.failed')));
    } finally {
      setLoading(false);
    }
  };

  return (
    <AuthShell
      sky={<Constellation rings={[130, 240]} stars={[
        { x: 380, y: 420, label: tr('ui.signup.yourTeam'), sub: tr('ui.signup.teamInstall'), state: 'me' },
        { x: 560, y: 260, state: 'on' }, { x: 200, y: 280, state: 'on' }, { x: 230, y: 600, label: tr('ui.signup.you'), state: 'new' },
      ]} links={[[0, 1], [0, 2], [3, 0, 'new']]} />}
      footer={<p className="font-mono text-[11.5px] text-fg-dim">{t('signup.terms')}</p>}
    >
      <h1 className="text-[34px] font-bold leading-[1.05] tracking-tight sm:text-[40px]">{t('signup.title')}</h1>
      <p className="mt-2.5 text-fg-dim">
        {invite && open ? t('signup.invited') : t('signup.subtitle')}
      </p>
      {!open && (
        <p role="alert" className="mt-4 border-l-2 border-danger bg-danger/5 px-3 py-2 text-[13px] text-danger-ink">
          {invite ? t('signup.inviteExpired') : t('signup.closed')}
        </p>
      )}

      <OAuthButtons mode="signup" />
      <form onSubmit={handleSignup} className="mt-7 space-y-4">
        <Field label={t('auth.name')}><Input value={name} onChange={(e) => setName(e.target.value)} placeholder={tr('ui.signup.adaLovelace')} required autoComplete="name" autoFocus /></Field>
        <Field label={t('auth.email')}><Input type="email" value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@example.com" required autoComplete="email" /></Field>
        <Field label={t('auth.password')} hint={t('auth.passwordHint')}><Input type="password" value={password} onChange={(e) => setPassword(e.target.value)} placeholder="••••••••" required autoComplete="new-password" /></Field>
        <Field label={t('auth.confirm')}><Input type="password" value={confirm} onChange={(e) => setConfirm(e.target.value)} placeholder="••••••••" required autoComplete="new-password" /></Field>

        {error && <p role="alert" className="border-l-2 border-danger bg-danger/5 px-3 py-2 text-[13px] text-danger-ink">{error}</p>}

        <Button type="submit" disabled={loading} className="h-12 w-full">
          {loading ? <span className="inline-flex items-center gap-2"><Spinner /> {t('signup.submitting')}</span> : <>{t('signup.submit')} <span aria-hidden>→</span></>}
        </Button>
        {loading && <span role="status" className="sr-only">{t('signup.submitting')}</span>}
      </form>

      <p className="mt-6 text-sm text-fg-dim">
        {t('signup.haveAccount')}{' '}
        <Link to="/" className="text-accent-ink font-medium hover:underline underline-offset-4">{t('signup.signIn')}</Link>
      </p>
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
