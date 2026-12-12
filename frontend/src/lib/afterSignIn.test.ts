import { beforeEach, describe, expect, it } from 'vitest';
import { rememberAfterSignIn, takeAfterSignIn } from '@/lib/afterSignIn';

describe('after sign-in destination', () => {
  beforeEach(() => sessionStorage.clear());

  it.each(['/home?new=1', '/inbox', '/tasks', '/apps/open/notes'])('keeps %s (app links and the installed app shortcuts)', (path) => {
    rememberAfterSignIn(path);
    expect(takeAfterSignIn()).toBe(path);
    // Used once.
    expect(takeAfterSignIn()).toBe('/dashboard');
  });

  it.each(['/settings', '//evil.example/home', '/homepage', 'https://evil.example/inbox'])('ignores %s', (path) => {
    rememberAfterSignIn(path);
    expect(takeAfterSignIn()).toBe('/dashboard');
  });
});
