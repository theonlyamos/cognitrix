import { lazy, Suspense, useEffect } from 'react';
import { Navigate, useLocation, useParams, useSearchParams } from 'react-router-dom';
import { isPopoutSearch } from '@/lib/chatNav';
import { setShellMode } from '@/lib/uiMode';

const Home = lazy(() => import('@/pages/Home'));
const TeamChat = lazy(() => import('@/pages/TeamChat'));

/** The main chat screen: a chat with one agent, or with a team (?team=<id>). */
export default function ChatScreen() {
  const [params] = useSearchParams();
  const team = params.get('team');
  return (
    <Suspense fallback={<div className="h-full min-w-0 flex-1 bg-bg" />}>
      {team ? <TeamChat key={team} teamId={team} /> : <Home />}
    </Suspense>
  );
}

/** /chill: permanently migrated to Dynamic Stage on /home. */
export function ChillChatScreen() {
  const { search } = useLocation();
  useEffect(() => {
    setShellMode('stage');
  }, []);
  return <Navigate to={`/home${search}`} replace />;
}

/** /teams/:teamId/chat, the team chat's old address. */
export function TeamChatLink() {
  const { teamId = '' } = useParams();
  const [params] = useSearchParams();
  const next = new URLSearchParams({ team: teamId });
  const chat = params.get('chat');
  if (chat) next.set('chat', chat);
  if (isPopoutSearch(params)) next.set('popout', '1');
  return <Navigate to={`/home?${next.toString()}`} replace />;
}
