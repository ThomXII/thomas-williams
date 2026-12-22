# Informe técnico · modelos de pia3@3.0.0

Qué modelo hace cada tarea, con qué versión y en qué hardware se probó, cuántos tokens consume cada tarea y cuánto
cuesta, y por qué se eligieron. Las versiones salen del manifiesto activo
([`src/sistema/manifiestos/pia3-3.0.0.yaml`](src/sistema/manifiestos/pia3-3.0.0.yaml)) y de los Dockerfiles en
[`docker/`](docker/).

## 1. Modelos por tarea

| Tarea | Modelo | Dónde corre | ¿Decide algo? |
| --- | --- | --- | --- |
| Transcribir las notas de voz (recorridas y cierres) | Whisper `small` con faster-whisper, int8 | Local (agente) | No: entrega texto |
| Alerta de seguridad S1–S4, detección, reglas de aprobación, certificación | Ninguno: código determinista | Local | **Sí**, todo lo que decide está en código |
| Parte por voz: oraciones que las reglas no entendieron (`extraccion@1.0.0`) | Qwen2.5 1.5B Instruct | Local (Ollama) | No: propone filas que tienen que citar el texto |
| Parte por voz: respuestas del operador que las reglas no entendieron (`respuesta@1.0.0`) | Qwen2.5 1.5B Instruct | Local (Ollama) | No: devuelve operaciones sobre el borrador, que el operador confirma |
| Análisis de la orden: ordenar y explicar las causas candidatas (`analisis@1.0.0`) | Qwen2.5 1.5B Instruct | Local (Ollama) | No: desempata causas cercanas; tareas y repuestos los elige el código |
| RAG: embeddings de manuales, historial y consultas | jina-embeddings-v2-base-es | Local (mcp-datos) | No |
| Fotos: categoría, daño estructural y severidad (`vision@1.0.0`) | Llama 3.2 11B Vision Instruct | **Nube** (NVIDIA), por `enlace:3128` | No: un daño estructural manda la orden a una persona |

## 2. Modelos locales

| | STT | LLM | Embeddings |
| --- | --- | --- | --- |
| Nombre | Whisper `small` (conversión `Systran/faster-whisper-small`) | `qwen2.5:1.5b-instruct` (Qwen2.5-1.5B-Instruct) | `jinaai/jina-embeddings-v2-base-es` |
| Proveedor | OpenAI (modelo), Systran (conversión a CTranslate2) | Qwen, de Alibaba Cloud | Jina AI |
| Versión | `small` multilingüe; motor faster-whisper 1.1.1 (CTranslate2), `compute_type=int8` | Qwen2.5, etiqueta `1.5b-instruct` de Ollama (cuantización Q4_K_M, ~1 GB); servidor `ollama/ollama:0.5.7` | v2 base, bilingüe español-inglés; ONNX con fastembed |
| Parámetros | ~244 M | 1,54 B (1,31 B sin embeddings) | ~161 M (vectores de 768 dimensiones) |
| Licencia | MIT | Apache 2.0 | Apache 2.0 |
| Configuración | CPU, 2 hilos | `temperature=0`, salida JSON validada con Pydantic, `max_tokens=400` por respuesta | CPU |
| Límite en el compose | servicio `agente`: 1,75 CPU · 2,25 GB | servicio `llm`: 1,25 CPU · 3 GB | servicio `mcp-datos`: 0,5 CPU · 1,5 GB |

Los pesos se bajan cuando se construye la imagen y quedan dentro (`HF_HUB_OFFLINE=1`): en ejecución no se baja nada.
El CI comprueba que el STT y los embeddings cargan con `--network none`.

## 3. Modelo en la nube

| | Visión |
| --- | --- |
| Nombre | `meta/llama-3.2-11b-vision-instruct` |
| Proveedor | Meta (modelo), servido por NVIDIA en el API Catalog (NIM), endpoint OpenAI-compatible `integrate.api.nvidia.com/v1` |
| Versión | Llama 3.2 Vision Instruct, 11B (~10,6 B parámetros), publicado en septiembre de 2024 |
| Configuración | `temperature=0`, `max_tokens=300`; solo viaja la foto y el prompt `vision@1.0.0`, ningún otro dato de la planta |
| Referencia | <https://build.nvidia.com/meta/llama-3.2-11b-vision-instruct> |

