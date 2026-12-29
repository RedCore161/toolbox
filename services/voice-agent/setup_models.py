"""Downloads the voice conversion code and weights (about 1.6 GB) into the data directory, once.

Everything is pinned to a commit and checked against a SHA-256. Seed-VC is GPL-3.0, so its code is
fetched here instead of being copied into this repository.
"""
from __future__ import annotations

import hashlib
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from voiceagent.config import load_config

SEED_VC = "https://raw.githubusercontent.com/Plachtaa/seed-vc/51383efd921027683c89e5348211d93ff12ac2a8"
HF = "https://huggingface.co"
XLSR = f"{HF}/facebook/wav2vec2-xls-r-300m/resolve/1a640f32ac3e39899438a2931f9924c02f080a54"

# (url, path below the model directory, sha256)
FILES = [
    (f"{SEED_VC}/LICENSE", "seed-vc/LICENSE",
     "8b1ba204bb69a0ade2bfcf65ef294a920f6bb361b317dba43c7ef29d96332b9b"),
    (f"{SEED_VC}/configs/presets/config_dit_mel_seed_uvit_xlsr_tiny.yml", "seed-vc/config.yml",
     "5ba8e708770bc8637708600dbb6c26ccd2ff081c270ae9bb90fb3ea4bed2e6e6"),
    (f"{SEED_VC}/configs/hifigan.yml", "seed-vc/hifigan.yml",
     "c92c1ab95901f93c531d569e81bde5d0c8a44249c8b7751ace9534ddec25e44a"),
    (f"{SEED_VC}/modules/audio.py", "seed-vc/modules/audio.py",
     "74d065258b7a4ea94fea8469e95710664eda79ef968a49fed63942fe8f738dde"),
    (f"{SEED_VC}/modules/commons.py", "seed-vc/modules/commons.py",
     "09d1cf334fc7cc9fa62773a184bc2125093241c25a8c1fcb45cbb90f57d8cf2c"),
    (f"{SEED_VC}/modules/diffusion_transformer.py", "seed-vc/modules/diffusion_transformer.py",
     "9c4cefca4240aed9a4dd38919b2b925f5df1f3e21afadb77ca5b3c00b5dcc90f"),
    (f"{SEED_VC}/modules/encodec.py", "seed-vc/modules/encodec.py",
     "83dc7d439fa150e8cc8ca1bb071b98ca91109b7fbb08a322ad34d8f4c3efd3dc"),
    (f"{SEED_VC}/modules/flow_matching.py", "seed-vc/modules/flow_matching.py",
     "a41641065ed7905117778d3093e1ab2915885e10e326cb5d328bfb965712c5c5"),
    (f"{SEED_VC}/modules/length_regulator.py", "seed-vc/modules/length_regulator.py",
     "7b27440e9b25ea6b77b88910cf45e358e8e76b264acc9108e68ccebbd1bb5dfb"),
    (f"{SEED_VC}/modules/wavenet.py", "seed-vc/modules/wavenet.py",
     "465b201d20c95b93ccaa8f9966042a9f071d5a45362732f4326d13278e80c2ed"),
    (f"{SEED_VC}/modules/campplus/DTDNN.py", "seed-vc/modules/campplus/DTDNN.py",
     "a29c0629ba070f33137d37b6ab048b0315fc2595136aaf6d2f785835eda7f884"),
    (f"{SEED_VC}/modules/campplus/layers.py", "seed-vc/modules/campplus/layers.py",
     "b9d9ba3c7224a08c5af6190ffbff815d715e6317601e328d19b116e12055167a"),
    (f"{SEED_VC}/modules/hifigan/f0_predictor.py", "seed-vc/modules/hifigan/f0_predictor.py",
     "e137abd569ee49103bc32b7341f12dbbedcfb80f90ae0df2c11e47b3b7ec57be"),
    (f"{SEED_VC}/modules/hifigan/generator.py", "seed-vc/modules/hifigan/generator.py",
     "a5b3891b570afaf2ad221810c54940374c1cbc6c85804b7f662f7e81b3016de8"),
    (f"{SEED_VC}/campplus_cn_common.bin", "campplus.bin",
     "3388cf5fd3493c9ac9c69851d8e7a8badcfb4f3dc631020c4961371646d5ada8"),
    (f"{HF}/Plachta/Seed-VC/resolve/257283f9f41585055e8f858fba4fd044e5caed6e/DiT_uvit_tat_xlsr_ema.pth",
     "seed-vc.pth", "c853ea578b409f625f961bcb15d5cff1f8ef9a75f3209ec21d9b7c73ab422e88"),
    (f"{HF}/FunAudioLLM/CosyVoice-300M/resolve/24c40509c3c5ea6fe06b5f8790ff99e3714a6bee/hift.pt",
     "hift.pt", "91e679b6ca1eff71187ffb4f3ab0444935594cdcc20a9bd12afad111ef8d6012"),
    (f"{XLSR}/config.json", "xls-r-300m/config.json",
     "0bffa0d0e98153e883b828d86491f3c6062cb563dc9d7a9cfd1790da30c286ac"),
    (f"{XLSR}/pytorch_model.bin", "xls-r-300m/pytorch_model.bin",
     "d5e490574712ad0a6736923b9ed11d4cd51c78609c36205f704fc4e87b11d2e0"),
]


def missing(model_dir: Path) -> list[tuple[str, str, str]]:
    return [f for f in FILES if not (model_dir / f[1]).is_file()]


def fetch(url: str, path: Path, sha256: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=60) as response, open(part, "wb") as out:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != sha256:
        part.unlink()
        raise RuntimeError(f"checksum mismatch for {url}")
    part.replace(path)  # only complete, verified files get their final name
    print(f"  {path.name}", flush=True)


def main() -> int:
    model_dir = load_config().model_dir
    todo = missing(model_dir)
    if not todo:
        return 0
    print(f"Downloading {len(todo)} model files to {model_dir} (about 1.6 GB) ...", flush=True)
    with ThreadPoolExecutor(4) as pool:
        for job in [pool.submit(fetch, url, model_dir / name, sha) for url, name, sha in todo]:
            job.result()
    return 0


if __name__ == "__main__":
    sys.exit(main())
