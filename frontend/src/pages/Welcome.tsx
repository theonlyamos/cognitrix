import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Link2, Sparkles, Users } from 'lucide-react';
import { useUser } from '@/context/AppContext';
import { api, errorMessage } from '@/lib/api';
import { Button } from '@/lib/components/ui/button';
import { Input } from '@/lib/components/ui/input';
import { AuthShell, Choice } from '@/components/auth/AuthShell';
import { Constellation, type Link } from '@/components/auth/Constellation';
import { desktop, isDesktop } from '@/lib/desktop';
import { takeAfterSignIn } from '@/lib/afterSignIn';
import { appWindowHeaders } from '@/lib/appWindow';
import { formatCode } from '@/lib/signIns';
import type { JoinState } from '@/lib/syncDevices';
import { tr } from '@/lib/i18n';

export interface WelcomeOptions {
  this_device?: string;
}

interface Nearby {
  device: string;
  name: string;
  address: string;
  via: 'network' | 'tailscale';
  pairing: boolean;
}

interface SignedIn {
  user: Record<string, unknown>;
  access_token: string;
}

type Step = 'choose' | 'start' | 'pair' | 'team';


const shortName = (name: string) => (name.length > 22 ? `${name.slice(0, 21)}…` : name);

/** First run on a device nobody uses yet: start fresh here, pair with the
 *  person's other devices, or join a team install somewhere else. */
