FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends gnupg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

# Key ring (private key protected by VAULT_PASSPHRASE) lives in the vault-gnupg volume.
ENV GNUPGHOME=/data/gnupg
EXPOSE 8000
# One worker: gpg calls run in a thread pool; several processes would race on first-start key generation.
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
