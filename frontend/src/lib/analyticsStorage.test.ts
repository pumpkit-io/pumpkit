import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { capturePageview, identifyUser, resetPostHog, startAnalytics } from './analyticsClient';
import { track } from './analytics';

// The real SDK, not a mock: only it shows what PostHog writes to the device.
beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response('{}', { status: 200 })),
  );
  localStorage.clear();
  sessionStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

it('stores nothing in cookies, local storage or session storage after a page load and sign-in', async () => {
  startAnalytics({
    key: 'phc_test',
    host: 'https://eu.i.posthog.com',
    ui_host: 'https://eu.posthog.com',
    env: 'prod',
  });
  capturePageview('/');
  track('login_x_clicked');
  identifyUser('user_01HZX');
  capturePageview('/new');
  resetPostHog();
  await new Promise((resolve) => setTimeout(resolve, 50));

  expect(document.cookie).toBe('');
  expect(Object.keys(localStorage)).toEqual([]);
  expect(Object.keys(sessionStorage)).toEqual([]);
});
