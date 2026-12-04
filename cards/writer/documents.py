"""A document's carnet: a body of documentation read into cards on a board of its own.

A person imports a document (POST /v1/documents). It is split into passages here
(split_passages), stored with its carnet (cards.carnets, cards.carnet_passages), and read
by the writer in windows of passages (read_document_window), as a meeting is read in
windows of lines. Each card quotes the passages it came from: its evidence is the
passage's words (source 'doc', epoch 0, seq the passage's number, the speaker label its
heading), checked against the window as a meeting's quotes are.

The window comes with the passages just before it, to read but never to cite, and the
board the model sees is this carnet's cards alone: a document never links to, revises or
repeats a meeting's cards, and the meeting writer's digest leaves document cards out.

A document card is a draft while the carnet is read, the way a meeting's card is a draft
until its meeting ends; the window that reads the last passage marks the carnet done and
its drafts live, in the same transaction. The position (read_through) moves only with the
cards it produced, so a failed window writes nothing and is read again.
"""

import re
from pathlib import Path

import psycopg

from writer.lifecycle import CURRENT, ON_BOARD, event
from writer.model import ModelError
from writer.window import (
    DIGEST_MAX,
    GRANULARITY,
    KINDS,
    add_evidence,
    auto_apply,
    checked,
    digest_text,
    member_for,
    name_key,
    parse_cards,
)

RULES = Path(__file__).parent / "document_rules.md"
# A passage aims for PASSAGE_CHARS and never passes PASSAGE_MAX (the column's limit).
PASSAGE_CHARS = 1500
PASSAGE_MAX = 4000
HEADING_MAX = 200
# A window: at most this many passages, and this many characters of them.
WINDOW_PASSAGES = 40
WINDOW_CHARS = 24000
# The passages before a window, to read only.
CONTEXT_PASSAGES = 3
# The import's bounds: a document's text, and how many passages it may become.
DOCUMENT_MAX = 2_000_000
PASSAGES_MAX = 5000
# How many documents one member may have being read at once: each is read by a paid model.
READING_MAX = 3
# How the error of a document the writer gave up on starts (writer.loop); it is not being read.
STOPPED = "stopped after"

# Closing #s come off in code: matching them here too takes cubic time on a long run of spaces.
HEADING = re.compile(r"^(#{1,6})\s+(\S.*)$")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")

SCHEMA = """Return ONLY a JSON array. Each element:
  {"bucket":   "decided"|"do"|"ask"|"risk",
   "title":    a short headline, at most 60 characters (about 8-10 words), no hedging,
   "owner":    a name -- ONLY on "do" cards, and only when the document names the person
               for that work; omit otherwise,
   "auto":     ONLY on "do" cards, omit otherwise: {"confidence": 0-100,
               "action": "act"|"investigate"|"leave"}. How safely an AI agent in the
               owner's own coding session could carry this out without a person checking
               first. High only when the scope is small, done is plain from the card, and
               nothing is destructive or reaches outside the code,
   "detail":   HTML; your summary of the point, with what a reader needs to act on it.
               Never quote the document here,
   "evidence": the passages that hold it, 1 to 8 items, each {"seq": M, "quote": "..."}.
               Each passage starts [Heading @seq M]. A quote is an exact piece of ONE
               passage, copied as it appears; cite another passage as another item. A card
               whose quote is not in the window is thrown away,
   "answers":  ["Q7"] -- OPTIONAL. Only on a card that settles an open "ask" card listed
               on the board,
   "supersedes": ["D5"] -- OPTIONAL. Only when the document reverses a decision listed on
               the board.}
Ids in "answers"/"supersedes" must be ids from the board list above; never invent one.
Return [] if the window holds nothing that earns a card. Never invent a card."""


