FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# CPU wheels by default (much smaller image); docker-compose.gpu.yml switches to a CUDA index.
# chatterbox-tts 0.1.7 requires exactly torch 2.6.0.
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir --index-url "$TORCH_INDEX_URL" torch==2.6.0 torchaudio==2.6.0
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Bake the voice conversion weights (S3Gen decoder, tokenizer and speaker encoder, ~1 GB) into the image.
# At runtime the hub is offline: nothing is downloaded and no audio leaves the container.
ENV HF_HOME=/models
RUN python -c "from huggingface_hub import hf_hub_download as d; [d('ResembleAI/chatterbox', f) for f in ('s3gen.safetensors', 'conds.pt')]"
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
# Load once at build time: fails the build if anything still wants the network.
RUN python -c "from chatterbox.vc import ChatterboxVC; import perth; ChatterboxVC.from_pretrained('cpu'); perth.PerthImplicitWatermarker()"

COPY app.py .
EXPOSE 8000
# One worker: the model is loaded once and conversions are serialised by a lock.
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
