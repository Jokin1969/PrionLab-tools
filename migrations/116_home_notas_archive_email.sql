-- Notas de Inicio: archive a note (taken off the board, recoverable) and
-- remember when it was sent by email to its recipients. Same mechanics as
-- the CIBERINFEC notes board.
ALTER TABLE home_nota ADD COLUMN IF NOT EXISTS archivada_en  TIMESTAMPTZ;
ALTER TABLE home_nota ADD COLUMN IF NOT EXISTS archivada_por UUID;
ALTER TABLE home_nota ADD COLUMN IF NOT EXISTS enviada_en    TIMESTAMPTZ;
ALTER TABLE home_nota ADD COLUMN IF NOT EXISTS enviada_n     INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_home_nota_archivada ON home_nota (id_tablon) WHERE archivada_en IS NOT NULL;
