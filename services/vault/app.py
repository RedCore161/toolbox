"""OpenPGP encryption for snippets. The private key never leaves this container."""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import gnupg
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

GNUPGHOME = Path(os.environ.get("GNUPGHOME", "/data/gnupg"))
PASSPHRASE = os.environ.get("VAULT_PASSPHRASE", "")
KEY_ALGO = os.environ.get("VAULT_KEY_ALGO", "rsa4096")
KEY_NAME = "Toolbox Snippets"
KEY_EMAIL = "snippets@toolbox.local"

KEY_PARAMS = {
    "rsa4096": {"key_type": "RSA", "key_length": 4096, "subkey_type": "RSA", "subkey_length": 4096},
    "ed25519": {"key_type": "EDDSA", "key_curve": "ed25519", "subkey_type": "ECDH", "subkey_curve": "cv25519"},
}

# AES-256 everywhere, no compression (secrets don't compress anyway, and compressing them leaks length
# patterns). The s2k settings only affect passphrase-encrypted exports: SHA-512, maximum iteration count.
GPG_CONF = """\
personal-cipher-preferences AES256
personal-digest-preferences SHA512
personal-compress-preferences Uncompressed
cipher-algo AES256
digest-algo SHA512
compress-algo none
s2k-cipher-algo AES256
s2k-digest-algo SHA512
s2k-mode 3
s2k-count 65011712
no-symkey-cache
no-emit-version
no-comments
"""

state: dict = {"gpg": None, "fingerprint": None}
pool = ThreadPoolExecutor(max_workers=8)


def setup() -> None:
    if len(PASSPHRASE) < 12:
        raise RuntimeError("VAULT_PASSPHRASE must be set to at least 12 characters")
    if KEY_ALGO not in KEY_PARAMS:
        raise RuntimeError(f"VAULT_KEY_ALGO must be one of {list(KEY_PARAMS)}")
    GNUPGHOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    (GNUPGHOME / "gpg.conf").write_text(GPG_CONF)
    gpg = gnupg.GPG(gnupghome=str(GNUPGHOME))
    gpg.encoding = "utf-8"

    keys = gpg.list_keys(secret=True, keys=KEY_EMAIL)
    if not keys:
        print(f"generating {KEY_ALGO} key pair (first start)", flush=True)
        params = gpg.gen_key_input(
            name_real=KEY_NAME, name_email=KEY_EMAIL, expire_date=0, passphrase=PASSPHRASE,
            key_usage="sign", subkey_usage="encrypt", **KEY_PARAMS[KEY_ALGO],
        )
        result = gpg.gen_key(params)
        if not result.fingerprint:
            raise RuntimeError(f"key generation failed: {result.stderr}")
        keys = gpg.list_keys(secret=True, keys=KEY_EMAIL)

    fingerprint = keys[0]["fingerprint"]
    # Fail at startup, not on the first read, if the passphrase doesn't unlock the existing key.
    probe = gpg.encrypt("probe", [fingerprint], always_trust=True, armor=True)
    if not gpg.decrypt(str(probe), passphrase=PASSPHRASE).ok:
        raise RuntimeError("VAULT_PASSPHRASE does not unlock the existing key")
    state.update(gpg=gpg, fingerprint=fingerprint)
    print(f"vault ready, key {fingerprint}", flush=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    setup()
    yield


app = FastAPI(title="toolbox-vault", lifespan=lifespan)


class EncryptRequest(BaseModel):
    items: list[str] = Field(max_length=10_000)
    # Set: symmetric AES-256 with this passphrase (exports). Unset: to the vault key.
    passphrase: str | None = None


class DecryptRequest(BaseModel):
    items: list[str] = Field(max_length=10_000)
    passphrase: str | None = None


def _encrypt(text: str, passphrase: str | None) -> str:
    gpg = state["gpg"]
    if passphrase:
        result = gpg.encrypt(text, None, symmetric="AES256", passphrase=passphrase, armor=True)
    else:
        result = gpg.encrypt(text, [state["fingerprint"]], always_trust=True, armor=True)
    if not result.ok:
        raise RuntimeError(result.status or "encryption failed")
    return str(result)


def _decrypt(message: str, passphrase: str | None) -> str | None:
    result = state["gpg"].decrypt(message, passphrase=passphrase or PASSPHRASE)
    return result.data.decode("utf-8") if result.ok else None


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "fingerprint": state["fingerprint"], "algorithm": KEY_ALGO}


@app.post("/encrypt")
def encrypt(req: EncryptRequest) -> dict:
    try:
        return {"items": list(pool.map(lambda t: _encrypt(t, req.passphrase), req.items)),
                "fingerprint": None if req.passphrase else state["fingerprint"]}
    except RuntimeError as exc:
        raise HTTPException(500, str(exc)) from exc


@app.post("/decrypt")
def decrypt(req: DecryptRequest) -> dict:
    """Failed items come back as null so one bad message doesn't hide the rest."""
    items = list(pool.map(lambda m: _decrypt(m, req.passphrase), req.items))
    if req.passphrase and any(i is None for i in items):
        raise HTTPException(400, "wrong passphrase or damaged data")
    return {"items": items}
