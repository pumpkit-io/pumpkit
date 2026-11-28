import { afterEach, expect, it, vi } from 'vitest';
import { api } from './apiService';
import { xSignInService } from './xSignInService';

afterEach(() => vi.restoreAllMocks());

it('starts X sign-in with the analytics ID it is given', async () => {
  const get = vi
    .spyOn(api, 'get')
    .mockResolvedValue({ data: { url: 'https://x.com/authorize' } } as never);

  expect(await xSignInService.start('019ac1f2-3b4c-7d5e-8f60-123456789abc')).toBe(
    'https://x.com/authorize',
  );
  expect(get).toHaveBeenCalledWith('/login/x', {
    params: { analytics_id: '019ac1f2-3b4c-7d5e-8f60-123456789abc' },
  });
});

it('starts X sign-in with no analytics ID when there is none', async () => {
  const get = vi
    .spyOn(api, 'get')
    .mockResolvedValue({ data: { url: 'https://x.com/authorize' } } as never);

  await xSignInService.start(null);

  expect(get).toHaveBeenCalledWith('/login/x', { params: {} });
});
