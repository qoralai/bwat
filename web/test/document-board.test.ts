import { afterEach, describe, expect, it } from 'vitest';
import { ADA, CARD, fakeServer, feedOf, loadPage, MEETING, TOKEN, until, type Call } from './board-harness.ts';

// An imported document on the board (board.html), as a meeting is: a source of its own, listed with
// the meetings, its cards read from the card service (GET /v1/documents/{id}/cards) and acted on
// with every card action a meeting's card has.
let close: (() => void) | undefined;
afterEach(() => close?.());

const DOC = 'd0c0d0c0-0000-4000-8000-000000000001';
const TODO = 'c0000000-0000-4000-8000-000000000001';
const DECISION = 'c0000000-0000-4000-8000-000000000002';
const ARCHIVED = 'c0000000-0000-4000-8000-000000000003';
const IMPORTED_AT = new Date().toISOString();

// A document's carnet as the card service lists it (cards/api/app.py _documents).
const doc = (fields: Record<string, unknown> = {}) => ({
  id: DOC, title: 'Polaris v2', created_by_member_id: ADA, created_by_label: 'Ada', created_at: IMPORTED_AT,
  state: 'done', read_through: 707, passage_count: 708, error: null, cards: 2, cards_version: 1, ...fields,
});
// A document's card as the card service has it (card_view): no meeting, its carnet, and each quote
// under the heading path of the passage it came from (its speaker).
const card = (id: string, kind: string, title: string, fields: Record<string, unknown> = {}) => ({
  id, display_id: kind[0]!.toUpperCase() + '-' + id.slice(-1), kind, title, status: 'open', archived: false, revision: 3,
  detail_html: '<p>Why it matters.</p>', owner_member_id: null, owner_label: null, owner_name: null, owner_by: null,
  merged_into: null, superseded_by: null, merged_from: [], related: [], answered_by: [], routed: [], hint: null,
  meeting_id: null, occurrence_id: null, home_meeting_id: null, carnet_id: DOC, carnet_title: 'Polaris v2',
  evidence: [{ meeting_id: null, epoch: 0, seq: 4, speaker: 'README.md > Setup > Keys', speaker_member_id: null, quote: 'rotate the signing key' }],
  ...fields,
});

function server({ docs = [doc()], cards = [
  card(TODO, 'task', 'Rotate the signing key', { status: 'draft' }),
  card(DECISION, 'decision', 'Postgres 16 is the database', { evidence: [{ meeting_id: null, epoch: 0, seq: 9, speaker: 'docs/db.md > Choice', speaker_member_id: null, quote: 'we run Postgres 16' }] }),
  card(ARCHIVED, 'question', 'Archived one', { archived: true }),
], documentsDown = false, openMore = [] as Record<string, unknown>[], documentOrders = {} as Record<string, { order: string[]; version: number }>, pastWeeks = 0 } = {}) {
  const writes = { closed: false };
  return fakeServer({
    openMore, documentOrders, pastWeeks,
    extra: {
      'GET /v1/documents': () => (documentsDown ? [500, { error: 'internal' }] : [200, { documents: docs }]),
      [`GET /v1/documents/${DOC}/cards`]: () => [200, cards],
      [`POST /v1/cards/${TODO}/archive`]: () => { writes.closed = true; return [200, { ...cards[0], archived: true, status: 'done', revision: 4 }]; },
      [`PUT /v1/cards/${TODO}/owner`]: () => [200, { ...cards[0], owner_member_id: ADA, status: 'open', revision: 4 }],
    },
  });
}

const open = async (s: ReturnType<typeof server>, query = `?source=${DOC}`) => {
  const loaded = await loadPage('board.html', s, query);
  close = () => loaded.window.close();
  return loaded;
};
const cardEl = (document: Document, id: string) => document.querySelector(`#card-list [data-card="${id}"]`);
const text = (el: Element | null | undefined) => el?.textContent?.replace(/\s+/g, ' ').trim() ?? '';
const writesTo = (calls: Call[], path: string) => calls.filter((c) => c.method !== 'GET' && c.path === path);
const openIt = async (document: Document, id: string) => {
  await until(() => !!document.querySelector(`[data-open="${id}"]`));
  (document.querySelector(`[data-open="${id}"]`) as HTMLElement).click();
  await until(() => !!document.querySelector('#reader #do-done'));
};

