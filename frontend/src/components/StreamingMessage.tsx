import { memo, useMemo } from 'react';
import MarkdownMessage from '@/components/MarkdownMessage';

const OPEN_FENCE_RE = /^[ ]{0,3}(`{3,}|~{3,})(.*)$/;
const CLOSE_FENCE_RE = /^[ ]{0,3}(`{3,}|~{3,})[ \t]*$/;

/**
 * Partition Markdown into stable top-level blocks separated by blank lines,
 * keeping fenced code blocks (``` / ~~~) — including unclosed fences during
 * streaming — intact so they never split mid-stream.
 */
export function partitionMarkdownBlocks(content: string): string[] {
  if (!content) return [];
  const lines = content.replace(/\r\n?/g, '\n').split('\n');
  const blocks: string[] = [];
  let current: string[] = [];
  let fenceChar: '`' | '~' | null = null;
  let fenceLen = 0;

  const flush = () => {
    if (current.length > 0) {
      blocks.push(current.join('\n'));
      current = [];
    }
  };

  for (const line of lines) {
    if (fenceChar !== null) {
      current.push(line);
      const close = CLOSE_FENCE_RE.exec(line);
      if (close && close[1][0] === fenceChar && close[1].length >= fenceLen) {
        fenceChar = null;
        fenceLen = 0;
      }
      continue;
    }

    if (/^[ \t]*$/.test(line)) {
      flush();
      continue;
    }

    const open = OPEN_FENCE_RE.exec(line);
    if (open) {
      const marker = open[1];
      const info = open[2];
      const char = marker[0] as '`' | '~';
      if (char === '~' || !info.includes('`')) {
        fenceChar = char;
        fenceLen = marker.length;
      }
    }

    current.push(line);
  }

  flush();
  return blocks;
}

export interface StreamingMessageProps {
  stableId: string;
  content: string;
  streaming: boolean;
  canOpenFile?: (path: string) => boolean;
  onOpenFile?: (path: string) => void;
}

const StreamingBlock = memo(function StreamingBlock({
  content,
  canOpenFile,
  onOpenFile,
}: {
  content: string;
  canOpenFile?: (path: string) => boolean;
  onOpenFile?: (path: string) => void;
}) {
  return (
    <MarkdownMessage
      content={content}
      canOpenFile={canOpenFile}
      onOpenFile={onOpenFile}
    />
  );
});

export const StreamingMessage = memo(function StreamingMessage({
  stableId,
  content,
  streaming,
  canOpenFile,
  onOpenFile,
}: StreamingMessageProps) {
  const blocks = useMemo(() => partitionMarkdownBlocks(content), [content]);

  if (blocks.length === 0 && !streaming) return null;

  const items = blocks.length > 0 ? blocks : [''];
  const lastIndex = items.length - 1;

  return (
    <>
      {items.map((block, index) => (
        <div
          key={`${stableId}:b:${index}`}
          data-streaming-block={index}
          className="first:[&>*:first-child]:mt-0 last:[&>*:last-child]:mb-0"
        >
          {block ? (
            <StreamingBlock
              content={block}
              canOpenFile={canOpenFile}
              onOpenFile={onOpenFile}
            />
          ) : null}
          {streaming && index === lastIndex && <span className="caret" />}
        </div>
      ))}
    </>
  );
});

export default StreamingMessage;
