"""A document's carnet: a person imports a body of documentation, and the writer reads it into
cards on a board of its own, each quoting the passage it came from (writer.documents).
"""

import json
import time
import uuid
from contextlib import nullcontext
from types import SimpleNamespace

import httpx

from tests import test_api_person as person
from tests.acceptance.test_commitment_becomes_card import model_replying
from writer import documents
from writer.documents import read_document_window, split_passages, window_of
from writer.model import ModelClient
from writer.window import board_digest

board = person.board
as_person = person.as_person

GUIDE = """# Release guide

The release runs from main. Postgres 16 is the database.

## Keys

TODO: rotate the signing key before the 1.0 release.

It is unclear whether the staging key is shared with production.
"""


def prompted(cards):
    """A model that replies with `cards` and keeps the prompts it was sent."""
    seen = []

    def handle(request):
        seen.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(cards)}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    http = httpx.Client(transport=httpx.MockTransport(handle), base_url="https://models.example.com/v1")
    return ModelClient(http=http, model="test-model", api_key="k-test"), seen


def imported(db, title="Release guide", text=GUIDE, member=None):
    with db.connect("cards") as conn, conn.transaction():
        carnet_id, _ = documents.import_document(conn, member, title, text)
    return str(carnet_id)


def rotate(seq=1, quote="rotate the signing key before the 1.0 release", **extra):
    return {"bucket": "do", "title": "Rotate the signing key", "detail": "<p>Before 1.0.</p>",
            "evidence": [{"seq": seq, "quote": quote}], **extra}


def carnet(db, carnet_id):
    with db.connect("cards") as conn:
        return conn.execute("SELECT state, read_through, error FROM cards.carnets WHERE id = %s", [carnet_id]).fetchone()


def card_rows(db, carnet_id):
    with db.connect("cards") as conn:
        return conn.execute(
            """SELECT c.kind, c.title, c.status, c.meeting_id, e.seq, e.speaker_label, e.text, e.source
                 FROM cards.cards c JOIN cards.evidence e ON e.card_id = c.id
                WHERE c.carnet_id = %s ORDER BY c.created_at""", [carnet_id]).fetchall()


# Splitting


def test_headings_start_passages_and_name_the_ones_under_them():
    passages = split_passages("Release guide", GUIDE)
    assert [p["heading"] for p in passages] == ["Release guide", "Release guide > Keys"]
    assert passages[0]["text"] == "The release runs from main. Postgres 16 is the database."
    assert passages[1]["text"].startswith("TODO: rotate the signing key")
    assert "staging key" in passages[1]["text"]


def test_text_before_any_heading_is_under_the_documents_title():
    assert split_passages("Notes", "Just a line.") == [{"heading": "Notes", "text": "Just a line."}]


def test_a_shallower_heading_ends_the_deeper_ones():
    text = "# A\n\n## B\n\none\n\n### C\n\ntwo\n\n## D\n\nthree"
    assert [p["heading"] for p in split_passages("t", text)] == ["A > B", "A > B > C", "A > D"]


def test_a_hash_inside_a_code_fence_is_not_a_heading():
    text = "# Run\n\n```\n# not a heading\nmake\n```"
    (passage,) = split_passages("t", text)
    assert passage["heading"] == "Run"
    assert "# not a heading" in passage["text"]


def test_a_headings_closing_hashes_are_not_in_its_name():
    assert [p["heading"] for p in split_passages("Guide", "# Keys ##  \n\na\n\n# #\n\nb")] == ["Keys", "#"]


def test_a_heading_with_a_long_run_of_spaces_is_split_quickly():
    started = time.monotonic()
    passages = split_passages("Guide", "# a" + " " * 20000 + "b\n\ntext")
    assert time.monotonic() - started < 1
    assert passages[0]["text"] == "text"


def test_paragraphs_join_up_to_the_target_and_a_long_one_is_cut_at_sentences():
    short = "\n\n".join(f"Paragraph {n} " + "x" * 600 for n in range(4))
    assert len(split_passages("t", short)) == 2
    long = " ".join(f"Sentence {n} " + "y" * 90 + "." for n in range(100))
    passages = split_passages("t", long)
    assert all(len(p["text"]) <= documents.PASSAGE_MAX for p in passages)
    assert all(p["text"].endswith(".") for p in passages)
    assert " ".join(p["text"] for p in passages) == long