Sin `NVIDIA_API_KEY` o sin enlace, las fotos quedan en cola y la orden que depende de ellas queda pendiente de una
persona. La alerta de seguridad y la detección no dependen de este modelo.

## 4. Hardware de las pruebas

Las pruebas unitarias, la evaluación (`evaluacion/evaluar.py`) y la medición de tokens se corrieron en la PC de
desarrollo:

| | |
| --- | --- |
| Tipo | Desktop (PC armada, placa ASUS) |
| CPU | AMD Ryzen 7 5700G, 8 núcleos / 16 hilos, 3,8 GHz |
| RAM | 24 GB DDR4 3200 MT/s |
| GPU | NVIDIA GeForce RTX 3070 (8 GB). **No se usa**: todos los modelos locales corren en CPU, como en la PC de planta |
| Sistema | Windows 11 Home, Docker Desktop (WSL 2); Python 3.14 para la evaluación, 3.11 en las imágenes |

La PC de planta que se modela es más chica: el `docker-compose.yml` limita los servicios de planta a **4 CPU y
7,75 GB en total**, dentro de los 8 GB que pide el enunciado. Las latencias del LLM y del STT dependen de esos límites,
no de la CPU de desarrollo.

Con esos límites, en el corrector oficial con Docker (22/12/2026, 7 escenarios) el STT tardó 4,6 s por nota (p50; p95
6,3 s, 82 notas) y la alerta de seguridad salió en 5,6 s. El LLM local no llegó a responder a tiempo en ninguna de sus 4
llamadas y el sistema siguió por reglas. Resultados en [docs/evaluacion.md](docs/evaluacion.md).

## 5. Consumo de tokens por tarea y costo

### Cómo se midió

```bash
python evaluacion/medir_tokens.py --planta-repo ../academia2026-tp --tokenizer tokenizer.json
```

El script corre los 7 escenarios oficiales (libre 48 h, 194 h de planta en total) y las 40 recorridas del operador
virtual con un LLM espía: registra cada llamada que el sistema haría al LLM local y cuenta los tokens de entrada con
el tokenizador oficial de Qwen2.5 y la plantilla de chat que aplica Ollama. El resultado está en
[`evaluacion/informes/tokens-pia3-3.0.0.json`](evaluacion/informes/tokens-pia3-3.0.0.json).

Límites de esta medición:

- **Los tokens de salida no se midieron**, porque hace falta correr el modelo. Se estiman tokenizando respuestas
  válidas típicas de cada esquema, y el tope es `max_tokens`.
- **En el análisis la suite no arma el contexto del context builder** (historial, manuales y stock por las tools).
  Por eso la entrada medida es la mínima. En producción, el mensaje de usuario se corta en 9.000 caracteres, unos
  3.300 tokens: el corpus oficial da 2,75 caracteres por token con este tokenizador.
- En operación, los valores reales quedan en la métrica `llm_tokens{proposito,sentido}` y en los spans `chat <modelo>`
  con `gen_ai.usage.input_tokens` y `gen_ai.usage.output_tokens` ([docs/observabilidad.md](docs/observabilidad.md)).

### Resultado

| Tarea | Llamadas en los 7 escenarios (194 h) | Entrada por llamada | Salida por llamada (estimada) | Tope por nota u orden |
| --- | ---: | --- | --- | --- |
| `extraccion` (parte) | 0 | — (prompt de sistema: 169) | — | 3 llamadas · 4.000 tokens por nota |
| `respuesta` (parte) | 14 (más 12 en las 40 recorridas del operador virtual) | 513–520 (sistema: 211) | 11 (confirma) a ~35 (corrige) | 3 llamadas · 4.000 tokens por nota |
| `analisis` (orden) | 3 (`tormenta-perfecta`, `fuga-sin-enlace`, `contratista`) | 402–472 sin contexto; hasta ~3.500 con contexto | ~135 (tope 400) | 2 llamadas · 6.000 tokens por orden |
| `vision` (fotos, nube) | 3 notas con foto (1 en `fuga-sin-enlace`, 2 en `ataque`) | prompt ~210 + la imagen: hasta 4 recortes de 560×560 px, ~1.600 tokens visuales cada uno | ~40 (tope 300) | 1 llamada por foto, con reintentos |
| STT, embeddings | — | No hay tokens facturables: son modelos locales | — | — |

