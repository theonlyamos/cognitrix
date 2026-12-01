// A small picture of the tab, sent with a page so its card in Cognitrix can
// show what the page looked like. Agents are not shown it; they read the text.

export const MAX_WIDTH = 640;
export const MAX_HEIGHT = 800;
export const MAX_CHARS = 500_000; // of the data URL; the server refuses more

/** The size a picture is shrunk to: inside MAX_WIDTH x MAX_HEIGHT, never enlarged. */
export function fitSize(width, height, maxWidth = MAX_WIDTH, maxHeight = MAX_HEIGHT) {
  const w = Math.max(1, Number(width) || 1);
  const h = Math.max(1, Number(height) || 1);
  const scale = Math.min(1, maxWidth / w, maxHeight / h);
  return { width: Math.max(1, Math.round(w * scale)), height: Math.max(1, Math.round(h * scale)) };
}

function asDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
}

/** A picture of what `tab` shows now, as a small JPEG data URL, or '' when the
 *  browser won't give one (the tab isn't the one in front, or isn't shared). */
export async function capture(tab) {
  if (!tab?.active || tab.windowId === undefined) return '';
  try {
    const full = await chrome.tabs.captureVisibleTab(tab.windowId, { format: 'jpeg', quality: 80 });
    const bitmap = await createImageBitmap(await (await fetch(full)).blob());
    const size = fitSize(bitmap.width, bitmap.height);
    const canvas = new OffscreenCanvas(size.width, size.height);
    canvas.getContext('2d').drawImage(bitmap, 0, 0, size.width, size.height);
    bitmap.close?.();
    const small = await asDataUrl(await canvas.convertToBlob({ type: 'image/jpeg', quality: 0.72 }));
    return small.length <= MAX_CHARS ? small : '';
  } catch {
    return '';
  }
}
