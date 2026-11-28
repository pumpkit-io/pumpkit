import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { capturePageview, identifyUser, resetPostHog, startAnalytics } from './analyticsClient';
import { track } from './analytics';

// The real SDK, not a mock: only it shows what PostHog writes to the device.
beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response('{}', { status: 200 })),
  );
  localStorage.clear();
  sessionStorage.clear();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function expectNothingStored() {
  expect(document.cookie).toBe('');
  expect(Object.keys(localStorage)).toEqual([]);
  expect(Object.keys(sessionStorage)).toEqual([]);
}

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
  // Past the SDK's batch flush and its other timers, so whatever they would write is written.
  await vi.advanceTimersByTimeAsync(60_000);
  expectNothingStored();

  resetPostHog();
  await vi.advanceTimersByTimeAsync(60_000);
  expectNothingStored();
});
