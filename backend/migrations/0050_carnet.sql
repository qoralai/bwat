ALTER TABLE cards.cards
  ALTER COLUMN meeting_id DROP NOT NULL,
  ADD COLUMN created_by_member_id uuid REFERENCES bwat.members (id) ON DELETE SET NULL,
  ADD COLUMN origin jsonb CHECK (origin IS NULL OR (jsonb_typeof(origin) = 'object' AND length(origin::text) <= 600));

CREATE INDEX cards_carnet ON cards.cards (created_by_member_id, created_at) WHERE meeting_id IS NULL;
CREATE INDEX cards_created_by ON cards.cards (created_by_member_id) WHERE created_by_member_id IS NOT NULL;

ALTER TABLE cards.card_events
  ALTER COLUMN meeting_id DROP NOT NULL,
  ADD FOREIGN KEY (card_id) REFERENCES cards.cards (id) ON DELETE CASCADE;
ALTER TABLE cards.card_links
  ALTER COLUMN meeting_id DROP NOT NULL,
  ADD FOREIGN KEY (from_card_id) REFERENCES cards.cards (id) ON DELETE CASCADE;
ALTER TABLE cards.card_checks
  ALTER COLUMN meeting_id DROP NOT NULL,
  ADD FOREIGN KEY (card_id) REFERENCES cards.cards (id) ON DELETE CASCADE;

ALTER TABLE cards.card_orders
  ADD COLUMN carnet_member_id uuid REFERENCES bwat.members (id) ON DELETE CASCADE,
  DROP CONSTRAINT card_orders_check,
  ADD CHECK (num_nonnulls(meeting_id, member_id, carnet_member_id) = 1);

CREATE UNIQUE INDEX card_orders_carnet ON cards.card_orders (carnet_member_id) WHERE carnet_member_id IS NOT NULL;
