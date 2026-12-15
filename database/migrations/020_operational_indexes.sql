-- Índices operacionales compuestos, parciales, FK y espaciales para consultas calientes.
-- Todos usan IF NOT EXISTS para mantener idempotencia al reintentar migraciones.
CREATE INDEX IF NOT EXISTS telemetry_farm_observed ON telemetry(farm_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS telemetry_device_valid_gnss ON telemetry(device_id, observed_at DESC) WHERE gnss_valid;
CREATE INDEX IF NOT EXISTS mfa_factors_active_user ON mfa_factors(user_id) WHERE verified_at IS NOT NULL AND revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS notifications_pending_attempt ON notifications(status, next_attempt_at) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS notifications_event_lookup ON notifications(event_id);
CREATE INDEX IF NOT EXISTS notifications_schedule_lookup ON notifications(schedule_id);
CREATE INDEX IF NOT EXISTS auth_challenges_user_created ON auth_challenges(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS auth_challenges_session_lookup ON auth_challenges(session_token_hash) WHERE session_token_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS login_sessions_user_lookup ON login_sessions(user_id);
CREATE INDEX IF NOT EXISTS audit_log_session_lookup ON audit_log(session_token_hash) WHERE session_token_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS events_active_animal ON events(animal_id) WHERE condition = 'active';
CREATE INDEX IF NOT EXISTS event_actions_event_lookup ON event_actions(event_id);
CREATE INDEX IF NOT EXISTS health_treatments_event_lookup ON health_treatments(health_event_id);
CREATE INDEX IF NOT EXISTS animal_measurements_holding_time ON animal_measurements(animal_holding_id, measured_at DESC);
CREATE INDEX IF NOT EXISTS animal_reports_holding_time ON animal_reports(animal_holding_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS pasture_assignments_active_geofence ON pasture_assignments(geofence_id) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS gateways_position_gist ON gateways USING gist(position) WHERE position IS NOT NULL;
CREATE INDEX IF NOT EXISTS request_metrics_occurred ON request_metrics(occurred_at DESC);
