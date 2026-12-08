import { useCallback, useRef, type Dispatch, type SetStateAction } from 'react';
import type { AccessGrant, AccessRequest } from '@/components/AccessRequestCard';
import { api, errorMessage } from '@/lib/api';
import { tr } from '@/lib/i18n';

export interface ApprovalRequest {
  request_id: string;
  answer_on_device?: string;
  tool_name: string;
  params?: Record<string, unknown>;
  risk_level: string;
  categories?: string[];
  details?: string;
  /** A full-shell command: the card offers "allow all commands in this chat". */
  full_shell?: boolean;
  /** A background action in an app window: the card offers to stop asking about that app. */
  app?: { key: string; label: string };
  /** Takes over the screen: asked every time, so nothing to remember. */
  always_ask?: boolean;
  /** "Always allow": the tool for this agent, or commands starting like this one on this computer. */
  always?: { kind: 'tool' | 'command'; label: string; computer?: string };
  /** Request Access: the agent asks for a tool or connected app it doesn't have. */
  access?: AccessRequest & { agent?: string };
  /** The agent asks you to take over its computer (Ask To Take Over). */
  takeover?: { desktop: string; reason: string };
  answering?: boolean;
  answerError?: string;
}

export function useApprovalResponse(setApprovals: Dispatch<SetStateAction<ApprovalRequest[]>>) {
  const inFlight = useRef(new Set<string>());

  return useCallback(async (
    requestId: string, approved: boolean, remember = false, rememberShell = false,
    rememberApp?: 'chat' | 'always', always = false, grant?: AccessGrant,
  ) => {
    if (inFlight.current.has(requestId)) return;
    inFlight.current.add(requestId);
    const remove = () => setApprovals((current) => current.filter((a) => a.request_id !== requestId));
    const update = (answering: boolean, answerError?: string) =>
      setApprovals((current) => current.map((a) =>
        a.request_id === requestId ? { ...a, answering, answerError } : a));

    update(true);
    try {
      await api.post('/agents/approval', {
        request_id: requestId, approved, remember,
        ...(rememberShell ? { remember_shell: true } : {}),
        ...(rememberApp ? { remember_app: rememberApp } : {}),
        ...(always ? { always: true } : {}),
        ...(grant ? { grant } : {}),
      });
      remove();
    } catch (err) {
      const status = (err as { response?: { status?: number } })?.response?.status;
      if (status === 404) remove();
      else update(false, errorMessage(err, tr('ui.inbox.couldNotSendYourAnswer')));
    } finally {
      inFlight.current.delete(requestId);
    }
  }, [setApprovals]);
}

/** A page script the agent wants to run in the person's own browser: its code, shown on the card. */
export function scriptCode(a: ApprovalRequest): string {
  if (!(a.categories || []).includes('browser_script')) return '';
  const code = a.params?.code;
  return typeof code === 'string' ? code.trim() : '';
}
