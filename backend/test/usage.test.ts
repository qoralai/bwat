import { afterEach, expect, it } from 'vitest';
import { bucket, release, sendUsageOnce, startUsageCount, usageFromSettings, type UsageTarget } from '../src/usage.ts';
import { useApp } from './app.ts';
import { describeDb } from './db/harness.ts';

const TARGET: UsageTarget = { measurementId: 'G-TEST123', apiSecret: 'sec-test' };

/** A fetch that records each call and answers `status`. */
function recorder(status = 204) {
  const calls: { url: string; body: unknown }[] = [];
  const fetchFn = (async (url: string, init: RequestInit) => {
    calls.push({ url, body: JSON.parse(String(init.body)) });
    return new Response(null, { status });
  }) as unknown as typeof fetch;
  return { calls, fetchFn };
}

const on = { enabled: async () => true };
const off = { enabled: async () => false };

it('buckets counts so no exact number leaves the install', () => {
  expect([0, 1, 2, 5, 6, 20, 21, 100, 101, 5000].map((n) => bucket(n))).toEqual([
    '0', '1', '2-5', '2-5', '6-20', '6-20', '21-100', '21-100', '100+', '100+',
  ]);
});

it('sends a release number as it is, and any other build label as unknown', () => {
  expect(['0.22.0', 'v1.2.3', '1.2.3-acme.internal', 'build-on-acme-ci', '', undefined].map((v) => release(v))).toEqual([
    '0.22.0', 'v1.2.3', 'unknown', 'unknown', 'unknown', 'unknown',
  ]);
});

describeDb('the daily usage count (QOR-5186)', () => {
  const t = useApp();
  let stop: (() => Promise<void>) | undefined;
  afterEach(() => stop?.());

  it('sends one install_active event with the install id, version, tier and bucketed counts', async () => {
    await t.pool.query(`DELETE FROM meetings`);
    await t.pool.query(`INSERT INTO meetings (occurrence_uuid, meeting_number, started_at) VALUES ('u-recent', '123456789', now() - interval '3 days'), ('u-old', '123456789', now() - interval '60 days')`);
    const { calls, fetchFn } = recorder();
    const sent = await sendUsageOnce(t.pool, on, { version: '0.22.0', tier: 'production' }, TARGET, fetchFn);
    expect(sent).toBe(true);
    expect(calls).toHaveLength(1);
    expect(calls[0]!.url).toBe('https://www.google-analytics.com/mp/collect?measurement_id=G-TEST123&api_secret=sec-test');
    const body = calls[0]!.body as { client_id: string; events: { name: string; params: Record<string, unknown> }[] };
    expect(body.client_id).toMatch(/^[0-9a-f-]{36}$/);
    expect(body.events).toEqual([
      {
        name: 'install_active',
        params: { version: '0.22.0', tier: 'production', members: expect.any(String), meetings_30d: '1', engagement_time_msec: 1 },
      },
    ]);
    // The same install sends the same id every day.
    await sendUsageOnce(t.pool, on, { version: '0.22.0', tier: 'production' }, TARGET, fetchFn);
    expect((calls[1]!.body as { client_id: string }).client_id).toBe(body.client_id);
  });

  it('carries no name, email, meeting title or transcript text', async () => {
    const { calls, fetchFn } = recorder();
    await sendUsageOnce(t.pool, on, { version: undefined, tier: undefined }, TARGET, fetchFn);
    const sent = JSON.stringify(calls[0]!.body);
    expect(sent).not.toMatch(/@|occurrence|meeting_number|speaker|text"/);
    expect((calls[0]!.body as { events: { params: Record<string, unknown> }[] }).events[0]!.params).toMatchObject({ version: 'unknown', tier: 'unknown' });
  });

  it('sends nothing when the installer or an admin said no', async () => {
    const { calls, fetchFn } = recorder();
    expect(await sendUsageOnce(t.pool, off, { version: '1', tier: 'local' }, TARGET, fetchFn)).toBe(false);
    expect(calls).toEqual([]);
  });

  it('sends nothing while no Analytics target is built in', async () => {
    const { calls, fetchFn } = recorder();
    expect(await sendUsageOnce(t.pool, on, { version: '1', tier: 'local' }, { measurementId: '', apiSecret: '' }, fetchFn)).toBe(false);
    expect(calls).toEqual([]);
  });

  it('reads the switch from settings: a stored value wins, unset or reset falls back to the installer (off here)', async () => {
    const settings = usageFromSettings(t.pool);
    const store = (value: string) =>
      t.pool.query(
        `INSERT INTO settings (key, value, revision) VALUES ('usage_count_enabled', $1, 1)
         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, revision = settings.revision + 1`,
        [value],
      );
    // No BWAT_USAGE_COUNT=on in the test environment: a stack setup never ran is not counted.
    expect(await settings.enabled()).toBe(false);
    await store('true');
    expect(await settings.enabled()).toBe(true);
    await store('false');
    expect(await settings.enabled()).toBe(false);
    await store('null');
    expect(await settings.enabled()).toBe(false);
  });

  it('logs a refused send by its status and keeps going', async () => {
    const events: { event: string; status?: unknown }[] = [];
    const push = (o: object) => void events.push(o as { event: string });
    const { fetchFn } = recorder(500);
    stop = startUsageCount(t.pool, on, { version: '1', tier: 'local' }, { info: push, error: push }, { target: TARGET, fetchFn, intervalMs: 50, firstMs: 0 });
    await expect.poll(() => events.length, { timeout: 3000 }).toBeGreaterThanOrEqual(2);
    expect(events[0]).toEqual({ event: 'usage.failed', status: 500 });
    expect(JSON.stringify(events)).not.toContain('sec-test');
  });

  it('logs a sent count', async () => {
    const events: string[] = [];
    const push = (o: object) => void events.push((o as { event: string }).event);
    const { fetchFn } = recorder();
    stop = startUsageCount(t.pool, on, { version: '1', tier: 'local' }, { info: push, error: push }, { target: TARGET, fetchFn, intervalMs: 60_000, firstMs: 0 });
    await expect.poll(() => events).toEqual(['usage.sent']);
  });
});
