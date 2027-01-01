import { useCallback, useRef, useState } from 'react';
import { useEventStream } from '@/hooks/useEventStream';

const CHAT_EVENT_TYPES = new Set([
  'generate',
  'chat_history',
  'chat',
  'multistep_result',
  'status',
  'error',
  'approval_request',
  'approval_resolved',
  'question_request',
  'question_resolved',
  'tool',
  'turn_complete',
  'turn_stopped',
  'attachments_ingested',
  'run_resync',
  // The agent switched the chat's model (Switch Model): the picker follows.
  'chat_model',
  // A reply step's thinking stream, time, and saved form (sessions/base.py).
  'thinking',
  'thinking_time',
  'reply_saved',
  // Live activity gist updates (checklist steps, rolling gist, window preview).
  'run_steps',
  'run_gist',
  'run_preview',
  // A screen recording of this chat started or stopped (cognitrix/recordings).
  'recording',
  // Live app-control UI sync events (cognitrix/app_control/bus.py).
  'ui_action',
  // Streaming interactive card deltas (Show Card).
  'card_delta',
  // Phase 2 Intelligent UI live streaming, hydration, and fallback events.
  'ui_block_patch',
  'ui_hydrate',
  'ui_block_fallback',
]);

export interface SSEEvent {
  type: string;
  content?: string;
  action?: string;
  agent_name?: string;
  tool_name?: string;
  status?: string;
  [key: string]: unknown;
}

interface UseSSEOptions {
  onMessage?: (event: SSEEvent) => void;
  onConnect?: () => void;
  onDisconnect?: () => void;
  onError?: (error: Error) => void;
  autoReconnect?: boolean;
  maxRetries?: number;
  agentId?: string;
  enabled?: boolean;
}

export function useSSE(options: UseSSEOptions = {}) {
  const {
    onMessage,
    onConnect,
    onDisconnect,
    onError,
    autoReconnect = true,
    maxRetries = 5,
    agentId,
    enabled = true,
  } = options;
  const [streamId, setStreamId] = useState(() => crypto.randomUUID());
  // A fresh browser stream lets a new turn start while the previous one
  // keeps running on the server under the old stream.
  const rotateStream = useCallback(() => setStreamId(crypto.randomUUID()), []);
  const onMessageRef = useRef(onMessage);
  onMessageRef.current = onMessage;

  const streamParams = new URLSearchParams({ stream_id: streamId });
  if (agentId) streamParams.set('agent_id', agentId);
  const path = `/agents/sse?${streamParams.toString()}`;
  const stream = useEventStream<SSEEvent>({
    path,
    enabled,
    autoReconnect,
    maxRetries,
    onConnect,
    onDisconnect,
    onError,
    // Events go straight to the caller and are not kept as state here: a
    // reply arrives as a hundred of them a second, and a state set for each
    // one redrew the whole chat page for each one.
    onEvent: ({ data: event }) => {
      if (CHAT_EVENT_TYPES.has(event.type)) onMessageRef.current?.(event);
    },
  });

  return { ...stream, streamId, rotateStream };
}
