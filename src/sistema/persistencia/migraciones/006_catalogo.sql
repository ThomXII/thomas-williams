-- Repuestos, stock por almacén, lista de materiales por equipo y catálogo de tareas (Entrega 1 · tools).
-- Se cargan con `python -m sistema.ingesta` desde `datos/materiales.yaml` de la planta oficial. Las tools solo leen.
-- El stock es el de referencia del archivo; las reservas y consumos de las órdenes llegan en la Entrega 2.

CREATE TABLE IF NOT EXISTS almacenes (
    codigo           text PRIMARY KEY CHECK (codigo IN ('yacimiento', 'central')),
    descripcion      text NOT NULL,
    demora_dias_min  integer NOT NULL CHECK (demora_dias_min >= 0),
    demora_dias_max  integer NOT NULL CHECK (demora_dias_max >= demora_dias_min)
);

CREATE TABLE IF NOT EXISTS repuestos (
    codigo          text PRIMARY KEY,
    nombre          text NOT NULL,
    unidad          text NOT NULL,
    costo_usd       numeric(12, 2) NOT NULL CHECK (costo_usd >= 0),
    actualizado_en  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS stock_repuestos (
    codigo          text NOT NULL REFERENCES repuestos (codigo) ON DELETE CASCADE,
    almacen         text NOT NULL REFERENCES almacenes (codigo),
    cantidad        numeric(12, 2) NOT NULL CHECK (cantidad >= 0),
    fuente          text NOT NULL,
    actualizado_en  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (codigo, almacen)
);

CREATE TABLE IF NOT EXISTS lista_materiales (
    equipo  text NOT NULL,
    codigo  text NOT NULL REFERENCES repuestos (codigo) ON DELETE CASCADE,
    PRIMARY KEY (equipo, codigo)
);

-- Una fila por tarea y equipo (T-F-CAR lleva cartuchos distintos en F-201A y F-201B). Las tareas no estándar no
-- están atadas a un equipo: equipo = '*'.
CREATE TABLE IF NOT EXISTS tareas_catalogo (
    codigo     text NOT NULL,
    equipo     text NOT NULL,
    nombre     text NOT NULL,
    estandar   boolean NOT NULL,
    detiene    boolean NOT NULL,
    horas      numeric(6, 2) NOT NULL CHECK (horas > 0),
    ejecutor   text NOT NULL CHECK (ejecutor IN ('propio', 'contratista')),
    PRIMARY KEY (codigo, equipo)
);

CREATE TABLE IF NOT EXISTS tareas_repuestos (
    codigo    text NOT NULL,
    equipo    text NOT NULL,
    repuesto  text NOT NULL REFERENCES repuestos (codigo),
    cantidad  numeric(12, 2) NOT NULL CHECK (cantidad > 0),
    PRIMARY KEY (codigo, equipo, repuesto),
    FOREIGN KEY (codigo, equipo) REFERENCES tareas_catalogo (codigo, equipo) ON DELETE CASCADE
);
