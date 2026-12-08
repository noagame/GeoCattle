-- Una invitación puede dar acceso a varios predios de la misma cuenta, además de farm_id.
ALTER TABLE invitations ADD COLUMN extra_farm_ids uuid[] NOT NULL DEFAULT '{}';