def test_one_unbroken_run_longer_than_a_passage_is_cut_at_the_limit():
    passages = split_passages("t", "z" * (documents.PASSAGE_MAX * 2 + 5))
    assert [len(p["text"]) for p in passages] == [documents.PASSAGE_MAX, documents.PASSAGE_MAX, 5]


def test_blank_text_has_no_passages():
    assert split_passages("t", " \n\n \n") == []


def test_a_window_takes_at_least_one_passage_and_stops_at_its_bounds():
    passages = [{"seq": n, "heading": "h", "text": "w" * 1000} for n in range(60)]
    assert [p["seq"] for p in window_of(passages, -1)] == list(range(24))
    assert [p["seq"] for p in window_of(passages, 50)] == list(range(51, 60))
    huge = [{"seq": 0, "heading": "h", "text": "w" * 30000}, {"seq": 1, "heading": "h", "text": "w"}]
    assert [p["seq"] for p in window_of(huge, -1)] == [0]
    small = [{"seq": n, "heading": "h", "text": "w"} for n in range(50)]
    assert len(window_of(small, -1)) == documents.WINDOW_PASSAGES


# Reading


def test_a_document_is_read_into_cards_that_quote_its_passages_and_go_live_at_the_end(db):
    carnet_id = imported(db)
    result = read_document_window(db.url("cards"), carnet_id, model_replying([rotate()]))
    assert (result["cards"], result["refused"], result["done"]) == (1, [], True)
    assert card_rows(db, carnet_id) == [("todo", "Rotate the signing key", "open", None, 1, "Release guide > Keys",
                                         "rotate the signing key before the 1.0 release", "doc")]
    assert carnet(db, carnet_id) == ("done", 1, None)
    assert read_document_window(db.url("cards"), carnet_id, model_replying([rotate()])) is None


def test_cards_stay_drafts_until_the_last_window_is_read(db, monkeypatch):
    monkeypatch.setattr(documents, "WINDOW_PASSAGES", 1)
    carnet_id = imported(db)
    first = read_document_window(db.url("cards"), carnet_id, model_replying([{
        "bucket": "decided", "title": "Postgres 16 is the database",
        "evidence": [{"seq": 0, "quote": "Postgres 16 is the database"}]}]))
    assert first["done"] is False
    assert [r[2] for r in card_rows(db, carnet_id)] == ["draft"]
    assert carnet(db, carnet_id) == ("reading", 0, None)
    read_document_window(db.url("cards"), carnet_id, model_replying([rotate()]))
    assert [r[2] for r in card_rows(db, carnet_id)] == ["open", "open"]


def test_the_next_window_reads_the_passages_before_it_and_the_cards_already_on_the_board(db, monkeypatch):
    monkeypatch.setattr(documents, "WINDOW_PASSAGES", 1)
    carnet_id = imported(db)
    read_document_window(db.url("cards"), carnet_id, model_replying([{
        "bucket": "decided", "title": "Postgres 16 is the database",
        "evidence": [{"seq": 0, "quote": "Postgres 16 is the database"}]}]))
    model, seen = prompted([])
    read_document_window(db.url("cards"), carnet_id, model)
    (system, user), = [(m[0]["content"], m[1]["content"]) for m in seen]
    assert "Reading a document into cards" in system
    before, window = user.split("## Passages (the new ones; cite only these)")
    assert "[Release guide @seq 0] The release runs from main." in before.split("## Earlier in the document")[1]
    assert "[decided] Postgres 16 is the database" in before
    assert "(version 1)" in before
    assert "[Release guide > Keys @seq 1] TODO: rotate" in window
    assert "@seq 0" not in window


def test_a_card_quoting_a_passage_outside_the_window_or_words_not_in_it_is_refused(db, monkeypatch):
    monkeypatch.setattr(documents, "WINDOW_PASSAGES", 1)
    carnet_id = imported(db)
    result = read_document_window(db.url("cards"), carnet_id, model_replying([
        rotate(seq=1), {**rotate(seq=0, quote="Postgres 17"), "title": "Misquoted"}]))
    assert result["cards"] == 0
    assert len(result["refused"]) == 2
    assert card_rows(db, carnet_id) == []
    assert carnet(db, carnet_id)[1] == 0


