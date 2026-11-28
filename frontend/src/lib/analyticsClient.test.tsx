import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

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
import { startAnalytics, identifyUser } from '@/lib/analyticsClient';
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
    expect(initConfig()).not.toHaveProperty('session_recording');
    expect(initConfig()).not.toHaveProperty('opt_out_capturing_by_default');
  });

  it("tags every event with the Instance's env", () => {
    startAnalytics({ ...ANALYTICS, env: 'staging' });
    expect(posthog.register).toHaveBeenCalledWith(expect.objectContaining({ env: 'staging' }));
  });

  it('asks for no consent: no banner and no Cookie settings', () => {
    startAnalytics(ANALYTICS);
    renderPage();
    expect(screen.queryByRole('region', { name: 'Analytics consent' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Cookie settings' })).not.toBeInTheDocument();
    expect(screen.queryByText(/allow analytics/i)).not.toBeInTheDocument();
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
    window.history.replaceState({}, '', '/');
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
  window.history.replaceState({}, '', '/');
});
