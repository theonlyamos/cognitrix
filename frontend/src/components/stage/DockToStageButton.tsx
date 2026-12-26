import { useNavigate } from 'react-router-dom';
import { PanelRight } from 'lucide-react';
import { setShellMode } from '@/lib/uiMode';
import { cn } from '@/lib/utils';

export interface DockToStageButtonProps {
  kind: string;
  id?: string;
  sub?: string;
  label?: string;
  className?: string;
}

// i18n-ignore
const DEFAULT_LABEL = 'Dock to Stage';

/** Build `/home?stage=<kind>[:<id>][&stage_sub=<sub>]` with safe query encoding. */
export function buildDockToStagePath(kind: string, id?: string, sub?: string): string {
  const cleanKind = kind.trim();
  const cleanId = id?.trim();
  const cleanSub = sub?.trim();
  const stageParam = cleanId
    ? `${encodeURIComponent(cleanKind)}:${encodeURIComponent(cleanId)}`
    : encodeURIComponent(cleanKind);
  const subParam = cleanSub ? `&stage_sub=${encodeURIComponent(cleanSub)}` : '';
  return `/home?stage=${stageParam}${subParam}`;
}

export function DockToStageButton({
  kind,
  id,
  sub,
  label,
  className,
}: DockToStageButtonProps) {
  const navigate = useNavigate();
  const buttonLabel = label ?? DEFAULT_LABEL;

  return (
    <button
      type="button"
      onClick={() => {
        setShellMode('stage');
        navigate(buildDockToStagePath(kind, id, sub));
      }}
      aria-label={buttonLabel}
      title={buttonLabel}
      className={cn(
        'inline-flex min-h-11 flex-none items-center gap-1.5 rounded-md border border-line bg-panel px-2.5 py-1 text-[12px] font-medium text-fg-dim transition-colors hover:border-fg-dim hover:text-fg md:min-h-0 md:h-8',
        className,
      )}
    >
      <PanelRight size={14} aria-hidden className="flex-none" />
      <span className="hidden sm:inline">{buttonLabel}</span>
    </button>
  );
}

export default DockToStageButton;