def test_a_failed_model_call_writes_nothing_and_the_window_is_read_again(db):
    carnet_id = imported(db)
    result = read_document_window(db.url("cards"), carnet_id, model_replying([rotate()], finish="length"))
    assert "error" in result
    assert carnet(db, carnet_id)[:2] == ("reading", -1)
    assert carnet(db, carnet_id)[2].startswith("model stopped early")
    assert read_document_window(db.url("cards"), carnet_id, model_replying([rotate()]))["done"] is True
    assert carnet(db, carnet_id) == ("done", 1, None)


def test_cards_that_cannot_be_saved_say_why_and_are_saved_later_without_a_second_call(db):
    """The to-do numbers behind the cards that hold them, as on an install whose cards were copied in."""
    read_document_window(db.url("cards"), imported(db), model_replying([rotate()]))
    carnet_id = imported(db)
    model, seen = prompted([rotate()])
    replies = {}
    with db.connect("owner") as conn:
        newest = conn.execute("SELECT max(display_number) FROM cards.cards WHERE kind = 'todo'").fetchone()[0]
        conn.execute("SELECT setval('cards.todo_numbers', %s, false)", [newest])
    result = read_document_window(db.url("cards"), carnet_id, model, replies=replies)
    assert result["error"] == "cards not saved: UniqueViolation cards_kind_display_number_key"
    assert carnet(db, carnet_id) == ("reading", -1, result["error"])
    assert card_rows(db, carnet_id) == []
    # The failed save used up the number, so the next one is free.
    assert read_document_window(db.url("cards"), carnet_id, model, replies=replies)["done"] is True
    assert len(seen) == 1 and replies == {}
    assert carnet(db, carnet_id) == ("done", 1, None)


def test_a_document_cannot_revise_close_or_claim_a_card(db, board):
    carnet_id = imported(db)
    ops = [{"op": op, "card_id": "A1", "expected_version": 1} for op in ("revise", "close", "update")]
    result = read_document_window(db.url("cards"), carnet_id, model_replying([*ops, rotate()]))
    assert result["cards"] == 1
    assert len(result["refused"]) == 3


def test_a_named_owner_who_is_a_member_owns_the_card(db, board):
    with db.connect("runtime") as backend:
        name = backend.execute("SELECT display_name FROM bwat.members WHERE id = %s", [board["member"]]).fetchone()[0]
    carnet_id = imported(db, text=f"# Keys\n\nTODO: {name} will rotate the signing key before the 1.0 release.")
    read_document_window(db.url("cards"), carnet_id, model_replying([rotate(seq=0, owner=name)]))
    with db.connect("cards") as conn:
        owner, owner_name = conn.execute("SELECT owner_member_id::text, owner_name FROM cards.cards WHERE carnet_id = %s",
                                         [carnet_id]).fetchone()
    assert (owner, owner_name) == (board["member"], name)


def test_a_new_card_answers_a_question_on_the_same_document_only(db, board, monkeypatch):
    monkeypatch.setattr(documents, "WINDOW_PASSAGES", 1)
    text = "# Q\n\nIt is unclear whether the staging key is shared.\n\n# A\n\nThe staging key is not shared."
    carnet_id = imported(db, text=text)
    read_document_window(db.url("cards"), carnet_id, model_replying([{
        "bucket": "ask", "title": "Is the staging key shared?",
        "evidence": [{"seq": 0, "quote": "unclear whether the staging key is shared"}]}]))
    with db.connect("cards") as conn:
        (question,) = conn.execute("SELECT display_id FROM cards.cards WHERE carnet_id = %s", [carnet_id]).fetchone()
        (meeting_card,) = conn.execute("SELECT display_id FROM cards.cards WHERE id = %s", [board["card"]]).fetchone()
    result = read_document_window(db.url("cards"), carnet_id, model_replying([{
        "bucket": "decided", "title": "The staging key is not shared", "answers": [question, meeting_card],
        "evidence": [{"seq": 1, "quote": "The staging key is not shared"}]}]))
    assert result["cards"] == 1
    assert len(result["refused"]) == 1
    with db.connect("cards") as conn:
        assert conn.execute("""SELECT count(*) FROM cards.card_links l JOIN cards.cards c ON c.id = l.from_card_id
                                WHERE l.kind = 'answers' AND c.carnet_id = %s""", [carnet_id]).fetchone()[0] == 1


