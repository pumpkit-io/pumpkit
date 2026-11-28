import posthog, { type CaptureOptions, type PostHogConfig } from 'posthog-js';
import type { AnalyticsSettings } from './instance';

/**
 * The only way into PostHog (ADR 0034). It starts on page load wherever the Instance has
 * analytics, keeps its state in memory and stores nothing on the device, so it asks no consent.
 */

let superProperties: Record<string, unknown> = {};
let settings: AnalyticsSettings | null = null;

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

/** No-op on an Instance without analytics. */
function startPostHog(): void {
  if (!settings || isProtocolCallback() || posthog.__loaded) return;
  const config: Partial<PostHogConfig> = {
    api_host: settings.host,
    // Cover SDK events too; callback documents never initialize capture.
    before_send: (event) => {
      if (!event || isProtocolCallback()) return null;
      event.properties = redactUrls(event.properties) as typeof event.properties;
      return event;
    },
    ui_host: settings.ui_host,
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
  posthog.init(settings.key, config);
  posthog.register({ ...superProperties, env: settings.env });
}

/** Takes the Instance's analytics settings at app start and starts PostHog. With null, it never loads. */
export function startAnalytics(analytics: AnalyticsSettings | null): void {
  settings = analytics;
  startPostHog();
}

/** The User ID alone: no email or name reaches PostHog. */
export function identifyUser(userId: string): void {
  if (!capturing()) return;
  posthog.identify(userId);
}

export function resetPostHog(): void {
  if (!posthog.__loaded) return;
  posthog.reset();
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
