// Reading a streamed reply (server-sent events over fetch).

/** Split what has arrived so far into whole events and the unfinished rest. */
export function takeEvents(buffer) {
  const events = [];
  let rest = buffer.replace(/\r\n/g, '\n');
  let split = rest.indexOf('\n\n');
  while (split !== -1) {
    const block = rest.slice(0, split);
    rest = rest.slice(split + 2);
    let event = 'message';
    const data = [];
    for (const line of block.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
    }
    if (data.length) events.push({ event, data: data.join('\n') });
    split = rest.indexOf('\n\n');
  }
  return { events, rest };
}

/** Call onEvent(event, parsedData) for each event of a streamed response. */
export async function readEvents(response, onEvent) {
  const reader = response.body?.getReader();
  if (!reader) return;
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const { events, rest } = takeEvents(buffer);
    buffer = rest;
    for (const item of events) {
      let payload = {};
      try {
        payload = JSON.parse(item.data);
      } catch {
        continue;
      }
      onEvent(item.event, payload);
    }
  }
}