def test_a_meetings_writer_never_sees_a_documents_cards(db, board):
    carnet_id = imported(db)
    read_document_window(db.url("cards"), carnet_id, model_replying([rotate()]))
    with db.connect("cards") as conn:
        titles = {c["title"] for c in board_digest(conn).values()}
    assert "Ship it" in titles
    assert "Rotate the signing key" not in titles


# The API


def post(board, **body):
    return board["client"].post("/v1/documents", **as_person(json={"title": "Release guide", "text": GUIDE, **body}))


def test_a_person_imports_a_document_and_reads_its_board(db, board):
    response = post(board)
    assert response.status_code == 201, response.text
    created = response.json()
    assert (created["title"], created["state"], created["read_through"], created["passage_count"], created["cards"]) == \
        ("Release guide", "reading", -1, 2, 0)
    assert created["created_by_member_id"] == board["member"]
    read_document_window(db.url("cards"), created["id"], model_replying([rotate()]))
    listed = board["client"].get("/v1/documents", **as_person()).json()["documents"]
    mine = next(d for d in listed if d["id"] == created["id"])
    assert (mine["state"], mine["read_through"], mine["cards"]) == ("done", 1, 1)
    assert mine["cards_version"] != 0
    (card,) = board["client"].get(f"/v1/documents/{created['id']}/cards", **as_person()).json()
    assert (card["title"], card["status"], card["meeting_id"]) == ("Rotate the signing key", "open", None)
    assert (card["carnet_id"], card["carnet_title"]) == (created["id"], "Release guide")
    assert card["evidence"][0]["quote"] == "rotate the signing key before the 1.0 release"
    assert card["evidence"][0]["speaker"] == "Release guide > Keys"


def test_a_documents_cards_are_not_on_the_importers_own_carnet(db, board):
    created = post(board).json()
    read_document_window(db.url("cards"), created["id"], model_replying([rotate()]))
    carnets = board["client"].get("/v1/carnets", **as_person()).json()["carnets"]
    assert all(c["member_id"] != board["member"] for c in carnets)
    assert board["client"].get(f"/v1/carnets/{board['member']}/cards", **as_person()).json() == []


def test_a_documents_live_cards_are_in_the_open_list_and_its_drafts_are_not(db, board, monkeypatch):
    # A document's drafts are the writer's while it reads the document, as a live meeting's are,
    # but thousands of them would bury the open list: only its live cards (read in full, or acted
    # on) are listed, as any card is, with the document they come from.
    def open_list(query):
        response = board["client"].get(f"/v1/cards?{query}", **as_person())
        assert response.status_code == 200, response.text
        return response.json()

    mine = open_list("status=open&owner=me&limit=200")
    monkeypatch.setattr(documents, "WINDOW_PASSAGES", 1)
    carnet_id = imported(db, member=board["member"])
    for window, done in ((rotate(seq=0, quote="Postgres 16 is the database"), False), (rotate(), True)):
        assert read_document_window(db.url("cards"), carnet_id, model_replying([window]))["done"] is done
        with db.connect("cards") as conn:
            ids = [r[0] for r in conn.execute("SELECT id::text FROM cards.cards WHERE carnet_id = %s", [carnet_id])]
            conn.execute("UPDATE cards.cards SET owner_member_id = %s WHERE carnet_id = %s", [board["member"], carnet_id])
        assert ids
        listed = {c["id"]: c for c in open_list("status=open&owner=me&limit=200")["cards"]} | {
            c["id"]: c for c in open_list("status=open&limit=200")["cards"]}
        if not done:
            assert not set(listed) & set(ids)
            assert open_list("status=open&owner=me&limit=200")["total"] == mine["total"]
    assert set(ids) <= set(listed)
    assert open_list("status=open&owner=me&limit=200")["total"] == mine["total"] + len(ids)
    card = listed[ids[0]]
    assert (card["carnet_id"], card["carnet_title"], card["meeting"]) == (carnet_id, "Release guide", None)