def split_passages(title, text):
    """The document as passages, in order: [{"heading", "text"}]. A Markdown heading starts
    a new passage and names the ones under it ("Setup > Keys"); paragraphs are joined up to
    PASSAGE_CHARS, and a paragraph longer than PASSAGE_MAX is cut at sentence ends, or at
    PASSAGE_MAX if a sentence is longer still. Blank text gives no passages."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    path, passages, paragraphs, block = [], [], [], []

    def heading():
        return (" > ".join(name for _, name in path) or title)[:HEADING_MAX]

    def flush():
        current, label = "", heading()
        for paragraph in paragraphs:
            for piece in pieces(paragraph):
                if current and len(current) + 2 + len(piece) > PASSAGE_CHARS:
                    passages.append({"heading": label, "text": current})
                    current = ""
                current = f"{current}\n\n{piece}" if current else piece
        if current:
            passages.append({"heading": label, "text": current})
        paragraphs.clear()

    def end_block():
        if block:
            paragraphs.append("\n".join(block).strip())
            block.clear()

    fenced = False
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        match = None if fenced else HEADING.match(line)
        if match:
            end_block()
            flush()
            depth, name = len(match.group(1)), match.group(2).rstrip()
            name = name.rstrip("#").rstrip() or name
            path[:] = [(d, n) for d, n in path if d < depth] + [(depth, name)]
        elif line.strip() or fenced:
            block.append(line.rstrip())
        else:
            end_block()
    end_block()
    flush()
    return passages


def split_files(files):
    """A set of documents (a folder's files, [{"path", "text"}], in order) as one carnet's
    passages: each file's split as split_passages splits one, its passages named under its
    path ("docs/setup.md > Keys")."""
    passages = []
    for f in files:
        for p in split_passages(f["path"], f["text"]):
            heading = p["heading"] if p["heading"] == f["path"] else f"{f['path']} > {p['heading']}"
            passages.append({"heading": heading[:HEADING_MAX], "text": p["text"]})
    return passages


def pieces(paragraph):
    """A paragraph in pieces of at most PASSAGE_MAX, cut at sentence ends where it can be."""
    if len(paragraph) <= PASSAGE_MAX:
        return [paragraph]
    out, current = [], ""
    for sentence in SENTENCE_END.split(paragraph):
        while len(sentence) > PASSAGE_MAX:
            if current:
                out.append(current)
                current = ""
            out.append(sentence[:PASSAGE_MAX])
            sentence = sentence[PASSAGE_MAX:]
        if current and len(current) + 1 + len(sentence) > PASSAGE_MAX:
            out.append(current)
            current = ""
        current = f"{current} {sentence}" if current else sentence
    if current:
        out.append(current)
    return out


def frames_of(passages):
    """Passages ({"seq", "heading", "text"}) as the writer's lines, so the meeting writer's
    quote check (window.checked) and quote rows (window.add_evidence) take them unchanged."""
    return [{"epoch": 0, "seq": p["seq"], "speaker": {"label": p["heading"], "member_id": None},
             "text": p["text"], "source": "doc"} for p in passages]


def window_of(passages, after):
    """The passages after `after` that one window reads: at least one, then up to
    WINDOW_PASSAGES and WINDOW_CHARS."""
    out, size = [], 0
    for p in passages:
        if p["seq"] <= after:
            continue
        if out and (len(out) >= WINDOW_PASSAGES or size + len(p["text"]) > WINDOW_CHARS):
            break
        out.append(p)
        size += len(p["text"])
    return out


def passage_lines(passages):
    return "\n\n".join(f"[{p['heading']} @seq {p['seq']}] {p['text']}" for p in passages)


def carnet_digest(conn, carnet_id):
    """{display_id: card} for this carnet's cards (none archived), oldest first, as
    window.board_digest has them for a meeting."""
    rows = conn.execute(
        f"""SELECT c.id, c.display_id, c.kind, c.title, c.version, c.status, NOT ({CURRENT}),
                   left(regexp_replace(c.detail_html, '<[^>]+>', ' ', 'g'), 2000)
              FROM cards.cards c WHERE c.carnet_id = %s AND NOT c.archived
             ORDER BY c.created_at, c.display_number""",
        [carnet_id],
    ).fetchall()
    cards = [{"id": r[0], "display_id": r[1], "kind": r[2], "title": r[3], "version": r[4],
              "retired": r[5] not in ON_BOARD or r[6], "draft": r[5] == "draft", "detail": r[7]}
             for r in rows]
    return {c["display_id"]: c for c in cards[-DIGEST_MAX:]}


def build_document_parts(title, passages, board, context=(), granularity="balanced"):
    """The prompt: the part that never changes (rules, card size, schema), and the window
    after the passages just before it, which are there to read and never to cite."""
    stable = "\n\n".join(
        [
            (
                "You keep a board for one document. Read the passages below and write cards for "
                "what the document records that a team must act on, rely on, answer or watch, "
                "following the rules."
            ),
            "## Rules\n" + RULES.read_text(encoding="utf-8"),
            *([GRANULARITY[granularity]] if granularity in GRANULARITY else []),
            "## Output\n" + SCHEMA,
        ]
    )
    sections = [f"## The document\n{title}",
                "## Already on the board (do not repeat these)\n" + digest_text(board)]
    if context:
        sections.append("## Earlier in the document (context only: already read; never cite these "
                        "passages or write a card from them alone)\n" + passage_lines(context))
    sections.append("## Passages (the new ones; cite only these)\n" + passage_lines(passages))
    return stable, "\n\n".join(sections)


def write_document_card(conn, carnet_id, created_by, card, frames, members, board):
    """The card, its quotes and its links; returns the links refused."""
    for item in card.get("evidence") or []:
        if isinstance(item, dict):
            item.setdefault("epoch", 0)
    evidence = checked(card.get("evidence"), frames)
    if card.get("bucket") not in KINDS or evidence is None or not isinstance(card.get("title"), str):
        raise ValueError("no checked quote")
    kind = KINDS[card["bucket"]]
    owner_name = ((card.get("owner") or "").strip() or None) if kind == "todo" else None
    owner = member_for(members, owner_name, evidence, frames) if owner_name else None
    confidence, action = auto_apply(card) if kind == "todo" else (None, None)
    detail = card.get("detail") if isinstance(card.get("detail"), str) else ""
    card_id = conn.execute(
        f"""INSERT INTO cards.cards (carnet_id, created_by_member_id, kind, display_number, title, detail_html,
                                     owner_member_id, owner_name, status, live_at, auto_apply_confidence, suggested_action)
            VALUES (%s, %s, %s, nextval('cards.{kind}_numbers'), %s, %s, %s, %s, 'draft', NULL, %s, %s) RETURNING id""",
        [carnet_id, created_by, kind, card["title"], detail, owner, owner_name, confidence, action],
    ).fetchone()[0]
    add_evidence(conn, card_id, None, evidence)
    event(conn, card_id, None, "card.create", "writer", after={"title": card["title"], "owner_name": owner_name})
    refused = []
    for link in ("answers", "supersedes"):
        for display_id in dict.fromkeys(card.get(link) or []):
            target = board.get(display_id) if isinstance(display_id, str) else None
            wanted = "question" if link == "answers" else "decision"
            if target is None or target["kind"] != wanted or target["retired"]:
                refused.append(f"{card['title'][:40]}: {link} {str(display_id)[:12]}")
                continue
            conn.execute("INSERT INTO cards.card_links (from_card_id, to_card_id, kind) VALUES (%s, %s, %s)",
                         [card_id, target["id"], link])
    return refused


def taking_turns(carnet_ids, last):
    """The documents being read, oldest first, in the order the writer tries them: the one
    after the document it read last comes first, so a long document takes turns with the
    ones imported after it instead of holding them up until it is done."""
    if last not in carnet_ids:
        return list(carnet_ids)
    after = carnet_ids.index(last) + 1
    return carnet_ids[after:] + carnet_ids[:after]


def record_error(dsn, carnet_id, error):
    """The carnet's last failure, for its listing; a window that lands clears it."""
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE cards.carnets SET error = %s WHERE id = %s AND state = 'reading'",
                     [error[:200], carnet_id])