describe('an imported document on the board (board.html)', () => {
  it('is a source beside the meetings, named by its title, in the week it was imported', async () => {
    // The week counts the document's cards (those not archived) with its meetings'.
    const without = await open(server({ docs: [] }));
    const meetingsOnly = (await feedOf(without.window)).weeks[0]!.n!;
    without.window.close();
    const { window, document, server: s } = await open(server());
    const feed = await feedOf<{ sources: Record<string, { label: string; document?: boolean; live: boolean }>; weeks: { n: number | null }[] }>(window);
    expect(feed.sources[DOC]).toMatchObject({ label: 'Polaris v2', document: true, live: false });
    expect(feed.sources[MEETING]).toBeDefined();
    expect(feed.weeks[0]!.n).toBe(meetingsOnly + 2);
    expect(s.calls.find((c) => c.path === '/v1/documents')!.authorization).toBe(`Bearer ${TOKEN}`);
    await until(() => !!cardEl(document, TODO));
    expect(document.querySelector('#page-title')!.textContent).toContain('Polaris v2');
  });

  it("shows the document's cards, drafts too, each quoting the passage under its headings, and none archived", async () => {
    // Every column, Risks and Decisions too (the board shows To-dos and Questions first).
    const { document, server: s } = await open(server(), `?source=${DOC}&cols=do,ask,risk,decided`);
    await until(() => !!cardEl(document, TODO));
    await until(() => !!cardEl(document, TODO) && !!cardEl(document, DECISION));
    // A draft says so, as a live meeting's does; a live card does not.
    expect(text(cardEl(document, TODO))).toContain('Draft');
    expect(text(cardEl(document, DECISION))).not.toContain('Draft');
    expect(cardEl(document, ARCHIVED)).toBeNull();
    // Only the document's: not the meeting's.
    expect(cardEl(document, CARD)).toBeNull();
    expect(s.calls.find((c) => c.path === `/v1/documents/${DOC}/cards`)!.authorization).toBe(`Bearer ${TOKEN}`);
    await openIt(document, DECISION);
    const reader = text(document.querySelector('#reader'));
    expect(reader).toContain('docs/db.md > Choice');
    expect(reader).toContain('“we run Postgres 16”');
    expect(reader).not.toContain('Unknown speaker');
    // Where it is from: the document, by its passage counted from 1, never a transcript line.
    expect(reader).toContain('FROM THE DOCUMENT');
    expect(reader).not.toContain('FROM THE MEETING');
    expect(reader).toContain('Receipt: passage 10');
    expect(reader).not.toContain('seq');
  });

  it("closes a document's card with Done, as a meeting's, with its revision", async () => {
    const { document, server: s } = await open(server());
    await openIt(document, TODO);
    (document.querySelector('#reader #do-done') as HTMLButtonElement).click();
    await until(() => writesTo(s.calls, `/v1/cards/${TODO}/archive`).length === 1);
    expect(writesTo(s.calls, `/v1/cards/${TODO}/archive`)[0]!.body).toEqual({ revision: 3, outcome: 'done' });
  });

  it("changes a document card's owner, as a meeting's", async () => {
    const { document, server: s } = await open(server());
    await openIt(document, TODO);
    (document.querySelector('#change-owner') as HTMLButtonElement).click();
    await until(() => !!document.querySelector('#owner-dialog [data-person="Ada"]'));
    (document.querySelector('#owner-dialog [data-person="Ada"]') as HTMLButtonElement).click();
    await until(() => writesTo(s.calls, `/v1/cards/${TODO}/owner`).length === 1);
    expect(writesTo(s.calls, `/v1/cards/${TODO}/owner`)[0]!.body).toMatchObject({ owner_member_id: ADA, revision: 3 });
  });

  it("saves a drag of the document's to-dos as the document's order, by its carnet", async () => {
    const { window, document, server: s } = await open(server());
    await until(() => !!cardEl(document, TODO));
    await (window as unknown as { applyShared: (m: string, o: string[], v: number) => Promise<void> }).applyShared(DOC, [TODO], 0);
    await until(() => writesTo(s.calls, '/v1/orders').length === 1);
    expect(writesTo(s.calls, '/v1/orders')[0]!.body).toEqual({ carnet_id: DOC, order: [TODO], version: 0 });
  });

  it("shows the document's to-dos in the order someone dragged them into", async () => {
    const LATER = 'c0000000-0000-4000-8000-000000000005';
    const cards = [card(TODO, 'task', 'Rotate the signing key'), card(LATER, 'task', 'Write the runbook', { evidence: [{ meeting_id: null, epoch: 0, seq: 40, speaker: 'ops.md', speaker_member_id: null, quote: 'write the runbook' }] })];
    const ids = (document: Document) => [...document.querySelectorAll('#card-list [data-card]')].map((e) => e.getAttribute('data-card'));
    // Newest first, as a meeting's: the later passage at the top.
    const plain = await open(server({ cards }));
    await until(() => ids(plain.document).length === 2);
    expect(ids(plain.document)).toEqual([LATER, TODO]);
    plain.window.close();
    const { document } = await open(server({ cards, documentOrders: { [DOC]: { order: [TODO, LATER], version: 1 } } }));
    await until(() => ids(document).length === 2);
    expect(ids(document)).toEqual([TODO, LATER]);
  });

  it('offers no transcript download for a document', async () => {
    const { document } = await open(server());
    await until(() => !!cardEl(document, TODO));
    expect(document.querySelector<HTMLElement>('#meeting-more')!.hidden).toBe(true);
  });

  it("lists a document's live card in Open to-dos, under its document", async () => {
    const live = { ...card(TODO, 'task', 'Rotate the signing key'), meeting: null };
    const { document } = await open(server({ openMore: [live] }), '?source=open');
    await until(() => !!cardEl(document, TODO));
    expect(text(cardEl(document, TODO)!.querySelector('.card-source'))).toContain('Polaris v2');
  });

  it("keeps the meetings' board when the documents cannot be read", async () => {
    const { document } = await open(server({ documentsDown: true }), `?source=${MEETING}`);
    await until(() => !!cardEl(document, CARD));
  });
});