def test_a_documents_card_a_person_acts_on_is_live_and_open_while_the_rest_are_drafts(db, board, monkeypatch):
    monkeypatch.setattr(documents, "WINDOW_PASSAGES", 1)
    carnet_id = imported(db, member=board["member"])
    read_document_window(db.url("cards"), carnet_id, model_replying([rotate(seq=0, quote="Postgres 16 is the database")]))
    (card,) = board["client"].get(f"/v1/documents/{carnet_id}/cards", **as_person()).json()
    assert card["status"] == "draft"
    owned = board["client"].put(f"/v1/cards/{card['id']}/owner",
                                **as_person(json={"owner_member_id": board["member"], "revision": card["revision"]}))
    assert owned.status_code == 200, owned.text
    assert owned.json()["status"] == "open"
    listed = board["client"].get("/v1/cards?status=open&owner=me&limit=200", **as_person()).json()["cards"]
    assert card["id"] in {c["id"] for c in listed}


def test_a_document_keeps_its_own_drag_order_anyone_can_save(db, board):
    carnet_id = post(board).json()["id"]
    read_document_window(db.url("cards"), carnet_id, model_replying([rotate(), rotate(seq=0, quote="Postgres 16 is the database", bucket="decided", title="Postgres 16 is the database")]))
    a, b = [c["id"] for c in board["client"].get(f"/v1/documents/{carnet_id}/cards", **as_person()).json()]
    client = board["client"]
    saved = client.put("/v1/orders", **as_person(json={"carnet_id": carnet_id, "order": [b, a], "version": 0}))
    assert saved.json() == {"order": [b, a], "version": 1}
    orders = client.get("/v1/orders", **as_person()).json()
    assert orders["documents"][carnet_id] == {"order": [b, a], "version": 1}
    # Listed as the document's only, whatever other boards' orders are saved.
    assert carnet_id not in orders["meetings"] and carnet_id not in orders["carnets"]
    assert client.put("/v1/orders", **as_person(json={"carnet_id": carnet_id, "order": [], "version": 0})).status_code == 409
    gone = client.put("/v1/orders", **as_person(json={"carnet_id": str(uuid.uuid4()), "order": [], "version": 0}))
    assert gone.status_code == 404
    both = client.put("/v1/orders", **as_person(json={"carnet_id": carnet_id, "mine": True, "order": [], "version": 1}))
    assert both.status_code == 400


def test_a_document_cards_brief_names_the_document(db, board):
    created = post(board).json()
    read_document_window(db.url("cards"), created["id"], model_replying([rotate()]))
    (card,) = board["client"].get(f"/v1/documents/{created['id']}/cards", **as_person()).json()
    from api.app import brief_text
    body = brief_text(card)["body"]
    assert f'Card {card["id"]} from the document "Release guide".' in body
    assert 'What the document says:\n- Release guide > Keys: "rotate the signing key' in body


def test_an_import_that_is_not_one_is_refused(board):
    for body in ({"title": ""}, {"title": 7}, {"text": 7}, {"text": None}, {"text": " \n "}, {"text": "a\u0000b"}):
        assert post(board, **body).status_code == 400, body
    assert post(board, title="t" * 201).json()["error"] == "too_long"


def test_a_member_has_three_documents_being_read_at_once(db, board):
    with db.connect("cards") as conn:
        conn.execute("UPDATE cards.carnets SET state = 'done'")
    ids = [post(board).json()["id"] for _ in range(3)]
    refused = post(board)
    assert (refused.status_code, refused.json()["error"]) == (429, "too_many_documents")
    # One read to its end, or one the writer gave up on, makes room.
    read_document_window(db.url("cards"), ids[0], model_replying([rotate()]))
    assert post(board).status_code == 201
    documents.record_error(db.url("cards"), ids[1], f"{documents.STOPPED} 5 failed reads: x")
    assert post(board).status_code == 201
    assert post(board).status_code == 429


