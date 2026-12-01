/** A page sent from a linked browser (the Cognitrix extension). Its text
 *  travels inside the person's message, wrapped in <page_content> by the
 *  server (cognitrix/browser). The chat shows it as a card, not as text. */
export interface SentPage {
  url: string;
  title: string;
  /** The person had text selected on the page. */
  selection: boolean;
  /** Only the address was sent. */
  addressOnly: boolean;
}

const BLOCK = /\n*<page_content url="([^"\n]*)" title="([^"\n]*)">\n([\s\S]*?)\n<\/page_content>\s*$/;

const unescape = (text: string) =>
  text.replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');

/** A message split into what the person wrote and the page that came with it. */
export function splitPage(content: string): { text: string; page: SentPage | null } {
  const match = BLOCK.exec(content);
  if (!match) return { text: content, page: null };
  const url = unescape(match[1]);
  return {
    text: content.slice(0, match.index).trimEnd(),
    page: {
      url: /^https?:\/\//i.test(url) ? url : '',
      title: unescape(match[2]),
      selection: match[3].includes('\n[Selected by the person]\n'),
      addressOnly: match[3].includes('\n[Only the address was sent'),
    },
  };
}

export function pageHost(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return '';
  }
}
