"""Cards with no meeting (QOR-5046): a person adds one from their agent (the plugin), and it
is listed on its creator's Carnet. Every member reads every Carnet (D148), and every
action a meeting's card takes, this one takes too.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tests import test_api_backend as backend_routes
from tests import test_api_person as person
from writer import lifecycle

board = person.board
as_person = person.as_person


def create(board, **body):
    return board["client"].post("/v1/cards", **as_person(json={"kind": "task", "title": "Write the release notes", **body}))


def created(board, **body):
    response = create(board, **body)
    assert response.status_code == 201, response.text
    return response.json()


def other_member(db):
    tag = uuid.uuid4().hex[:8]
    with db.connect("runtime") as backend:
        return str(backend.execute(
            "INSERT INTO bwat.members (email, display_name, activated_at) VALUES (%s, %s, now()) RETURNING id",
            [f"o-{tag}@example.com", f"O {tag}"]).fetchone()[0])


def test_a_person_adds_a_live_card_with_no_meeting_which_they_own_and_have_taken_on(db, board):
    card = created(board, note="Before Friday's release.", origin={"repo": "bwat-plugin", "branch": "feature/ABC-1-notes"})
    assert (card["kind"], card["title"], card["status"], card["display_id"][0]) == ("task", "Write the release notes", "open", "A")
    assert (card["meeting_id"], card["occurrence_id"], card["home_meeting_id"], card["meeting"]) == (None, None, None, None)
    assert (card["created_by_member_id"], card["owner_member_id"], card["owner_by"]) == (board["member"],) * 3
    assert card["accepted"] is True
    assert card["origin"] == {"repo": "bwat-plugin", "branch": "feature/ABC-1-notes"}
    assert "Before Friday&#x27;s release." in card["detail_html"]
    assert person.events(db, card["id"]) == [("card.create", "member", board["member"]),
                                             ("card.owner", "member", board["member"])]


@pytest.mark.parametrize("kind", ["decision", "question", "risk"])
def test_every_kind_can_be_added(board, kind):
    assert created(board, kind=kind)["kind"] == kind


def test_a_card_for_someone_else_is_theirs_to_take_on(db, board):
    other = other_member(db)
    card = created(board, owner_member_id=other)
    assert (card["owner_member_id"], card["owner_by"], card["accepted"]) == (other, board["member"], False)
    assert card["created_by_member_id"] == board["member"]


@pytest.mark.parametrize("body", [
    {"kind": "todo"}, {"kind": "note"}, {"kind": None}, {"title": ""}, {"title": "   "}, {"title": 7},
    {"owner_member_id": "not-a-uuid"}, {"owner_member_id": str(uuid.uuid4())},
    {"origin": "bwat-plugin"}, {"origin": {"repo": "a\nb"}}, {"origin": {"repo": 7}}, {"origin": {"path": "x"}},
    {"origin": {"repo": '"' * 200, "branch": '"' * 200}},
    {"title": "a\u0000b"}, {"note": "a\u0000b"},
])
def test_a_card_that_is_not_one_is_refused(board, body):
    assert create(board, **body).status_code == 400


def test_a_title_or_note_too_long_is_refused(board):
    assert create(board, title="t" * 301).json()["error"] == "too_long"
    assert create(board, note="n" * 2001).json()["error"] == "too_long"


def test_it_reads_alone_and_on_the_open_list_with_no_meeting_and_is_counted_under_none(board):
    card = created(board)
    alone = board["client"].get(f"/v1/cards/{card['id']}", **as_person()).json()
    assert (alone["id"], alone["meeting"]) == (card["id"], None)
    listed = board["client"].get("/v1/cards?status=open", **as_person()).json()["cards"]
    assert card["id"] in [c["id"] for c in listed]
    mine = board["client"].get("/v1/cards?status=open&owner=me", **as_person()).json()["cards"]
    assert card["id"] in [c["id"] for c in mine]
    counts = board["client"].get("/v1/cards/counts", **as_person()).json()["meetings"]
    assert None not in [m["meeting_id"] for m in counts]


def test_each_creator_has_a_carnet_of_the_cards_they_made_newest_first(db, board):
    first, second = created(board, title="First"), created(board, title="Second")
    other = other_member(db)
    created(board, title="For O", owner_member_id=other)
    boards = board["client"].get("/v1/carnets", **as_person()).json()["carnets"]
    mine = next(b for b in boards if b["member_id"] == board["member"])
    assert mine["label"].startswith("M ") and mine["cards"] >= 3
    assert other not in [b["member_id"] for b in boards]
    listed = board["client"].get(f"/v1/carnets/{board['member']}/cards", **as_person()).json()
    titles = [c["title"] for c in listed]
    assert titles.index("For O") < titles.index("Second") < titles.index("First")
    assert first["id"] in [c["id"] for c in listed] and second["id"] in [c["id"] for c in listed]


def test_a_removed_members_cards_stay_on_the_former_member_carnet(db, board):
    leaver = other_member(db)
    with db.connect("cards") as conn:
        card_id = str(conn.execute(
            """INSERT INTO cards.cards (kind, display_number, title, status, live_at, created_by_member_id)
               VALUES ('risk', nextval('cards.risk_numbers'), 'Left behind', 'open', now(), %s) RETURNING id""",
            [leaver]).fetchone()[0])
    # As the backend removes a member: its own login, which holds nothing on cards.
    with db.connect("runtime") as backend:
        backend.execute("DELETE FROM bwat.members WHERE id = %s", [leaver])
    boards = board["client"].get("/v1/carnets", **as_person()).json()["carnets"]
    assert {"member_id": None, "label": None} == {k: v for k, v in next(b for b in boards if b["member_id"] is None).items()
                                                  if k in ("member_id", "label")}
    former = board["client"].get("/v1/carnets/former/cards", **as_person()).json()
    assert card_id in [c["id"] for c in former]


def test_an_unknown_carnet_is_404(board):
    assert board["client"].get("/v1/carnets/nobody/cards", **as_person()).status_code == 404


def test_a_carnet_card_takes_every_person_action(db, board):
    card = created(board)
    client = board["client"]
    edited = client.patch(f"/v1/cards/{card['id']}", **as_person(json={"title": "Release notes", "note": "Draft in docs/",
                                                                         "revision": card["revision"]})).json()
    assert edited["title"] == "Release notes"
    other = other_member(db)
    owned = client.put(f"/v1/cards/{card['id']}/owner", **as_person(json={"owner_member_id": other,
                                                                           "revision": edited["revision"]}))
    assert owned.status_code == 200, owned.text
    archived = client.post(f"/v1/cards/{card['id']}/archive", **as_person(json={"revision": owned.json()["revision"],
                                                                                 "outcome": "done"}))
    assert archived.status_code == 200, archived.text
    with db.connect("cards") as conn:
        assert conn.execute("SELECT status, archived FROM cards.cards WHERE id = %s", [card["id"]]).fetchone() == ("done", True)


def test_a_carnet_keeps_its_own_drag_order_anyone_can_save(board):
    a, b = created(board, title="A"), created(board, title="B")
    client = board["client"]
    saved = client.put("/v1/orders", **as_person(json={"carnet_member_id": board["member"], "order": [a["id"], b["id"]],
                                                       "version": 0}))
    assert saved.json() == {"order": [a["id"], b["id"]], "version": 1}
    orders = client.get("/v1/orders", **as_person()).json()
    assert orders["carnets"][board["member"]] == {"order": [a["id"], b["id"]], "version": 1}
    assert orders["mine"] is None
    stale = client.put("/v1/orders", **as_person(json={"carnet_member_id": board["member"], "order": [], "version": 0}))
    assert stale.status_code == 409


def test_its_brief_says_whose_carnet_it_is_on(board):
    card = created(board)
    brief = board["client"].get(f"/v1/cards/{card['id']}/brief", **backend_routes.as_backend(board["member"])).json()
    assert f"Card {card['id']} on M " in brief["body"] and "Carnet" in brief["body"]
    assert "in meeting None" not in brief["body"]


def test_facts_name_it_with_no_meeting(board):
    card = created(board)
    facts = board["client"].post("/v1/cards/facts", **backend_routes.as_backend(board["member"],
                                 json={"card_ids": [card["id"]], "meeting_numbers": []})).json()
    assert [(f["id"], f["meeting_id"], f["meeting_number"]) for f in facts["cards"]] == [(card["id"], None, None)]


def test_it_expires_ten_days_after_it_was_made_when_nobody_acts_again(db, board):
    card = created(board)
    eleven_days_ago = datetime.now(UTC) - timedelta(days=11)
    with db.connect("owner") as owner:
        owner.execute("UPDATE cards.cards SET live_at = %s WHERE id = %s", [eleven_days_ago, card["id"]])
        owner.execute("UPDATE cards.card_events SET at = %s WHERE card_id = %s", [eleven_days_ago, card["id"]])
    with db.connect("cards") as conn:
        lifecycle.expire(conn)
        assert conn.execute("SELECT status FROM cards.cards WHERE id = %s", [card["id"]]).fetchone() == ("no_response",)


def test_the_writer_sees_it_but_never_takes_its_owner_from_a_meeting(db, board):
    from writer.window import board_digest
    card = created(board)
    with db.connect("cards") as conn:
        seen = next(c for c in board_digest(conn).values() if str(c["id"]) == card["id"])
    # claim_owner keeps an owner a person set (owner_set_by), and the card's creator set this one.
    assert (seen["meeting_id"], seen["owner_set_by"], seen["retired"]) == (None, "member", False)