def test_a_document_too_long_is_refused(board, monkeypatch):
    monkeypatch.setattr(documents, "DOCUMENT_MAX", 10)
    assert post(board, text="x" * 11).json()["error"] == "too_long"
    monkeypatch.setattr(documents, "PASSAGES_MAX", 1)
    monkeypatch.setattr(documents, "DOCUMENT_MAX", 10_000)
    assert post(board).json()["error"] == "too_long"


def test_an_import_needs_a_person_before_its_body_is_read(board):
    response = board["client"].post("/v1/documents", json={"title": "Release guide", "text": GUIDE})
    assert response.status_code == 401


def test_only_an_import_may_send_a_large_body(board):
    big = "word " * 10_000
    assert post(board, text=big).status_code == 201
    response = board["client"].post("/v1/cards", **as_person(json={"kind": "task", "title": "t", "note": big}))
    assert response.status_code == 413


def test_an_unknown_document_is_not_found(board):
    for key in (str(uuid.uuid4()), "nope"):
        assert board["client"].get(f"/v1/documents/{key}/cards", **as_person()).status_code == 404


def test_deleting_a_carnet_deletes_its_passages_cards_and_quotes(db):
    carnet_id = imported(db)
    read_document_window(db.url("cards"), carnet_id, model_replying([rotate()]))
    with db.connect("owner") as conn:
        conn.execute("DELETE FROM cards.carnets WHERE id = %s", [carnet_id])
        counts = conn.execute(
            """SELECT (SELECT count(*) FROM cards.carnet_passages WHERE carnet_id = %s),
                      (SELECT count(*) FROM cards.cards WHERE carnet_id = %s),
                      (SELECT count(*) FROM cards.evidence WHERE source = 'doc' AND meeting_id IS NULL
                          AND NOT EXISTS (SELECT 1 FROM cards.cards c WHERE c.id = card_id))""",
            [carnet_id, carnet_id]).fetchone()
    assert counts == (0, 0, 0)


# A folder of documents


FOLDER = [{"path": "polaris/README.md", "text": "# Polaris\n\nTODO: write the v2 migration guide."},
          {"path": "polaris/notes.txt", "text": "Open: who owns the proxy budget?"}]


def test_a_folder_is_one_carnet_and_each_passage_is_named_under_its_file():
    passages = documents.split_files(FOLDER)
    assert [p["heading"] for p in passages] == ["polaris/README.md > Polaris", "polaris/notes.txt"]


def test_a_person_imports_a_folder_as_one_documents_board(db, board):
    response = board["client"].post("/v1/documents", **as_person(json={"title": "Polaris v2", "files": FOLDER}))
    assert response.status_code == 201, response.text
    created = response.json()
    assert (created["title"], created["passage_count"]) == ("Polaris v2", 2)
    read_document_window(db.url("cards"), created["id"], model_replying([{
        "bucket": "ask", "title": "Who owns the proxy budget?",
        "evidence": [{"seq": 1, "quote": "who owns the proxy budget?"}]}]))
    (card,) = board["client"].get(f"/v1/documents/{created['id']}/cards", **as_person()).json()
    assert card["evidence"][0]["speaker"] == "polaris/notes.txt"


def test_a_folder_that_is_not_one_is_refused(board):
    for files in ([], "x", [{"path": "a"}], [{"path": "a\nb", "text": "t"}], [{"path": "", "text": "t"}],
                  [{"path": "a", "text": "t", "extra": 1}], [{"path": "a", "text": "a\u0000b"}]):
        response = board["client"].post("/v1/documents", **as_person(json={"title": "T", "files": files}))
        assert response.status_code == 400, files
    both = board["client"].post("/v1/documents", **as_person(json={"title": "T", "text": "x", "files": FOLDER}))
    assert both.status_code == 400


def test_a_folder_too_long_in_all_is_refused(board, monkeypatch):
    monkeypatch.setattr(documents, "DOCUMENT_MAX", 50)
    response = board["client"].post("/v1/documents", **as_person(json={"title": "T", "files": FOLDER}))
    assert response.json()["error"] == "too_long"


# Taking turns: one long document never holds up the next one imported