def read_document_window(dsn, carnet_id, model, granularity="balanced", usage=None, replies=None):
    """Reads the carnet's next window: its cards, its new position and, after the last
    passage, the carnet done and its drafts live, in one transaction. A failed model call,
    reply or save writes nothing and records its error on the carnet. Returns what it did,
    or None when the carnet has nothing left to read.

    `replies` ({carnet_id: (position, reply)}, the caller's) holds a usable reply until its
    cards are saved, so a save that failed is tried again without paying for the call again."""
    usage = {} if usage is None else usage
    replies = {} if replies is None else replies
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            """SELECT title, created_by_member_id, read_through, passage_count FROM cards.carnets
                WHERE id = %s AND state = 'reading'""", [carnet_id]).fetchone()
        if row is None:
            return None
        title, created_by, after, count = row
        passages = [{"seq": s, "heading": h, "text": t} for s, h, t in conn.execute(
            """SELECT seq, heading, text FROM cards.carnet_passages
                WHERE carnet_id = %s AND seq > %s - %s ORDER BY seq LIMIT %s""",
            [carnet_id, after, CONTEXT_PASSAGES, CONTEXT_PASSAGES + WINDOW_PASSAGES])]
        board = carnet_digest(conn, carnet_id)
    window = window_of(passages, after)
    if not window:
        return None
    context = [p for p in passages if p["seq"] <= after]
    stable, volatile = build_document_parts(title, window, board, context, granularity)
    position, reply = replies.get(carnet_id, (None, None))
    try:
        if position != after:
            reply = model.complete(stable, volatile, usage)
        cards = parse_cards(reply)
    except (ModelError, ValueError) as err:
        record_error(dsn, carnet_id, str(err))
        return {"error": str(err), "usage": usage}
    replies[carnet_id] = (after, reply)
    try:
        result = save_window(dsn, carnet_id, created_by, cards, window, after, count, board)
    except psycopg.Error as err:
        # The error's class and constraint, never its message, which may quote the card.
        error = f"cards not saved: {type(err).__name__} {err.diag.constraint_name or ''}".rstrip()
        record_error(dsn, carnet_id, error)
        return {"error": error, "usage": usage}
    replies.pop(carnet_id, None)
    return {**result, "usage": usage}


