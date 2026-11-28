import posthog, { type CaptureOptions, type PostHogConfig } from 'posthog-js';
import type { AnalyticsSettings } from './instance';
import { removeRetiredKeys } from './storage';

/**
 * The only way into PostHog (ADR 0034). It starts on page load wherever the Instance has
 * analytics, keeps its state in memory and stores nothing on the device, so it asks no consent.
 */

let superProperties: Record<string, unknown> = {};
let settings: AnalyticsSettings | null = null;
// A User known while PostHog can't capture yet, identified once it can.
let pendingUserId: string | null = null;

/** Removes what this Instance's PostHog stored before it ran in memory only, for visitors who accepted the old banner. */
function removePostHogLeftovers(key: string): void {
  // Only names holding this Instance's key: another site's PostHog on the same parent domain keeps its own.
  const isOwnPostHogKey = (name: string) =>
    name.startsWith(`ph_${key}_`) ||
    name.startsWith(`ph_conv_${key}`) ||
    name === `__ph_opt_in_out_${key}`;
  for (const store of [window.localStorage, window.sessionStorage]) {
    Object.keys(store)
      .filter(isOwnPostHogKey)
      .forEach((name) => store.removeItem(name));
  }
  // A cookie is only removed with the domain it was set on, and PostHog sets it on the parent domain.
  const hostParts = window.location.hostname.split('.');
  const domains = [
    '',
    ...hostParts.map((_, i) => `; domain=.${hostParts.slice(i).join('.')}`).slice(0, -1),
  ];
  for (const cookie of document.cookie.split(';')) {
    const name = cookie.split('=')[0].trim();
    if (!isOwnPostHogKey(name)) continue;
    for (const domain of domains) {
      document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/${domain}`;
    }
  }
}

function isProtocolCallback(path = window.location.pathname): boolean {
  return (
    (path.startsWith('/oauth/') && path.endsWith('/callback')) ||
    path === '/auth/magic-link/callback'
  );
}

function redactUrls(value: unknown): unknown {
  if (typeof value === 'string' && /^https?:\/\//i.test(value)) {
    try {
      const url = new URL(value);
      url.search = '';
      url.hash = '';
      return url.href;
    } catch {
      return undefined;
    }
  }
  if (Array.isArray(value)) return value.map(redactUrls);
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value).map(([key, entry]) => [key, redactUrls(entry)]),
    );
  }
  return value;
}

function capturing(): boolean {
  return posthog.__loaded && !isProtocolCallback();
}

function registerAll(): void {
  posthog.register({ ...superProperties, env: settings?.env });
}

function sendPendingIdentity(): void {
  if (pendingUserId === null || !capturing()) return;
  posthog.identify(pendingUserId);
  pendingUserId = null;
}

/** No-op on an Instance without analytics or on a sign-in callback page. */
function startPostHog(): void {
  if (!settings || isProtocolCallback()) return;
  if (!posthog.__loaded) init(settings);
  sendPendingIdentity();
}

function init(analytics: AnalyticsSettings): void {
  const config: Partial<PostHogConfig> = {
    api_host: analytics.host,
    // Cover SDK events too; callback documents never initialize capture.
    before_send: (event) => {
      if (!event || isProtocolCallback()) return null;
      event.properties = redactUrls(event.properties) as typeof event.properties;
      return event;
    },
    ui_host: analytics.ui_host,
    // No cookies or storage: a visitor gets a new anonymous ID on every page load.
    persistence: 'memory',
    // Off whatever the PostHog project allows: recordings would need consent.
    disable_session_recording: true,
    // Cheaper, and keeps anonymous traffic out of the persons table.
    person_profiles: 'identified_only',
    // Autocapture only fires $pageview on initial load; PostHogPageviewTracker covers SPA navigations.
    capture_pageview: false,
    capture_pageleave: true,
    capture_exceptions: true,
  };
  posthog.init(analytics.key, config);
  registerAll();
}

/** Takes the Instance's analytics settings at app start and starts PostHog. With null, it never loads. */
export function startAnalytics(analytics: AnalyticsSettings | null): void {
  try {
    removeRetiredKeys();
    if (analytics) removePostHogLeftovers(analytics.key);
  } catch {
    // A browser that blocks storage throws on access; there is then nothing to clean up.
  }
  settings = analytics;
  startPostHog();
}

/** The User ID alone: no email or name reaches PostHog. */
export function identifyUser(userId: string): void {
  pendingUserId = userId;
  sendPendingIdentity();
}

/** The visitor's anonymous PostHog ID, for X sign-in to merge into the User; null with analytics off. */
export function anonymousId(): string | null {
  return capturing() ? posthog.get_distinct_id() : null;
}

export function resetPostHog(): void {
  pendingUserId = null;
  if (!posthog.__loaded) return;
  posthog.reset();
  // reset() drops super properties, and the $pageleave that follows a sign-out still needs them.
  registerAll();
}

export function capturePageview(path: string): void {
  if (isProtocolCallback(path.split('?')[0])) return;
  startPostHog();
  if (!capturing()) return;
  posthog.capture('$pageview', { $current_url: window.location.origin + path });
}

export function captureEvent(
  event: string,
  properties?: Record<string, unknown>,
  options?: CaptureOptions,
): void {
  if (!capturing()) return;
  posthog.capture(event, properties, options);
}

/** Kept until PostHog starts, so properties registered before it still reach it. */
export function registerSuperProperties(props: Record<string, unknown>): void {
  superProperties = { ...superProperties, ...props };
  if (capturing()) posthog.register(props);
}
