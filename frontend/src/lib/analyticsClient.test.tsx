import { render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('posthog-js', () => {
  const posthog = {
    __loaded: false,
    init: vi.fn(() => {
      posthog.__loaded = true;
    }),
    reset: vi.fn(),
    identify: vi.fn(),
    capture: vi.fn(),
    register: vi.fn(),
  };
  return { default: posthog };
});

import posthog from 'posthog-js';
import { CompanyFooter } from '@/features/legal/CompanyFooter';
import { PostHogPageviewTracker } from '@/lib/PostHogPageviewTracker';
import { track, trackBeforeLeaving } from '@/lib/analytics';
import {
  identifyUser,
  registerSuperProperties,
  resetPostHog,
  startAnalytics,
} from '@/lib/analyticsClient';
import { DEFAULT_INSTANCE, type AnalyticsSettings } from '@/lib/instance';
import { InstanceProvider } from '@/features/instance/InstanceProvider';

const mocked = posthog as unknown as typeof posthog & { __loaded: boolean };

const ANALYTICS: AnalyticsSettings = {
  key: 'phc_test',
  host: 'https://eu.i.posthog.com',
  ui_host: 'https://eu.posthog.com',
  env: 'prod',
};

/** A visitor on a public page: the pageview tracker and the company footer. */
function renderPage(path = '/login', analytics: AnalyticsSettings | null = ANALYTICS) {
  return render(
    <InstanceProvider instance={{ ...DEFAULT_INSTANCE, analytics }}>
      <MemoryRouter
        initialEntries={[path]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <PostHogPageviewTracker />
        <CompanyFooter />
      </MemoryRouter>
    </InstanceProvider>,
  );
}

const initConfig = () => vi.mocked(posthog.init).mock.calls[0]?.[1];

beforeEach(() => {
  mocked.__loaded = false;
  vi.clearAllMocks();
});

afterEach(() => {
  window.history.replaceState({}, '', '/');
});

describe('An Instance without analytics', () => {
  it('never loads PostHog', () => {
    startAnalytics(null);
    renderPage('/login', null);
    track('login_x_clicked');
    identifyUser('user_01HZX');
    expect(posthog.init).not.toHaveBeenCalled();
    expect(posthog.capture).not.toHaveBeenCalled();
    expect(posthog.identify).not.toHaveBeenCalled();
  });
});

describe('An Instance with analytics', () => {
  it('starts PostHog on page load, keeping its state in memory and never recording sessions', () => {
    startAnalytics(ANALYTICS);
    expect(posthog.init).toHaveBeenCalledTimes(1);
    expect(posthog.init).toHaveBeenCalledWith('phc_test', expect.anything());
    expect(initConfig()).toMatchObject({
      api_host: 'https://eu.i.posthog.com',
      ui_host: 'https://eu.posthog.com',
      persistence: 'memory',
      disable_session_recording: true,
    });
  });

  it("tags every event with the Instance's env", () => {
    startAnalytics({ ...ANALYTICS, env: 'staging' });
    expect(posthog.register).toHaveBeenCalledWith(expect.objectContaining({ env: 'staging' }));
  });

  it('sends the page on screen and declared events', () => {
    startAnalytics(ANALYTICS);
    renderPage('/login');
    expect(posthog.capture).toHaveBeenCalledWith('$pageview', {
      $current_url: `${window.location.origin}/login`,
    });
    track('login_x_clicked');
    expect(posthog.capture).toHaveBeenCalledWith('login_x_clicked', undefined, undefined);
  });

  it('sends an event before leaving at once instead of batching it', () => {
    startAnalytics(ANALYTICS);
    trackBeforeLeaving('account_deleted');
    expect(posthog.capture).toHaveBeenCalledWith('account_deleted', undefined, {
      send_instantly: true,
    });
  });

  it('keeps tagging events with env and the other super properties after signing out', () => {
    startAnalytics(ANALYTICS);
    registerSuperProperties({ theme: 'dark' });
    vi.mocked(posthog.register).mockClear();
    resetPostHog();
    expect(posthog.reset).toHaveBeenCalledTimes(1);
    expect(posthog.register).toHaveBeenLastCalledWith(
      expect.objectContaining({ env: 'prod', theme: 'dark' }),
    );
  });

  it('identifies a person by their User ID alone', () => {
    startAnalytics(ANALYTICS);
    identifyUser('user_01HZX');
    expect(posthog.identify).toHaveBeenCalledWith('user_01HZX');
  });
});

describe('OAuth protocol privacy', () => {
  it('does not start or identify through the SDK on a callback document', () => {
    window.history.replaceState({}, '', '/oauth/x/callback?code=private-code&state=private-state');
    startAnalytics(ANALYTICS);
    track('login_x_clicked');
    identifyUser('test-user');
    expect(posthog.identify).not.toHaveBeenCalled();
    expect(posthog.init).not.toHaveBeenCalled();
    expect(posthog.capture).not.toHaveBeenCalled();
  });
});

it('redacts protocol query and fragment values inherited by SDK automatic events', () => {
  startAnalytics(ANALYTICS);
  const beforeSend = initConfig()?.before_send;
  if (typeof beforeSend !== 'function') throw new Error('Missing SDK privacy boundary');
  const event = beforeSend({
    uuid: '00000000-0000-4000-8000-000000000000',
    event: '$identify',
    properties: {
      $current_url: 'https://pumpkit.example/new?code=secret#token',
      $referrer: 'https://pumpkit.example/oauth/x/callback?code=secret&state=bound',
      $set: { $initial_current_url: 'https://pumpkit.example/oauth/x/callback?code=secret' },
    },
  } as Parameters<typeof beforeSend>[0]);
  expect(JSON.stringify(event)).not.toContain('secret');
  expect(JSON.stringify(event)).not.toContain('bound');
  window.history.replaceState({}, '', '/oauth/x/callback?code=secret&state=bound');
  expect(
    beforeSend({
      uuid: '00000000-0000-4000-8000-000000000001',
      event: '$autocapture',
      properties: {},
    } as Parameters<typeof beforeSend>[0]),
  ).toBeNull();
});

describe('Storage left by the old consent banner', () => {
  const expired = 'expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/';
  const cookies = () => document.cookie.split('; ').sort();

  beforeEach(() => {
    localStorage.setItem('ph_phc_test_posthog', '{"distinct_id":"anon"}');
    localStorage.setItem('pumpkit:analytics-consent', '"granted"');
    localStorage.setItem('pumpkit:theme', '"dark"');
    sessionStorage.setItem('pumpkit:posthog-identified', '1');
    document.cookie = 'ph_phc_test_posthog=%7B%7D; path=/';
    document.cookie = '__ph_opt_in_out_phc_test=1; path=/';
    document.cookie = 'other=kept; path=/';
  });

  afterEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    document.cookie = `other=; ${expired}`;
  });

  it('is removed at start with analytics, leaving the rest', () => {
    startAnalytics(ANALYTICS);
    expect(Object.keys(localStorage)).toEqual(['pumpkit:theme']);
    expect(Object.keys(sessionStorage)).toEqual([]);
    expect(document.cookie).toBe('other=kept');
  });

  it('keeps PostHog storage at start without analytics, removing only retired keys', () => {
    startAnalytics(null);
    expect(Object.keys(localStorage).sort()).toEqual(['ph_phc_test_posthog', 'pumpkit:theme']);
    expect(Object.keys(sessionStorage)).toEqual([]);
    expect(cookies()).toEqual([
      '__ph_opt_in_out_phc_test=1',
      'other=kept',
      'ph_phc_test_posthog=%7B%7D',
    ]);
    document.cookie = `ph_phc_test_posthog=; ${expired}`;
    document.cookie = `__ph_opt_in_out_phc_test=; ${expired}`;
  });

  it("leaves another site's PostHog storage on the same domain alone", () => {
    localStorage.setItem('ph_phc_other_posthog', '{"distinct_id":"theirs"}');
    document.cookie = 'ph_phc_other_posthog=%7B%7D; path=/';
    startAnalytics(ANALYTICS);
    expect(Object.keys(localStorage).sort()).toEqual(['ph_phc_other_posthog', 'pumpkit:theme']);
    expect(cookies()).toEqual(['other=kept', 'ph_phc_other_posthog=%7B%7D']);
    document.cookie = `ph_phc_other_posthog=; ${expired}`;
  });

  it('does not stop analytics from starting when the browser blocks storage', () => {
    const blocked = vi.spyOn(window, 'localStorage', 'get').mockImplementation(() => {
      throw new DOMException('Access denied', 'SecurityError');
    });
    try {
      expect(() => startAnalytics(ANALYTICS)).not.toThrow();
    } finally {
      blocked.mockRestore();
    }
    expect(posthog.init).toHaveBeenCalledWith('phc_test', expect.anything());
  });
});