export default function Welcome({ options }: { options: WelcomeOptions }) {
  const navigate = useNavigate();
  const { login } = useUser();
  const [step, setStep] = useState<Step>('choose');
  const [choice, setChoice] = useState<Exclude<Step, 'choose'>>('start');
  const [nearby, setNearby] = useState<Nearby[]>([]);
  const thisName = shortName(options.this_device || (isDesktop() ? tr('ui.welcome.thisPc') : tr('ui.welcome.thisDevice')));

  useEffect(() => {
    api.post<{ found: Nearby[] }>('/auth/nearby').then(({ data }) => setNearby(data.found || [])).catch(() => {});
  }, []);

  const showing = nearby.find((d) => d.pairing) ?? nearby[0];
  const [joinView, setJoinView] = useState<{ state?: JoinState['state']; name?: string }>({});
  // The account made here, once made: kept across steps so Back after a failed
  // pairing can still start fresh or pair again without making it twice.
  const owner = useRef<SignedIn | null>(null);

  const sky = step === 'pair' && joinView.state && joinView.state !== 'failed' && joinView.state !== 'denied' && joinView.state !== 'canceled' ? (
    <Constellation
      stars={[
        { x: 230, y: 250, label: shortName(joinView.name || showing?.name || tr('ui.welcome.yourDevice')), sub: tr('ui.welcome.online'), state: 'on' },
        { x: 520, y: 210, state: 'ghost' },
        { x: 560, y: 470, state: 'ghost' },
        { x: 300, y: 590, label: thisName, sub: joinView.state === 'joined' ? tr('ui.welcome.paired') : tr('ui.welcome.joining'), state: 'new' },
      ]}
      links={[[0, 1, 'ghost'], [0, 2, 'ghost'], [3, 0, joinView.state === 'joined' ? undefined : 'new']]}
    />
  ) : (
    <Constellation
      rings={[130, 240, 350]}
      stars={[
        { x: 380, y: 420, label: thisName, sub: tr('ui.welcome.thisDeviceSub'), state: 'me' },
        { x: 560, y: 250, label: showing ? shortName(showing.name) : tr('ui.welcome.aLaptop'), sub: showing ? (showing.via === 'tailscale' ? tr('ui.welcome.onYourTailnet') : tr('ui.welcome.onThisNetwork')) : undefined, state: showing ? 'on' : 'ghost' },
        { x: 170, y: 610, label: tr('ui.welcome.aHomeServerOrVm'), state: 'ghost' },
        { x: 180, y: 250, label: tr('ui.welcome.aBrowserOnYourPhone'), state: 'ghost' },
      ]}
      links={[[0, 1, showing ? 'new' : 'ghost'], [0, 2, 'ghost'], [0, 3, 'ghost']] as Link[]}
    />
  );

  return (
    <AuthShell
      sky={sky}
      footer={<p className="font-mono text-[12px] text-fg-dim">{tr('ui.welcome.syncGoesDeviceToDevice')}</p>}
    >
      {step === 'choose' && (
        <>
          <h1 className="text-[34px] font-bold leading-[1.05] tracking-tight sm:text-[40px]">{tr('ui.welcome.everyDeviceIsAWhole')}</h1>
          <p className="mt-3 text-[16px] text-fg-dim">{tr('ui.welcome.itWorksOnItsOwn')}</p>
          <div role="radiogroup" aria-label={tr('ui.welcome.whatShouldThisDeviceBe')} className="mt-7 grid gap-2.5">
            <Choice icon={<Sparkles size={20} aria-hidden />} selected={choice === 'start'} onClick={() => setChoice('start')}
              title={tr('ui.welcome.startFreshHere')} detail={tr('ui.welcome.thisBecomesYourFirstDevice')} />
            <Choice icon={<Link2 size={20} aria-hidden />} selected={choice === 'pair'} onClick={() => setChoice('pair')}
              title={tr('ui.welcome.pairWithMyDevices')} detail={tr('ui.welcome.useACodeFromSettings')}>
              {showing && (
                <span className="mt-2 inline-flex items-center gap-1.5 rounded-full border border-line px-2.5 py-0.5 text-[12.5px] text-fg-dim">
                  <span className="h-2 w-2 rounded-full bg-accent" aria-hidden />
                  {showing.via === 'tailscale' ? tr('ui.welcome.nameIsOnYourTailnet', { name: showing.name }) : tr('ui.welcome.nameIsOnThisNetwork', { name: showing.name })}
                </span>
              )}
            </Choice>
            <Choice icon={<Users size={20} aria-hidden />} selected={choice === 'team'} onClick={() => setChoice('team')}
              title={tr('ui.welcome.joinATeamInstall')} detail={tr('ui.welcome.someoneRunsCognitrixForYour')} />
          </div>
          <Button className="mt-5 h-12 w-full text-[16px]" onClick={() => setStep(choice)}>{tr('ui.welcome.continue')}</Button>
        </>
      )}
      {step === 'start' && <StartHere owner={owner} onBack={() => setStep('choose')} onDone={(s) => { login(s.user as never, s.access_token); navigate(takeAfterSignIn()); }} />}
      {step === 'pair' && (
        <PairHere owner={owner} nearby={nearby} onBack={() => setStep('choose')} onView={setJoinView}
          onDone={(s) => { login(s.user as never, s.access_token); navigate('/dashboard'); }} />
      )}
      {step === 'team' && <JoinTeam onBack={() => setStep('choose')} />}
    </AuthShell>
  );
}

function Back({ onClick }: { onClick: () => void }) {
  return (
    <button type="button" onClick={onClick} className="mb-5 min-h-11 text-[14px] text-fg-dim hover:text-fg md:min-h-0">
      <span aria-hidden>← </span>{tr('ui.welcome.back')}
    </button>
  );
}

function Alert({ text }: { text: string }) {
  return text ? <p role="alert" className="border-l-2 border-danger bg-danger/5 px-3 py-2 text-[13px] text-danger-ink">{text}</p> : null;
}

/** The person's name, and in a browser an email and password too (others can reach this device). */
function OwnerFields({ name, setName, email, setEmail, password, setPassword }: {
  name: string; setName: (v: string) => void; email: string; setEmail: (v: string) => void; password: string; setPassword: (v: string) => void;
}) {
  return (
    <>
      <label className="block">
        <span className="mb-1.5 block text-[13px] font-medium">{tr('ui.welcome.yourName')}</span>
        <Input value={name} onChange={(e) => setName(e.target.value)} required autoComplete="name" autoFocus maxLength={80} />
      </label>
      {!isDesktop() && (
        <>
          <label className="block">
            <span className="mb-1.5 block text-[13px] font-medium">{tr('ui.welcome.email')}</span>
            <Input type="email" value={email} onChange={(e) => setEmail(e.target.value)} required autoComplete="email" placeholder="you@example.com" />
          </label>
          <label className="block">
            <span className="mb-1.5 block text-[13px] font-medium">{tr('ui.welcome.password')}</span>
            <Input type="password" value={password} onChange={(e) => setPassword(e.target.value)} required minLength={8} autoComplete="new-password" />
            <span className="mt-1 block text-[12.5px] text-fg-dim">{tr('ui.welcome.atLeast8CharactersOthers')}</span>
          </label>
        </>
      )}
    </>
  );
}