El LLM local entra poco porque es un respaldo: las reglas resuelven casi todo el parte. `extraccion` no se llamó
nunca, y `respuesta` solo cuando una respuesta del operador no coincidió con las reglas. Los 7 escenarios suman
**~8.500 tokens de entrada**: 7.204 de `respuesta` y 1.288 de `analisis`.

### Proyección a un mes de operación

Con la frecuencia de los escenarios (≈1,7 llamadas de `respuesta` y ≈0,4 de `analisis` por día de planta):

| Tarea | Llamadas por mes | Tokens por mes (entrada + salida) | Costo |
| --- | ---: | ---: | --- |
| `respuesta` | ~52 | ~28.000 | USD 0 (local) |
| `analisis` | ~11 | ≤ 43.000 (con contexto completo) | USD 0 (local) |
| `vision` | ~11 fotos | ≤ 76.000 (contando todos los tokens visuales) | ≈ USD 0,03 de referencia; gratis con los créditos del API Catalog |

- **LLM local**: no hay costo por token. Lo que se paga es CPU y energía de la PC de planta, dentro del límite de
  1,25 CPU del servicio `llm`. Aun con un proveedor en la nube, ~70.000 tokens por mes cuestan centavos: el costo no
  es lo que define dónde corre.
- **Visión**: NVIDIA no publica un precio por token para el API Catalog. Las llamadas consumen créditos de prueba
  gratuitos, y para producción NVIDIA ofrece la licencia NVIDIA AI Enterprise o NIM autoalojado. Como referencia,
  el mismo modelo va de centavos a USD 2 por millón de tokens según el proveedor; la mediana que informa
  [Artificial Analysis](https://artificialanalysis.ai/models/llama-3-2-instruct-11b-vision/providers) es USD 0,34.
  Con el peor caso de ~6.900 tokens por foto, son **≤ USD 0,0024 por foto**.

## 6. Conclusión: por qué estos modelos

- **El código decide, el modelo explica.** La alerta de seguridad, las reglas de aprobación, los repuestos y la
  certificación son código determinista. Los modelos solo transcriben, interpretan lo que las reglas no entendieron
  y explican. Con eso alcanza un LLM chico: la orden es correcta aunque el modelo no responda, y ningún error del
  modelo aprueba una orden.
- **Lo crítico no puede depender del enlace.** La alerta tiene que salir en menos de 30 s con el enlace caído y
  después de un corte de luz. Por eso el STT es local, y `small` int8 entra en 2 hilos dentro del límite de CPU. El
  audio de los operarios no sale de la planta.
- **Qwen2.5 1.5B Instruct**: es chico y sigue un esquema JSON en español; la salida se valida con Pydantic y, si
  no valida, se le pide una vez que la corrija. Cuantizado ocupa ~1 GB y entra con holgura en 1,25 CPU y 3 GB. Un
  modelo de 7B dejaría poca memoria para el STT y PostgreSQL dentro de los 8 GB y sería varias veces más lento en CPU. Además no tiene costo por token, y tiene un presupuesto por nota que el sistema
  hace cumplir.
- **jina-embeddings-v2-base-es**: es bilingüe español-inglés, y los manuales y el historial están en español con
  términos técnicos en inglés. Corre en CPU con ONNX y funciona sin enlace. Combinado con BM25 mejora el retrieval
  oficial: hit@5 0,887 contra 0,845, con distractor@5 0 ([docs/rag.md](docs/rag.md)).
- **Llama 3.2 11B Vision en la nube** es la única excepción, porque un modelo de visión útil no corre en 4 CPU en un
  tiempo razonable. No es crítico: sin enlace o sin clave, la foto queda en cola y la orden queda pendiente de una
  persona, nunca aprobada de más. Es el único dato que sale de la planta, y el costo por foto es despreciable.
- **Versionado**: modelos y prompts están fijados en el manifiesto con un hash que va en cada log y en cada registro
  de auditoría. Volver a la combinación anterior es `MANIFIESTO=pia3-2.0.0`, sin tocar código
  ([docs/produccion.md](docs/produccion.md)).
