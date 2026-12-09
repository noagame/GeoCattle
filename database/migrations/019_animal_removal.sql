-- Venta y robo se suman a los motivos que sacan un bovino del rebaño activo. La fila y su historial se conservan.
ALTER TABLE animals
  DROP CONSTRAINT animals_status_check,
  ADD CONSTRAINT animals_status_check
    CHECK (status IN ('active', 'missing', 'dead', 'slaughtered', 'retired', 'sold', 'stolen'));
