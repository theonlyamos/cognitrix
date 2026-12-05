import type { ReactNode } from 'react';
import type { ApprovalRequest } from '@/hooks/useApprovalResponse';

export function ChatApprovalCard({ approval, children }: { approval: ApprovalRequest; children: ReactNode }) {
  return (
    <div role="alert" className="mx-auto my-4 w-[calc(100%-3rem)] max-w-[720px]">
      <fieldset disabled={approval.answering} aria-busy={approval.answering} className="min-w-0">
        {children}
      </fieldset>
      {approval.answerError && <p className="mt-2 text-sm text-danger-ink">{approval.answerError}</p>}
    </div>
  );
}