def test_the_writer_reads_the_document_after_the_one_it_read_last():
    assert documents.taking_turns(["a", "b", "c"], None) == ["a", "b", "c"]
    assert documents.taking_turns(["a", "b", "c"], "a") == ["b", "c", "a"]
    assert documents.taking_turns(["a", "b", "c"], "c") == ["a", "b", "c"]
    assert documents.taking_turns(["a", "b"], "gone") == ["a", "b"]
    assert documents.taking_turns([], "a") == []


def test_a_long_document_takes_turns_with_one_imported_after_it(db, monkeypatch):
    from tests.test_writer_loop import CREDENTIAL, Fakes
    from writer import loop as writer_loop
    imported(db, title="Long guide")
    imported(db, title="Short note")
    tried = []

    def window(dsn, carnet_id, model, granularity="balanced", usage=None, replies=None):
        tried.append(carnet_id)
        return {"cards": 0, "refused": [], "done": False}

    monkeypatch.setattr(writer_loop, "read_document_window", window)
    fakes = Fakes([])
    backend = httpx.Client(transport=httpx.MockTransport(fakes.backend), base_url="http://backend.test",
                           headers={"Authorization": f"Bearer {CREDENTIAL}"})
    loop = writer_loop.WriterLoop(db.url("cards"), None, backend, httpx.MockTransport(fakes.model))
    for _ in range(3):
        loop._documents()
    # Oldest first, one window a call; the next call reads the next document, not the first again.
    assert len(tried) == 3 and tried[0] != tried[1]


def failing_loop(db, monkeypatch, usage):
    """A writer whose every window fails, its model call answered when `usage` is given; returns
    the loop, its clock, its settings and when each window was tried."""
    from writer import loop as writer_loop
    clock, settings, tried = [0], [SimpleNamespace(granularity="balanced")], []

    def window(dsn, carnet_id, model, granularity, spent, replies):
        tried.append(clock[0])
        spent.update(usage)
        return {"error": "model stopped early (length)"}

    monkeypatch.setattr(writer_loop, "read_document_window", window)
    monkeypatch.setattr(writer_loop, "model_http", lambda *_: nullcontext())
    monkeypatch.setattr(writer_loop, "writer_model", lambda *_, **__: None)
    loop = writer_loop.WriterLoop(db.url("cards"), None, None, clock=lambda: clock[0])
    monkeypatch.setattr(loop, "_read_settings", lambda: settings[0])
    return loop, clock, settings, tried


def only_reading(db, carnet_id):
    with db.connect("cards") as conn:
        conn.execute("UPDATE cards.carnets SET state = 'done' WHERE id <> %s", [carnet_id])


def run(loop, clock, seconds):
    for _ in range(0, seconds, 60):
        loop._documents()
        clock[0] += 60


def test_a_window_that_keeps_wasting_paid_calls_stops_until_the_settings_change(db, monkeypatch):
    carnet_id = imported(db)
    only_reading(db, carnet_id)
    loop, clock, settings, tried = failing_loop(db, monkeypatch, {"in": 1})
    run(loop, clock, 86400)
    assert tried == [0, 60, 180, 420, 900]
    assert carnet(db, carnet_id)[2] == "stopped after 5 failed reads: model stopped early (length)"
    settings[0] = SimpleNamespace(granularity="balanced")
    run(loop, clock, 60)
    assert len(tried) == 6


def test_a_window_whose_call_was_never_answered_is_tried_again_at_most_hourly(db, monkeypatch):
    carnet_id = imported(db)
    only_reading(db, carnet_id)
    loop, clock, _, tried = failing_loop(db, monkeypatch, {})
    run(loop, clock, 86400)
    assert len(tried) > 20
    assert tried[-1] - tried[-2] == 3600


def test_a_failure_before_the_model_is_called_replaces_the_documents_old_error(db, monkeypatch):
    carnet_id = imported(db)
    only_reading(db, carnet_id)
    documents.record_error(db.url("cards"), carnet_id, "model call failed: HTTPStatusError 401")
    loop, _, _, _ = failing_loop(db, monkeypatch, {})

    def down():
        raise httpx.ConnectError("no backend")

    monkeypatch.setattr(loop, "_read_settings", down)
    loop._documents()
    assert carnet(db, carnet_id)[2] == "ConnectError"
