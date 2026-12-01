# Backend for the English <-> Russian translator, packaged for a free
# Hugging Face Space (Docker SDK, "CPU basic": 2 vCPU / 16 GB RAM, no card).
#
# The backend code is cloned from GitHub at build time, so this file is the only
# thing that lives in the Space. After you push backend changes to GitHub, open
# the Space -> Settings -> "Factory rebuild" to pick them up.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

# Hugging Face Spaces run containers as uid 1000.
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    HF_HOME=/home/user/.cache/huggingface
WORKDIR /home/user/app

RUN git clone --depth 1 https://github.com/Thenuja23/Eng-To-Russia-Translator.git /home/user/src \
 && cp -r /home/user/src/backend/app ./app \
 && cp /home/user/src/backend/requirements.txt ./requirements.txt \
 && rm -rf /home/user/src

# CPU-only torch first (the default PyPI wheel drags in ~2 GB of CUDA libraries),
# then the repo's pinned requirements together with a matching ML set.
RUN pip install --user torch==2.4.1 --index-url https://download.pytorch.org/whl/cpu \
 && pip install --user -r requirements.txt \
      transformers==4.44.2 numpy==1.26.4 sentencepiece==0.2.0 sacremoses==0.1.1 \
 && (pip check || true)

# Fail the build loudly if the backend cannot be imported.
RUN python -c "import torch, transformers; print('torch', torch.__version__)" \
 && python -c "import app.main; print('backend imports OK')"

# Cache both Opus-MT models in the image so the first translation is not slow.
RUN python -c "from transformers import pipeline; pipeline('translation', model='Helsinki-NLP/opus-mt-en-ru'); pipeline('translation', model='Helsinki-NLP/opus-mt-ru-en'); print('models cached')" \
 || echo "Model preload skipped; models will download on the first request."

# Accounts live in SQLite. Free Spaces have no persistent disk, so accounts reset
# whenever the Space restarts or is rebuilt (see README).
RUN mkdir -p /home/user/data
ENV AUTH_DB_PATH=/home/user/data/auth.db \
    AUTH_COOKIE_SECURE=true \
    AUTH_PROTECT_FEATURES=true

EXPOSE 7860
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7860"]
