import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import { InstanceProvider } from '@/features/instance/InstanceProvider';
import { DEFAULT_INSTANCE, type AnalyticsSettings } from '@/lib/instance';
import { startAnalytics } from '@/lib/analyticsClient';
import { redirectTo } from '@/lib/navigation';
import { xSignInService } from '@/services/xSignInService';
import { Login } from './Login';

vi.mock('@/services/xSignInService', () => ({ xSignInService: { start: vi.fn() } }));
vi.mock('@/lib/navigation', () => ({ redirectTo: vi.fn() }));
vi.mock('posthog-js', () => {
  const posthog = {
    __loaded: false,
    init: vi.fn(() => {
      posthog.__loaded = true;
    }),
    register: vi.fn(),
    capture: vi.fn(),
    get_distinct_id: vi.fn(() => ANONYMOUS_ID),
  };
  return { default: posthog };
});

import posthog from 'posthog-js';

const ANONYMOUS_ID = '019ac1f2-3b4c-7d5e-8f60-123456789abc';
const ANALYTICS: AnalyticsSettings = {
  key: 'phc_test',
  host: 'https://eu.i.posthog.com',
  ui_host: 'https://eu.posthog.com',
  env: 'prod',
};

beforeEach(() => {
  (posthog as unknown as { __loaded: boolean }).__loaded = false;
  vi.clearAllMocks();
  startAnalytics(null);
});

function show(error = '') {
  render(
    <InstanceProvider instance={DEFAULT_INSTANCE}>
      <MemoryRouter initialEntries={[`/login${error}`]}>
        <Login />
      </MemoryRouter>
    </InstanceProvider>,
  );
}

it('offers only X, named for screen readers, without an authorization note', () => {
  show();
  const button = screen.getByRole('button', { name: 'Continue with X' });
  expect(button).toHaveTextContent(/^Continue with$/);
  expect(button.querySelector('svg')).toBeInTheDocument();
  expect(screen.queryByText(/authorizes/)).not.toBeInTheDocument();
  expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
  expect(screen.queryByText(/Continue with Google/)).not.toBeInTheDocument();
});

it('opens X once and disables repeated activation', async () => {
  vi.mocked(xSignInService.start).mockResolvedValue('https://x.com/authorize');
  show();
  fireEvent.click(screen.getByRole('button', { name: 'Continue with X' }));
  const opening = screen.getByRole('button', { name: 'Continue with X' });
  expect(opening).toBeDisabled();
  expect(opening).toHaveAttribute('aria-busy', 'true');
  expect(opening).toHaveTextContent(/^Opening\s*…$/);
  expect(opening.querySelector('svg')).toBeInTheDocument();
  expect(redirectTo).not.toHaveBeenCalled();
  await vi.waitFor(() => expect(redirectTo).toHaveBeenCalledWith('https://x.com/authorize'));
  expect(xSignInService.start).toHaveBeenCalledTimes(1);
});

it("hands X sign-in the visitor's anonymous analytics ID", async () => {
  startAnalytics(ANALYTICS);
  vi.mocked(xSignInService.start).mockResolvedValue('https://x.com/authorize');
  show();
  fireEvent.click(screen.getByRole('button', { name: 'Continue with X' }));
  await vi.waitFor(() => expect(redirectTo).toHaveBeenCalled());
  expect(xSignInService.start).toHaveBeenCalledWith(ANONYMOUS_ID);
});

it('hands X sign-in no analytics ID when analytics are off', async () => {
  vi.mocked(xSignInService.start).mockResolvedValue('https://x.com/authorize');
  show();
  fireEvent.click(screen.getByRole('button', { name: 'Continue with X' }));
  await vi.waitFor(() => expect(redirectTo).toHaveBeenCalled());
  expect(xSignInService.start).toHaveBeenCalledWith(null);
  expect(posthog.get_distinct_id).not.toHaveBeenCalled();
});

it('announces provider failure and permits retry', async () => {
  vi.mocked(xSignInService.start).mockRejectedValue(new Error('network unavailable'));
  show();
  fireEvent.click(screen.getByRole('button', { name: 'Continue with X' }));
  expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't open X. Try again.");
  expect(screen.getByRole('button', { name: 'Continue with X' })).toBeEnabled();
});

it('explains how to retry after missing confirmed email', () => {
  show('?error=x_email_required');
  expect(screen.getByRole('alert')).toHaveTextContent('Confirm an email address on X');
});

it('says the account is deleted once, after the User deleted it', () => {
  show('?notice=account_deleted');
  expect(screen.getByRole('status')).toHaveTextContent('Your account is deleted.');
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});