def save_window(dsn, carnet_id, created_by, cards, window, after, count, board):
    """The window's cards and the carnet's new position, in one transaction."""
    frames = frames_of(window)
    last = window[-1]["seq"]
    refused, written = [], 0
    with psycopg.connect(dsn) as conn, conn.transaction():
        # Read again under the lock: another writer may have read this window meanwhile.
        moved = conn.execute("SELECT read_through FROM cards.carnets WHERE id = %s AND state = 'reading' FOR UPDATE",
                             [carnet_id]).fetchone()
        if moved is None or moved[0] != after:
            return {"error": "carnet moved"}
        members = {}
        for member_id, name in conn.execute("SELECT member_id, display_name FROM bwat.v_cards_members WHERE active"):
            members.setdefault(name_key(name), []).append(member_id)
        for card in cards:
            if card.get("op"):
                refused.append(f"{str(card.get('card_id') or '')[:40]}: no {str(card['op'])[:12]} on a document")
                continue
            try:
                with conn.transaction():
                    refused += write_document_card(conn, carnet_id, created_by, card, frames, members, board)
                    written += 1
            except (ValueError, KeyError, TypeError, AttributeError, psycopg.DataError, psycopg.errors.CheckViolation) as err:
                refused.append(f"{str(card.get('title') or '')[:40]}: {type(err).__name__}")
        done = last == count - 1
        conn.execute("UPDATE cards.carnets SET read_through = %s, error = NULL, state = %s WHERE id = %s",
                     [last, "done" if done else "reading", carnet_id])
        if done:
            conn.execute("""UPDATE cards.cards SET status = 'open', live_at = now()
                             WHERE carnet_id = %s AND status = 'draft'""", [carnet_id])
    return {"cards": written, "refused": refused, "done": done}


def reading_full(conn, member_id):
    """True when the member already has READING_MAX documents being read. Their imports take
    turns on a lock held to the end of the caller's transaction, so two at once count each other."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"document-import:{member_id}"])
    return conn.execute(
        """SELECT count(*) FROM cards.carnets
            WHERE created_by_member_id = %s AND state = 'reading' AND NOT starts_with(COALESCE(error, ''), %s)""",
        [member_id, STOPPED]).fetchone()[0] >= READING_MAX


def import_document(conn, member_id, title, text=None, files=None):
    """A new carnet for the document (`text`), or for a set of them (`files`, [{"path",
    "text"}]), with its passages, in the caller's transaction: its id and how many passages
    it holds. A ValueError when it has no text or too many passages."""
    passages = split_files(files) if files is not None else split_passages(title, text)
    if not passages:
        raise ValueError("empty")
    if len(passages) > PASSAGES_MAX:
        raise ValueError("too_long")
    carnet_id = conn.execute(
        "INSERT INTO cards.carnets (title, created_by_member_id, passage_count) VALUES (%s, %s, %s) RETURNING id",
        [title, member_id, len(passages)]).fetchone()[0]
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO cards.carnet_passages (carnet_id, seq, heading, text) VALUES (%s, %s, %s, %s)",
                        [(carnet_id, seq, p["heading"], p["text"]) for seq, p in enumerate(passages)])
    return carnet_id, len(passages)
