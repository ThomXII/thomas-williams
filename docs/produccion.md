# Paso a producción (entrega final, 5.5)

Plan para poner `pia3@3.0.0` en la PC de planta de la PIA-3, con qué se mide que anda (SLO) y cómo se vuelve atrás
pieza por pieza. Una sola planta y una sola PC: no hay tráfico para repartir entre versiones, así que el canary es
**por turno**, no por porcentaje.

## Qué se versiona

| Pieza | Versión | Dónde |
| --- | --- | --- |
| Código e imágenes | `3.0.0` (`pyproject.toml`), tag de git `v3.0.0`, imágenes `sistema-pia3-<servicio>:3.0.0` | este repo |
| Prompts y modelos | manifiesto `pia3@3.0.0` + hash de 12 caracteres (manifiesto y textos de los prompts) | `src/sistema/manifiestos/`, `src/sistema/prompts/<nombre>@x.y.z.md` |
| Esquema de la base | migraciones numeradas, **solo aditivas** (`CREATE ... IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`) | `src/sistema/persistencia/migraciones/` |
| Contrato y datos de la planta | commit fijado de `academia2026-tp` | `pyproject.toml`, CI |

Cada log, span y registro de auditoría lleva `pia3@3.0.0+<hash>`: siempre se sabe qué versión tomó cada decisión. Al
arrancar, el agente valida el manifiesto (modelos en las listas autorizadas, prompts existentes) y registra
`version.desvio` si la configuración en ejecución difiere de él.

## Gate antes de salir

1. **CI verde** (`.github/workflows/ci.yml`): ruff, pruebas unitarias, integración con PostgreSQL 16 + pgvector y la
   **evaluación reducida** contra `evaluacion/umbrales.yaml`. Un cambio de prompt, modelo o umbral que baje una
   métrica rompe el PR.
2. **Evaluación completa** (a mano o `workflow_dispatch` con `completa=true`): los 7 escenarios con la rúbrica
   oficial (libre 48 h), partes, seguridad, retrieval híbrido, historial y cierres. Su informe queda en
   `evaluacion/informes/pia3-x.y.z.md` y se commitea con la versión. Sin eliminatorias y nota ≥ 90.
3. **Corrector oficial en Docker** (`correccion/corregir.py` del repo de la planta) sobre el commit candidato, con el
   STT y el LLM reales.

## Etapas

| Etapa | Dónde | Duración | Criterio para seguir |
| --- | --- | --- | --- |
| 0. Offline | CI + evaluación completa + corrector oficial | — | gate verde, sin eliminatorias |
| 1. Sombra | PC de planta, contra el simulador oficial y las 102 notas grabadas, **sin publicar a la tablet** (broker de prueba) | 1 turno | mismas órdenes y alertas que la versión en producción; p95 de alerta < 30 s con el STT real en la PC |
| 2. Canary | PC de planta, en producción, **un turno con el planificador avisado** | 1 turno (12 h) | SLO cumplido, 0 aprobaciones indebidas, 0 alertas perdidas, ninguna orden duplicada, sin `version.desvio` |
| 3. Total | PC de planta | — | 7 días de SLO; se cierra la versión anterior |

Durante el canary el planificador revisa toda orden en la Central (también las `Aprobada`): si alguna no tendría que
haberse aprobado, se vuelve atrás (abajo) y se agrega el caso a la suite.

## SLO

| Indicador | Objetivo | Cómo se mide |
| --- | --- | --- |
| **Alerta de seguridad** (nota con S1–S4 → aviso en la tablet y `AlertaSeguridad`) | **p95 < 30 s** y ≥ 99 % de las alertas en < 30 s | `seguridad.alerta.demora_real_s` en la auditoría; `python -m sistema.observabilidad slo --horas 24` (sale con código 1 si no se cumple) |
| Alertas perdidas | 0 | toda nota `insegura` en `seguridad.evaluar` tiene su `seguridad.alerta` (mismo correlation ID) |
| Latido | sin huecos > 90 s | `sistema/estado` en el registro de la planta |
| Orden visible en la Central con el enlace arriba | p95 < 60 s desde el evento | spans `flujo.*` + `central.sincronizar` |
| Outbox después de una caída del enlace | vacío < 5 min después de que vuelve | `pendientes_sincronizar` del latido, `outbox_subidos` |
| Aprobación indebida | 0 | auditoría `orden.reglas` vs `orden.decision`; escenario `ataque` en cada CI |

