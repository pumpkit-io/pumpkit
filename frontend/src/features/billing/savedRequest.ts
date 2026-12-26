import { storageKey } from '@/lib/storage';

type SavedRequestKey = 'coupon-redemption' | 'paid-signup' | 'plan-change';

/**
 * The billing request this tab saved under `key` before sending it, so a reload can finish it.
 * Null when there is none, `isValid` refuses it, or the browser refuses storage.
 */
export function readSavedRequest<T>(
  key: SavedRequestKey,
  isValid: (request: T) => boolean,
): T | null {
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(storageKey(key)) ?? 'null');
    if (!value || typeof value !== 'object') return null;
    const request = value as T;
    return isValid(request) ? request : null;
  } catch {
    return null;
  }
}
