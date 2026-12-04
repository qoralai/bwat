
CREATE TABLE cards.carnets (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  title                text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
  created_by_member_id uuid REFERENCES bwat.members (id) ON DELETE SET NULL,
  created_at           timestamptz NOT NULL DEFAULT now(),
  state                text NOT NULL DEFAULT 'reading' CHECK (state IN ('reading', 'done')),
  read_through         integer NOT NULL DEFAULT -1 CHECK (read_through >= -1),
  passage_count        integer NOT NULL CHECK (passage_count BETWEEN 1 AND 5000),
  error                text CHECK (length(error) <= 200),
  CHECK (read_through < passage_count)
);

CREATE INDEX carnets_reading ON cards.carnets (created_at) WHERE state = 'reading';
CREATE INDEX carnets_created_by ON cards.carnets (created_by_member_id) WHERE created_by_member_id IS NOT NULL;

CREATE TABLE cards.carnet_passages (
  carnet_id uuid NOT NULL REFERENCES cards.carnets (id) ON DELETE CASCADE,
  seq       integer NOT NULL CHECK (seq >= 0),
  heading   text NOT NULL CHECK (length(heading) BETWEEN 1 AND 200),
  text      text NOT NULL CHECK (length(text) BETWEEN 1 AND 4000),
  PRIMARY KEY (carnet_id, seq)
);

ALTER TABLE cards.cards
  ADD COLUMN carnet_id uuid REFERENCES cards.carnets (id) ON DELETE CASCADE,
  ADD CHECK (carnet_id IS NULL OR meeting_id IS NULL);

CREATE INDEX cards_document_carnet ON cards.cards (carnet_id, created_at) WHERE carnet_id IS NOT NULL;

ALTER TABLE cards.evidence
  ALTER COLUMN meeting_id DROP NOT NULL,
  ADD FOREIGN KEY (card_id) REFERENCES cards.cards (id) ON DELETE CASCADE,
  DROP CONSTRAINT evidence_source_check,
  ADD CONSTRAINT evidence_source_check CHECK (source IN ('asr', 'chat', 'doc'));

GRANT SELECT, INSERT ON cards.carnets, cards.carnet_passages TO bwat_cards;
GRANT UPDATE (state, read_through, error) ON cards.carnets TO bwat_cards;
