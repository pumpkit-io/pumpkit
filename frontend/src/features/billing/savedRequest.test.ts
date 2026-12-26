import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { storageKey } from '@/lib/storage';
import { readSavedRequest } from './savedRequest';

interface Request {
  operationId: string;
}

const read = () =>
  readSavedRequest<Request>('plan-change', (request) => typeof request.operationId === 'string');
const save = (value: string) => sessionStorage.setItem(storageKey('plan-change'), value);

describe('readSavedRequest', () => {
  beforeEach(() => sessionStorage.clear());
  afterEach(() => vi.restoreAllMocks());

  it('gives back a valid request', () => {
    save('{"operationId":"op-1"}');
    expect(read()).toEqual({ operationId: 'op-1' });
  });

  it('is null when nothing is saved', () => {
    expect(read()).toBeNull();
  });

  it.each(['{not json', '"text"', 'null', '{"operationId":1}'])('refuses %s', (value) => {
    save(value);
    expect(read()).toBeNull();
  });

  it('is null when the browser refuses storage', () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('denied');
    });
    expect(read()).toBeNull();
  });
});
