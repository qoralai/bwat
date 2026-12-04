import type pg from 'pg';
import { repeat } from './repeat.ts';
import { storedOrDefault } from './settings/store.ts';

/**
 * The daily usage count (QOR-5186): once a day the backend tells Qoral's Google Analytics
 * that this install is running. One event, install_active, carrying this install's random id
 * (bwat.install_identity), the bwat version, the tier, and the number of members and of
 * meetings in the last 30 days, each as a range (bucket), never an exact number. No name,
 * email, meeting title, transcript text or address leaves the install. The installer asks
 * once (BWAT_USAGE_COUNT, default yes) and an admin can turn it off under Settings, Retention.
 */

/** The settings catalogue key that turns the count on or off. */
const KEY = 'usage_count_enabled';

/**
 * Where the count goes: a Google Analytics 4 web stream's measurement id and its
 * Measurement Protocol API secret. Both are public by design (every install carries them),
 * so anyone could send a fake count: they count installs, they guard nothing. While either
 * is empty, nothing is sent.
 */
export interface UsageTarget {
  measurementId: string;
  apiSecret: string;
}
export const USAGE_TARGET: UsageTarget = { measurementId: 'G-YH898EMQ28', apiSecret: 'l4uRwxRSQwK39588ztsP6Q' };

/** Where the on/off switch comes from: usageFromSettings. */
interface UsageSettings {
  enabled(): Promise<boolean>;
}

/** What the install says about itself: the release it runs and its tier (people-auth.ts). Unset says unknown. */
export interface UsageFacts {
  version: string | undefined;
  tier: string | undefined;
}

/**
 * The switch, read on every run: a stored value wins; unset or reset, the catalogue's default,
 * which the installer's answer sets: only BWAT_USAGE_COUNT=on counts, so a dev or test stack
 * that never ran setup is never counted.
 */
export function usageFromSettings(pool: pg.Pool): UsageSettings {
  return { enabled: async () => (await storedOrDefault(pool, KEY)) as boolean };
}

/** A release number (0.22.0, v1.2.3) as it is; any other build label says unknown, since it may name the company. */
export function release(version: string | undefined): string {
  return version && /^v?\d+\.\d+\.\d+$/.test(version) ? version : 'unknown';
}

/** A count as a range, so no exact number leaves the install. */
export function bucket(n: number): string {
  if (n <= 1) return String(Math.max(n, 0));
  if (n <= 5) return '2-5';
  if (n <= 20) return '6-20';
  if (n <= 100) return '21-100';
  return '100+';
}

/** A send Google refused, by its HTTP status only. */
class UsageRefused extends Error {
  readonly status: number;
  constructor(status: number) {
    super('usage count refused');
    this.status = status;
  }
}

/**
 * Sends today's count, unless the switch is off or no target is built in; true when sent.
 * Throws UsageRefused when Google answers with an error status.
 */
export async function sendUsageOnce(
  pool: pg.Pool,
  settings: UsageSettings,
  facts: UsageFacts,
  target: UsageTarget = USAGE_TARGET,
  fetchFn: typeof fetch = fetch,
): Promise<boolean> {
  if (!target.measurementId || !target.apiSecret) return false;
  if (!(await settings.enabled())) return false;
  const { rows } = await pool.query<{ install_id: string; members: number; meetings: number }>(
    `SELECT (SELECT install_id::text FROM install_identity) AS install_id,
            (SELECT count(*)::int FROM members) AS members,
            (SELECT count(*)::int FROM meetings WHERE started_at > now() - interval '30 days') AS meetings`,
  );
  const row = rows[0]!;
  const url =
    'https://www.google-analytics.com/mp/collect?measurement_id=' +
    encodeURIComponent(target.measurementId) +
    '&api_secret=' +
    encodeURIComponent(target.apiSecret);
  const body = {
    client_id: row.install_id,
    events: [
      {
        name: 'install_active',
        params: {
          version: release(facts.version),
          tier: facts.tier || 'unknown',
          members: bucket(row.members),
          meetings_30d: bucket(row.meetings),
          // Google counts an event as a visit only with some engagement time.
          engagement_time_msec: 1,
        },
      },
    ],
  };
  const response = await fetchFn(url, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(10_000) });
  if (!response.ok) throw new UsageRefused(response.status);
  return true;
}

type UsageLog = { info: (obj: object, msg?: string) => void; error: (obj: object, msg?: string) => void };

/**
 * Sends the count `firstMs` after start (ten minutes by default, so a stack that is only
 * being tried for a moment is not counted) and then every `intervalMs` (a day), until the
 * returned stop is called (repeat). A failure is logged by its HTTP status or error code
 * only, never the URL (it holds the API secret), and the next day's run still goes.
 */
export function startUsageCount(
  pool: pg.Pool,
  settings: UsageSettings,
  facts: UsageFacts,
  log: UsageLog,
  options: { target?: UsageTarget; fetchFn?: typeof fetch; intervalMs?: number; firstMs?: number } = {},
): () => Promise<void> {
  const run = async () => {
    try {
      if (await sendUsageOnce(pool, settings, facts, options.target, options.fetchFn)) log.info({ event: 'usage.sent' }, 'usage count sent');
    } catch (err) {
      if (err instanceof UsageRefused) log.error({ event: 'usage.failed', status: err.status }, 'usage count refused');
      else log.error({ event: 'usage.failed', code: (err as { code?: unknown }).code }, 'usage count failed');
    }
  };
  const day = 24 * 60 * 60 * 1000;
  return repeat(run, options.intervalMs ?? day, options.firstMs ?? 10 * 60 * 1000).stop;
}
