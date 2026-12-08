# SenseVoiceSmall served through an OpenAI-compatible HTTP API.
#
# CPU-only image: FunASR's SenseVoiceSmall is non-autoregressive and fast
# enough for interactive dictation on a laptop CPU.  Build from this directory:
#
#   docker compose up -d --build
#
FROM python:3.11-slim

# Build-time mirrors; override for other regions, e.g.
#   docker compose build --build-arg DEBIAN_MIRROR=deb.debian.org \
#                        --build-arg PIP_INDEX_URL=https://pypi.org/simple
ARG DEBIAN_MIRROR=mirrors.aliyun.com
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    MODELSCOPE_CACHE=/models \
    SENSEVOICE_DEVICE=cpu \
    SENSEVOICE_THREADS=8 \
    OMP_NUM_THREADS=8

RUN sed -i "s|deb.debian.org|${DEBIAN_MIRROR}|g" \
        /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        libsndfile1 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# CPU wheels keep the image free of the CUDA stack.  Dependencies resolve from
# the PyTorch index as well, so this works as a single command.  The NJU mirror
# is much faster from mainland China; override with
# --build-arg TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu.
ARG TORCH_INDEX_URL=https://mirrors.nju.edu.cn/pytorch/whl/cpu
RUN pip install --no-cache-dir \
        torch \
        torchaudio \
        --index-url "${TORCH_INDEX_URL}"

# The NJU mirror is fast from mainland China. Override with
# --build-arg FUNASR_PIP_INDEX_URL=https://pypi.org/simple if needed.
ARG FUNASR_PIP_INDEX_URL=https://mirrors.nju.edu.cn/pypi/web/simple
RUN PIP_INDEX_URL="${FUNASR_PIP_INDEX_URL}" \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=5 \
    pip install --no-cache-dir \
        "funasr>=1.2.0" \
        "modelscope>=1.20.0" \
        "fastapi>=0.115" \
        "uvicorn[standard]>=0.30" \
        "python-multipart>=0.0.9"

# Freeze the resolved model paths into the image.  Starting the container then
# needs no network access, and server.py does not depend on ModelScope's cache
# layout.
RUN python - <<'PY'
import json
from modelscope import snapshot_download

models = [
    "iic/SenseVoiceSmall",
    "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch",
]
paths = {model_id: snapshot_download(model_id, cache_dir="/models") for model_id in models}
with open("/models/model_paths.json", "w", encoding="utf-8") as handle:
    json.dump(paths, handle)
print(paths)
PY

WORKDIR /app
COPY server.py /app/server.py

RUN useradd --create-home --uid 10001 app \
    && chown -R app:app /models /app
USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
