-- Detección en planta (Entrega 1 · módulo B): episodios de anomalía sostenida de los sensores.
-- Un episodio escalado queda abierto hasta que el sensor vuelve a lo normal; después de un reinicio se retoma y no se
-- publica otro evento por la misma anomalía.
CREATE TABLE IF NOT EXISTS anomalias_sensor (
    evento_id   text PRIMARY KEY,                 -- EV-S-{tag}-{variable}-{sentido}-{inicio}
    tag         text NOT NULL,
    variable    text NOT NULL,
    sentido     text NOT NULL CHECK (sentido IN ('alta', 'baja')),
    inicio      timestamptz NOT NULL,             -- reloj de la planta
    ultimo      timestamptz NOT NULL,
    muestras    integer NOT NULL,
    extremo     double precision NOT NULL,
    fin         timestamptz,                      -- NULL mientras siga fuera de límite
    creado_en   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS anomalias_sensor_abiertas_idx ON anomalias_sensor (tag, variable) WHERE fin IS NULL;
CREATE INDEX IF NOT EXISTS eventos_equipo_idx ON eventos (equipo, ts DESC);
