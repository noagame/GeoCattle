-- La web espejo encola la aceptación de una invitación. Quien la acepta todavía puede no tener cuenta.
ALTER TABLE mirror_outbox
  ALTER COLUMN actor_id DROP NOT NULL,
  DROP CONSTRAINT mirror_outbox_kind_check,
  ADD CONSTRAINT mirror_outbox_kind_check
    CHECK (kind IN ('admin_order', 'remote_change', 'draft_revision', 'support_request', 'enrolment')),
  ADD CONSTRAINT mirror_outbox_actor_check CHECK ((kind = 'enrolment') = (actor_id IS NULL));

ALTER TABLE mirror_inbox_results
  ALTER COLUMN actor_id DROP NOT NULL,
  DROP CONSTRAINT mirror_inbox_results_kind_check,
  ADD CONSTRAINT mirror_inbox_results_kind_check
    CHECK (kind IN ('admin_order', 'remote_change', 'draft_revision', 'support_request', 'enrolment')),
  ADD CONSTRAINT mirror_inbox_results_actor_check CHECK ((kind = 'enrolment') = (actor_id IS NULL));