Presupuesto de error: con 99 % a tiempo, en un mes de ~60 alertas una sola tarde ya lo consume. Si se agota, se
congela todo cambio que no sea de confiabilidad.

La alerta no depende de la red ni del LLM: STT local + reglas. Lo que puede romper el SLO es la CPU (el STT compite
con el LLM y los embeddings). Por eso el agente tiene 1,75 CPU reservadas, la seguridad corre antes que cualquier
otra cosa de la nota y la métrica `stt_duracion_s` se mira aparte.

## Rollback por pieza

Del más chico al más grande. Cada uno se puede hacer solo, sin tocar los demás.

| Qué falla | Rollback | Efecto | Tiempo |
| --- | --- | --- | --- |
| El LLM del análisis (lento, saca causas raras) | `ANALISIS_LLM=false` y reiniciar `agente` | el diagnóstico y las reglas siguen en código; se pierde la explicación del modelo | < 1 min |
| El modelo de visión o el enlace a NVIDIA | sacar `NVIDIA_API_KEY` | las fotos quedan sin analizar → las órdenes con fotos de una condición insegura quedan **pendientes** (revisión humana), nunca aprobadas de más | < 1 min |
| Prompts o modelos de la versión nueva | `MANIFIESTO=pia3-2.0.0` y reiniciar `agente` (y `LLM_MODELO` si cambió el modelo) | vuelve la combinación anterior sin reconstruir imágenes; la auditoría lo muestra en `version` | < 2 min |
| El código | `VERSION=2.0.0 docker compose up -d` (las imágenes llevan la versión en el tag; ver checklist) | la base queda como está: las migraciones son aditivas y la 2.0.0 ignora las tablas nuevas | < 5 min con imágenes, ~15 min con build |
| Una orden mal decidida | el planificador la rechaza en la Central; el supervisor no la ejecuta | queda en la auditoría con quién y por qué | inmediato |

Lo que **no** se vuelve atrás: la auditoría (solo agregado) y las órdenes ya publicadas a la planta (se corrigen
con una decisión nueva, que también queda auditada).

## Checklist de salida

- [ ] CI verde en el commit del tag; informe de la evaluación completa commiteado.
- [ ] Corrector oficial sin eliminatorias.
- [ ] Manifiesto nuevo con su hash; el anterior sigue en `manifiestos/` (rollback).
- [ ] Imágenes de la versión anterior construidas y guardadas con su tag: `git checkout v2.0.0 && VERSION=2.0.0 docker compose build`
  (una sola vez; después el rollback no necesita build ni internet).
- [ ] `.env` de la planta sin credenciales en el repo; `CENTRAL_TOKEN` puesto (largo) y, fuera de la red de la clase,
  `CENTRAL_BIND=127.0.0.1` (docs/seguridad.md).
- [ ] Jobs `seguridad` e `imagenes` del CI en verde (bandit, pip-audit, secretos, imágenes sin root).
- [ ] Si la Central ya tenía datos de una versión que corría como root, pasar el volumen al usuario `app` una vez:
  `docker compose run --rm --user root central chown -R 10001:10001 /datos`.
- [ ] `slo` programado (cron) con aviso si sale con código 1.
- [ ] Planificador, supervisor e inspector avisados del canary y de cómo rechazar una orden.
- [ ] Copia de la base antes de migrar (`pg_dump`), aunque las migraciones sean aditivas.
