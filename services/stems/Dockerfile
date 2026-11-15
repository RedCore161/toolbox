FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# CPU wheels by default (much smaller image); docker-compose.gpu.yml switches to a CUDA index.
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir --index-url "$TORCH_INDEX_URL" torch==2.5.1 torchaudio==2.5.1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Bake the model weights into the image (~80 MB each; htdemucs_ft is four models, ~320 MB).
ARG DEMUCS_MODELS=htdemucs,htdemucs_6s
ENV TORCH_HOME=/models DEMUCS_MODELS=$DEMUCS_MODELS
RUN python -c "import os; from demucs.pretrained import get_model; [get_model(m) for m in os.environ['DEMUCS_MODELS'].split(',')]"

COPY app.py .
EXPOSE 8000
# One worker: models are loaded once and separations are serialised by a lock.
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
