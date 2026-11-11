# LLM local para el parte por voz (respaldo de las reglas): Ollama con API compatible con OpenAI en :11434/v1.
# Los pesos se bajan en el build y quedan en la imagen: en ejecución vive en planta-lan y no baja nada.
FROM ollama/ollama:0.5.7

# Debe estar en la lista de modelos autorizados (src/sistema/llm/cliente.py).
ARG LLM_MODELO=qwen2.5:1.5b-instruct

ENV OLLAMA_HOST=0.0.0.0:11434 \
    OLLAMA_KEEP_ALIVE=-1 \
    OLLAMA_NUM_PARALLEL=1 \
    OLLAMA_MAX_LOADED_MODELS=1

RUN ollama serve > /tmp/ollama.log 2>&1 & \
    for i in $(seq 1 30); do ollama list > /dev/null 2>&1 && break; sleep 1; done; \
    ollama pull "${LLM_MODELO}"
