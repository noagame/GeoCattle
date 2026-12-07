-- Períodos en que el servidor espejo recibió datos del PC, con la hora del servidor. Solo servidor.
CREATE TABLE mirror_connections (
  source text NOT NULL,
  started_at timestamptz NOT NULL,
  last_received_at timestamptz NOT NULL,
  PRIMARY KEY (source, started_at),
  CHECK (last_received_at >= started_at)
);

-- El proceso de réplica usa un search_path vacío: los nombres van calificados.
CREATE FUNCTION record_mirror_connection() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  received timestamptz := clock_timestamp();
BEGIN
  -- 60 s es el mismo plazo con que la API da por desconectado al campo (mirror_api.FIELD_TIMEOUT).
  UPDATE public.mirror_connections SET last_received_at = greatest(last_received_at, received)
  WHERE source = NEW.source AND last_received_at > received - interval '60 seconds'
    AND started_at = (SELECT max(started_at) FROM public.mirror_connections WHERE source = NEW.source);
  IF NOT FOUND THEN
    INSERT INTO public.mirror_connections(source, started_at, last_received_at)
    VALUES (NEW.source, received, received) ON CONFLICT DO NOTHING;
  END IF;
  RETURN NULL;
END $$;

CREATE TRIGGER mirror_heartbeat_connection AFTER INSERT OR UPDATE ON mirror_heartbeat
  FOR EACH ROW EXECUTE FUNCTION record_mirror_connection();
-- Solo se ejecuta al aplicar la réplica: el PC escribe el pulso sin registrar períodos.
ALTER TABLE mirror_heartbeat ENABLE REPLICA TRIGGER mirror_heartbeat_connection;