describe('imports in the filters column (ui/sidebar.js)', () => {
  const pinned = { storage: { 'bwat.study.v1.board.nav': '"open"' } };
  const load = async (s: ReturnType<typeof server>, query = '?source=all') => {
    const loaded = await loadPage('board.html', s, query, pinned);
    close = () => loaded.window.close();
    await until(() => !!cardEl(loaded.document, CARD) || !!cardEl(loaded.document, TODO));
    return loaded;
  };
  const rows = (document: Document, group: string) => [...document.querySelectorAll<HTMLAnchorElement>(`a[data-filter="${group}"]`)];
  const names = (document: Document, group: string) => rows(document, group).map((a) => text(a.querySelector('.fi-text')));
  const kind = (document: Document, k: string) => document.querySelector<HTMLButtonElement>(`#filter-kind [data-kind="${k}"]`)!;

  it('lists documents under Imports and not under Meetings, and picking one shows its cards', async () => {
    const { document, window } = await load(server());
    expect(names(document, 'imports')).toEqual(['Polaris v2']);
    expect(text(rows(document, 'imports')[0]!.querySelector('b'))).toBe('2');
    expect(names(document, 'meetings')).not.toContain('Polaris v2');
    expect(text(document.querySelector('#meeting-links'))).not.toContain('Polaris v2');
    rows(document, 'imports')[0]!.click();
    expect(new URLSearchParams(window.location.search).get('source')).toBe(DOC);
    expect(cardEl(document, TODO)).not.toBeNull();
    expect(cardEl(document, CARD)).toBeNull();
  });

  it("shows only the imports' cards, only the meetings', or all of them", async () => {
    const { document, window } = await load(server());
    expect([!!cardEl(document, TODO), !!cardEl(document, CARD)]).toEqual([true, true]);
    kind(document, 'imports').click();
    expect([!!cardEl(document, TODO), !!cardEl(document, CARD)]).toEqual([true, false]);
    expect(text(document.querySelector('#showing'))).toContain('Imports');
    kind(document, 'meetings').click();
    expect([!!cardEl(document, TODO), !!cardEl(document, CARD)]).toEqual([false, true]);
    expect(kind(document, 'meetings').getAttribute('aria-pressed')).toBe('true');
    // An import picked while only meetings show is shown.
    rows(document, 'imports')[0]!.click();
    expect(new URLSearchParams(window.location.search).has('kind')).toBe(false);
    expect(cardEl(document, TODO)).not.toBeNull();
    kind(document, 'imports').click();
    expect(new URLSearchParams(window.location.search).get('source')).toBe('all');
    kind(document, '').click();
    expect([!!cardEl(document, TODO), !!cardEl(document, CARD)]).toEqual([true, true]);
  });

  it('opens the week of an import the board does not hold, with its card count from the listing', async () => {
    const old = new Date(Date.now() - 60 * 86400e3).toISOString();
    const { document, window } = await load(server({ docs: [doc({ created_at: old, cards: 7 })], pastWeeks: 1 }));
    await until(() => rows(document, 'imports').length > 0);
    expect(text(rows(document, 'imports')[0]!.querySelector('b'))).toBe('7');
    rows(document, 'imports')[0]!.click();
    expect(new URLSearchParams(window.location.search).has('week')).toBe(true);
    await until(() => !!cardEl(document, TODO));
  });

  it('offers every week when the imports are all from older ones', async () => {
    const old = new Date(Date.now() - 60 * 86400e3).toISOString();
    const { document, window } = await load(server({ docs: [doc({ created_at: old })], pastWeeks: 1 }));
    kind(document, 'imports').click();
    expect(text(document.querySelector('#card-list'))).toContain('No imported cards here.');
    document.querySelector<HTMLButtonElement>('[data-empty="weeks"]')!.click();
    expect(new URLSearchParams(window.location.search).get('week')).toBe('all');
    await until(() => !!cardEl(document, TODO));
  });

  it("counts only the meetings' cards over the meetings list", async () => {
    const { document } = await load(server());
    const without = await loadPage('board.html', server({ docs: [] }), '?source=all', pinned);
    await until(() => !!cardEl(without.document, CARD));
    const line = (d: Document) => text(d.querySelector('.nav-meetings > .small'));
    expect(line(document)).toBe(line(without.document));
    without.window.close();
  });

  it('has no Imports section and no switch until something is imported', async () => {
    const { document } = await load(server({ docs: [] }));
    expect(rows(document, 'imports')).toEqual([]);
    expect(document.querySelector<HTMLElement>('#filter-kind')!.hidden).toBe(true);
  });
});
