import { describe, expect, it } from 'vitest';
import { chatHref, isPopoutSearch, newChatHref, withPopout } from './chatNav';

describe('chatNav pop-out helpers', () => {
  it('detects popout=1 in search strings and URLSearchParams', () => {
    expect(isPopoutSearch('?chat=c1&popout=1')).toBe(true);
    expect(isPopoutSearch(new URLSearchParams('team=t1&chat=c1&popout=1'))).toBe(true);
    expect(isPopoutSearch('?chat=c1')).toBe(false);
    expect(isPopoutSearch('?chat=c1&popout=0')).toBe(false);
    expect(isPopoutSearch('')).toBe(false);
  });

  it('appends popout=1 without duplicating it and preserves hashes', () => {
    expect(withPopout('/home?chat=c1', false)).toBe('/home?chat=c1');
    expect(withPopout('/home?chat=c1', true)).toBe('/home?chat=c1&popout=1');
    expect(withPopout('/home?chat=c1&popout=1', true)).toBe('/home?chat=c1&popout=1');
    expect(withPopout('/home#top', true)).toBe('/home?popout=1#top');
  });

  it('preserves popout=1 in chatHref and newChatHref when requested', () => {
    expect(chatHref({ id: 'c1', kind: 'agent' })).toBe('/home?chat=c1');
    expect(chatHref({ id: 'c1', kind: 'agent' }, { popout: true })).toBe('/home?chat=c1&popout=1');
    expect(chatHref({ id: 'c4', kind: 'team', team_id: 'team-1' })).toBe('/home?team=team-1&chat=c4');
    expect(chatHref({ id: 'c4', kind: 'team', team_id: 'team-1' }, { popout: true })).toBe('/home?team=team-1&chat=c4&popout=1');

    expect(newChatHref()).toBe('/home?new=1');
    expect(newChatHref(undefined, { popout: true })).toBe('/home?new=1&popout=1');
    expect(newChatHref({ kind: 'agent', id: 'a1' }, { popout: true })).toBe('/home?new=agent%3Aa1&popout=1');
    expect(newChatHref({ kind: 'team', id: 'team-1' }, { popout: true })).toBe('/home?team=team-1&popout=1');
  });
});
