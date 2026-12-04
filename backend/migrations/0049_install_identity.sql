
CREATE TABLE bwat.install_identity (
  id         boolean PRIMARY KEY DEFAULT true CHECK (id),
  install_id uuid NOT NULL DEFAULT gen_random_uuid()
);
INSERT INTO bwat.install_identity DEFAULT VALUES;

GRANT SELECT ON bwat.install_identity TO bwat_runtime;