async function makeOwner(name: string, email: string, password: string): Promise<SignedIn> {
  const body = isDesktop() ? { name } : { name, email, password };
  const headers = await appWindowHeaders();
  return (await api.post<SignedIn>('/auth/start-here', body, { headers })).data;
}


type Owner = React.MutableRefObject<SignedIn | null>;

function StartHere({ owner, onBack, onDone }: { owner: Owner; onBack: () => void; onDone: (s: SignedIn) => void }) {
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setBusy(true);
    try {
      owner.current ??= await makeOwner(name.trim(), email.trim(), password);
      onDone(owner.current);
    } catch (err) {
      setError(errorMessage(err, tr('ui.welcome.couldNotSetUpThis')));
      setBusy(false);
    }
  };

  return (
    <form onSubmit={submit}>
      <Back onClick={onBack} />
      <h1 className="text-[34px] font-bold leading-[1.05] tracking-tight">{tr('ui.welcome.makeThisYourFirstDevice')}</h1>
      <p className="mt-3 text-fg-dim">{tr('ui.welcome.everythingStaysHereUntilYou')}</p>
      <div className="mt-7 space-y-4">
        {!owner.current && <OwnerFields name={name} setName={setName} email={email} setEmail={setEmail} password={password} setPassword={setPassword} />}
        <Alert text={error} />
        <Button type="submit" disabled={busy || (!owner.current && !name.trim())} className="h-12 w-full text-[16px]">
          {busy ? tr('ui.welcome.settingUp') : tr('ui.welcome.startUsingCognitrix')}
        </Button>
      </div>
    </form>
  );
}

