export const ALLOWED_UI_PRIMITIVES = [
  'Stack',
  'Grid',
  'Tabs',
  'Metric',
  'Chart',
  'Table',
  'Diff',
  'Code',
  'Callout',
  'Progress',
  'Slider',
  'Toggle',
  'Select',
  'Input',
  'ActionBar',
  'Embed',
  'ArtifactImage',
  'FilePreview',
] as const;

export type UiPrimitiveTag = (typeof ALLOWED_UI_PRIMITIVES)[number];

export const ALLOWED_UI_PRIMITIVE_SET: ReadonlySet<string> = new Set(ALLOWED_UI_PRIMITIVES);

export function isUiPrimitiveTag(tag: unknown): tag is UiPrimitiveTag {
  return typeof tag === 'string' && ALLOWED_UI_PRIMITIVE_SET.has(tag);
}

export interface VElementNode {
  kind: 'element';
  tag: UiPrimitiveTag;
  key?: string;
  props: Record<string, unknown>;
  handlers?: Record<string, string>;
  children: VNode[];
}

export interface VTextNode {
  kind: 'text';
  text: string;
}

export interface VFragmentNode {
  kind: 'fragment';
  key?: string;
  children: VNode[];
}

export type VNode = VElementNode | VTextNode | VFragmentNode;

export type UiIntentKind = 'send_action' | 'open_stage' | 'copy' | 'download';

export interface UiIntent {
  kind: UiIntentKind;
  payload: Record<string, unknown>;
}

export interface UiEventMeta {
  controlId?: string;
  inputSeq?: number;
}

export interface HydrationPayload {
  nodeId: string;
  status: 'pending' | 'ready' | 'error';
  data?: Record<string, unknown>;
  error?: string;
}

export const MAX_RENDER_VNODES = 300;
export const MAX_RENDER_DEPTH = 12;
export const GESTURE_WINDOW_MS = 1000;
export const MAX_INTENTS_PER_SECOND = 5;
export const RAF_COALESCE_INTERVAL_MS = 33;
