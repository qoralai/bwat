ALTER TABLE cards.card_orders
  ADD COLUMN carnet_id uuid REFERENCES cards.carnets (id) ON DELETE CASCADE,
  DROP CONSTRAINT card_orders_check,
  ADD CHECK (num_nonnulls(meeting_id, member_id, carnet_member_id, carnet_id) = 1);

CREATE UNIQUE INDEX card_orders_document ON cards.card_orders (carnet_id) WHERE carnet_id IS NOT NULL;