function PairHere({ owner, nearby, onBack, onDone, onView }: {
  owner: Owner; nearby: Nearby[]; onBack: () => void; onDone: (s: SignedIn) => void; onView: (v: { state?: JoinState['state']; name?: string }) => void;
}) {
  const first = nearby.find((d) => d.pairing) ?? nearby[0];
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [address, setAddress] = useState(first?.address ?? '');
  const [code, setCode] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [join, setJoin] = useState<JoinState>({});
  const auth = () => ({ Authorization: `Bearer ${owner.current?.access_token ?? ''}` });

  useEffect(() => { if (!address && first) setAddress(first.address); }, [first, address]);
  useEffect(() => { onView({ state: join.state, name: join.name }); }, [join.state, join.name, onView]);

  // Follow the join until it's done, refused or gone.
  const active = join.state === 'connecting' || join.state === 'waiting' || join.state === 'finalizing';
  useEffect(() => {
    if (!active) return;
    let alive = true;
    const timer = setInterval(() => {
      api.get<JoinState>('/devices/join', { headers: auth() }).then(({ data }) => {
        if (!alive) return;
        setJoin(data);
        if (data.state === 'joined' && owner.current) {
          alive = false;
          onDone(owner.current);
        }
      }).catch(() => {});
    }, 1500);
    return () => { alive = false; clearInterval(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  const start = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setBusy(true);
    try {
      owner.current ??= await makeOwner(name.trim(), email.trim(), password);
      const { data } = await api.post<JoinState>('/devices/join', { address: address.trim(), code, fresh: false }, { headers: auth() });
      setJoin(data.state ? data : { state: 'connecting', address: address.trim() });
    } catch (err) {
      setError(errorMessage(err, tr('ui.welcome.couldNotStartPairing')));
    } finally {
      setBusy(false);
    }
  };

  // Shown as stopped only once the server says so: if the other device already
  // allowed it, the join is finishing and can't be stopped any more.
  const cancel = async () => {
    setError('');
    try {
      await api.delete('/devices/join', { headers: auth() });
      setJoin({ state: 'canceled' });
    } catch (err) {
      try {
        const { data } = await api.get<JoinState>('/devices/join', { headers: auth() });
        setJoin(data);
      } catch { /* keep the last state */ }
      setError(errorMessage(err, tr('ui.welcome.couldNotStopPairing')));
    }
  };

  const stage = join.state === 'waiting' ? 1 : join.state === 'finalizing' || join.state === 'joined' ? 2 : 0;
  const steps = ['Code', 'Check', 'Sync'];

  return (
    <div>
      {!active && <Back onClick={onBack} />}
      <ol className="flex gap-4 text-[13px]" aria-label={tr('ui.welcome.pairingSteps')}>
        {steps.map((label, i) => (
          <li key={label} className={i <= stage && (active || join.state === 'joined') ? 'font-bold text-accent-ink' : 'text-fg-dim'}>
            <span aria-hidden>{i < stage ? '✓ ' : i === stage && active ? '● ' : '○ '}</span>{label}
          </li>
        ))}
      </ol>

      {join.state === 'waiting' ? (
        <div className="mt-5">
          <h1 className="text-[32px] font-bold leading-[1.05] tracking-tight">{tr('ui.welcome.doBothScreensShowThis')}</h1>
          <div className="mt-6 flex gap-2.5" aria-label={tr('ui.welcome.checkNumberCheck', { check: join.check ?? '' })}>
            {(join.check ?? '').split('').map((digit, i) => (
              <span key={i} className="grid h-20 w-16 place-items-center rounded-xl border border-line bg-panel-2 text-[44px] font-bold">{digit}</span>
            ))}
          </div>
          <p className="mt-4 text-fg-dim">{tr('ui.welcome.nameShowsANumberToo', { name: join.name || tr('ui.welcome.yourOtherDevice') })}</p>
          <div className="mt-4"><Alert text={error} /></div>
          <Button variant="outline" className="mt-4 h-12 w-full" onClick={() => void cancel()}>{tr('ui.welcome.theyDonTMatchStop')}</Button>
        </div>
      ) : join.state === 'connecting' ? (
        <div className="mt-5" role="status">
          <h1 className="text-[32px] font-bold leading-[1.05] tracking-tight">{tr('ui.welcome.reachingAddress', { address: join.address || address })}</h1>
          <Button variant="outline" className="mt-6 h-12 w-full" onClick={() => void cancel()}>{tr('ui.welcome.cancel')}</Button>
        </div>
      ) : join.state === 'finalizing' || join.state === 'joined' ? (
        <div className="mt-5" role="status">
          <h1 className="text-[32px] font-bold leading-[1.05] tracking-tight">{tr('ui.welcome.bringingEverythingOver')}</h1>
          <p className="mt-3 text-fg-dim">{tr('ui.welcome.agentsChatsAndProjectsArrive')}</p>
        </div>
      ) : (
        <form onSubmit={start} className="mt-5">
          <h1 className="text-[32px] font-bold leading-[1.05] tracking-tight">{tr('ui.welcome.pairWithYourDevices')}</h1>
          <p className="mt-3 text-fg-dim">{tr('ui.welcome.onADeviceYouAlreadyUse')}</p>
          <p className="mt-2 text-[13px] text-fg-dim">{tr('ui.welcome.onAServerRun')} <code className="rounded bg-panel-2 px-1 font-mono text-[12.5px]">cognitrix pair</code> / <code className="rounded bg-panel-2 px-1 font-mono text-[12.5px]">cognitrix-engine pair</code></p>
          <div className="mt-6 space-y-4">
            {!owner.current && <OwnerFields name={name} setName={setName} email={email} setEmail={setEmail} password={password} setPassword={setPassword} />}
            {nearby.length > 0 && (
              <div role="radiogroup" aria-label={tr('ui.welcome.devicesNearby')} className="flex flex-wrap gap-2">
                {nearby.map((d) => (
                  <button key={`${d.device}-${d.address}`} type="button" role="radio" aria-checked={address === d.address}
                    onClick={() => setAddress(d.address)}
                    className={'inline-flex min-h-11 items-center gap-2 rounded-full border px-3.5 text-[13.5px] md:min-h-9 ' + (address === d.address ? 'border-accent bg-accent/15 font-medium' : 'border-line text-fg-dim hover:text-fg')}>
                    <span className={'h-2 w-2 rounded-full ' + (d.pairing ? 'bg-accent' : 'bg-fg-dim')} aria-hidden />
                    {d.name}{d.pairing ? tr('ui.welcome.showingACode') : ''}
                  </button>
                ))}
              </div>
            )}
            <label className="block">
              <span className="mb-1.5 block text-[13px] font-medium">{tr('ui.welcome.deviceAddress')}</span>
              <Input value={address} onChange={(e) => setAddress(e.target.value)} required placeholder="192.168.1.20 or studio-pc.tailnet.ts.net" autoComplete="off" spellCheck={false} />
            </label>
            <label className="block">
              <span className="mb-1.5 block text-[13px] font-medium">{tr('ui.welcome.pairingCode')}</span>
              <Input value={code} onChange={(e) => setCode(formatCode(e.target.value))} required placeholder="XXXX-XXXX" autoComplete="one-time-code"
                autoCapitalize="characters" spellCheck={false} className="h-12 text-center font-mono text-[20px] tracking-[0.2em]" />
            </label>
            {(join.state === 'denied' || join.state === 'failed') && <Alert text={join.message || tr('ui.welcome.pairingDidNotWorkCheck')} />}
            {join.state === 'canceled' && <p className="text-[13px] text-fg-dim">{tr('ui.welcome.stoppedMakeANewCode')}</p>}
            <Alert text={error} />
            <Button type="submit" disabled={busy || (!owner.current && !name.trim()) || !address.trim() || code.length !== 9} className="h-12 w-full text-[16px]">
              {busy ? tr('ui.welcome.starting') : tr('ui.welcome.pair')}
            </Button>
          </div>
        </form>
      )}
    </div>
  );
}

/** A team install runs somewhere else: its invite link opens its own sign-up. */
function JoinTeam({ onBack }: { onBack: () => void }) {
  const navigate = useNavigate();
  const [link, setLink] = useState('');
  const [error, setError] = useState('');

  const open = (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    let url: URL;
    try {
      url = new URL(/^https?:\/\//i.test(link.trim()) ? link.trim() : `https://${link.trim()}`);
    } catch {
      setError(tr('ui.welcome.thatIsNotALink'));
      return;
    }
    const invite = url.searchParams.get('invite');
    if (url.origin === window.location.origin && invite) {
      navigate(`/signup?invite=${encodeURIComponent(invite)}`);
    } else if (isDesktop()) {
      void desktop.openExternal(url.toString());
    } else {
      window.location.assign(url.toString());
    }
  };

  return (
    <form onSubmit={open}>
      <Back onClick={onBack} />
      <h1 className="text-[34px] font-bold leading-[1.05] tracking-tight">{tr('ui.welcome.joinYourTeam')}</h1>
      <p className="mt-3 text-fg-dim">{tr('ui.welcome.yourTeamSCognitrixRuns')}</p>
      <div className="mt-7 space-y-4">
        <label className="block">
          <span className="mb-1.5 block text-[13px] font-medium">{tr('ui.welcome.inviteLink')}</span>
          <Input value={link} onChange={(e) => setLink(e.target.value)} required autoFocus spellCheck={false}
            placeholder="https://team-box.tailnet.ts.net/signup?invite=…" />
        </label>
        <Alert text={error} />
        <Button type="submit" disabled={!link.trim()} className="h-12 w-full text-[16px]">{tr('ui.welcome.openTheInvite')}</Button>
        <p className="text-[13px] text-fg-dim">{tr('ui.welcome.noInviteAskWhoeverRuns')}</p>
      </div>
    </form>
  );
}
