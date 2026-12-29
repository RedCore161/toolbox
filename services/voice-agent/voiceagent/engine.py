"""Neural voice conversion with Seed-VC (zero-shot, real-time "uvit-tat-xlsr-tiny" model), block by block.

What is said and how (timing, pauses, intonation) comes from the microphone, the voice from a short
reference recording. `Converter` holds the models and is stateless; a `Session` holds one audio stream.

All stream positions are counted in units of 20 ms, the frame rate of the content encoder.
"""
from __future__ import annotations

import os
import sys
import threading
import types
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
import torchaudio

UNITS = 50  # per second
SR_IN = 16_000
SR_OUT = 22_050
U_IN = SR_IN // UNITS  # 320 samples
U_OUT = SR_OUT // UNITS  # 441 samples
ENCODER_EXTRA = 80  # the encoder's 400-sample window needs this much more than one unit for the last frame
REFERENCE_S = 10.0

MEL = dict(n_fft=1024, win_size=1024, hop_size=256, num_mels=80, sampling_rate=SR_OUT, fmin=0, fmax=8000,
           center=False)


@dataclass(frozen=True)
class Timing:
    """Block layout in units. Latency is about block + right + fade + search, plus inference and devices."""

    block: int = 8
    right: int = 2  # future context
    fade: int = 2  # crossfade between blocks
    search: int = 1  # how far the crossfade may slide to line up the waveforms
    encoder_left: int = 125  # past context of the content encoder
    decoder_left: int = 25  # past context of the decoder

    @property
    def lookahead(self) -> int:
        return self.right + self.fade + self.search

    @property
    def ring(self) -> int:
        return self.encoder_left + self.block + self.lookahead

    @property
    def algorithmic_ms(self) -> int:
        return (self.block + self.lookahead) * 1000 // UNITS


@dataclass
class Target:
    """A target voice, prepared from its reference recording."""

    condition: torch.Tensor
    mel: torch.Tensor
    style: torch.Tensor


class Converter:
    def __init__(self, model_dir: Path, device: str = "cuda", steps: int = 4, cfg: float = 0.7) -> None:
        self.device = torch.device(device)
        self.steps, self.cfg = steps, cfg
        self.lock = threading.Lock()  # one inference at a time: live stream and test recordings share the GPU
        self._load(Path(model_dir))

    def _load(self, root: Path) -> None:
        import yaml
        from silero_vad import load_silero_vad
        from transformers import Wav2Vec2Model

        os.environ["TQDM_DISABLE"] = "1"  # Seed-VC draws a progress bar per inference
        # Seed-VC's length regulator imports a quantizer from descript-audio-codec that this model never
        # uses; an empty stand-in saves that package and its ~40 dependencies.
        if "dac" not in sys.modules:
            for name in ("dac", "dac.nn", "dac.nn.quantize"):
                sys.modules[name] = types.ModuleType(name)
            sys.modules["dac.nn.quantize"].VectorQuantize = None
        code = str(root / "seed-vc")
        if code not in sys.path:
            sys.path.insert(0, code)
        import modules.flow_matching as flow_matching
        from modules.audio import mel_spectrogram
        from modules.campplus.DTDNN import CAMPPlus
        from modules.commons import build_model, recursive_munch
        from modules.hifigan.f0_predictor import ConvRNNF0Predictor
        from modules.hifigan.generator import HiFTGenerator

        flow_matching.tqdm = lambda it, *a, **k: it

        config = yaml.safe_load((root / "seed-vc" / "config.yml").read_text(encoding="utf-8"))
        params = recursive_munch(config["model_params"])
        params.dit_type = "DiT"
        model = build_model(params, stage="DiT")
        # weights_only: checkpoints are pickles, never let them run code.
        weights = torch.load(root / "seed-vc.pth", map_location="cpu", weights_only=True)["net"]
        for key in ("cfm", "length_regulator"):
            state = {k.removeprefix("module."): v for k, v in weights[key].items()}
            own = model[key].state_dict()
            missing = [k for k in own if k not in state and "input_pos" not in k and "freqs" not in k]
            if missing:
                raise RuntimeError(f"Seed-VC checkpoint does not match the code, missing {missing[:3]}")
            model[key].load_state_dict({k: v for k, v in state.items() if k in own and v.shape == own[k].shape},
                                       strict=False)
        self.cfm = model.cfm.eval().to(self.device)
        self.regulator = model.length_regulator.eval().to(self.device)
        self.cfm.estimator.setup_caches(max_batch_size=1, max_seq_length=8192)

        self.speaker = CAMPPlus(feat_dim=80, embedding_size=192)
        self.speaker.load_state_dict(torch.load(root / "campplus.bin", map_location="cpu", weights_only=True))
        self.speaker = self.speaker.eval().to(self.device)

        hift = yaml.safe_load((root / "seed-vc" / "hifigan.yml").read_text(encoding="utf-8"))
        self.vocoder = HiFTGenerator(**hift["hift"], f0_predictor=ConvRNNF0Predictor(**hift["f0_predictor"]))
        self.vocoder.load_state_dict(torch.load(root / "hift.pt", map_location="cpu", weights_only=True))
        self.vocoder = self.vocoder.eval().to(self.device)

        encoder = Wav2Vec2Model.from_pretrained(root / "xls-r-300m")
        encoder.encoder.layers = encoder.encoder.layers[: config["model_params"]["speech_tokenizer"]["output_layer"]]
        self.encoder = encoder.eval().to(self.device)
        if self.device.type == "cuda":
            self.encoder.half()
        self._mel = lambda x: mel_spectrogram(x, **MEL)
        self._new_vad = load_silero_vad
        self.warm_up()

    def warm_up(self) -> None:
        """The first inferences are slow (CUDA kernels, allocator): run them before audio depends on them."""
        rng = np.random.default_rng(0)
        target = self.target(rng.normal(0, 0.05, SR_OUT * 4).astype(np.float32))
        timing = Timing()
        ring = torch.from_numpy(rng.normal(0, 0.05, timing.ring * U_IN + ENCODER_EXTRA).astype(np.float32))
        for _ in range(3):
            self.infer(ring.to(self.device), target, timing)

    def _content(self, wave16: torch.Tensor) -> torch.Tensor:
        x = (wave16 - wave16.mean()) / torch.sqrt(wave16.var() + 1e-7)
        return self.encoder(x[None].to(self.encoder.dtype)).last_hidden_state.float()

    def speech_seconds(self, wave16: np.ndarray) -> float:
        gate = SpeechGate(self._new_vad())
        units = wave16[: len(wave16) // U_IN * U_IN].reshape(-1, U_IN)
        return sum(gate.push(unit) > 0.5 for unit in units) / UNITS

    @torch.inference_mode()
    def target(self, wave22: np.ndarray) -> Target:
        """Prepare a voice from up to REFERENCE_S seconds of mono speech at SR_OUT."""
        ref = torch.from_numpy(np.asarray(wave22[: int(REFERENCE_S * SR_OUT)], dtype=np.float32)).to(self.device)
        with self.lock:
            ref16 = torchaudio.functional.resample(ref, SR_OUT, SR_IN)
            fbank = torchaudio.compliance.kaldi.fbank(ref16[None], num_mel_bins=80, dither=0, sample_frequency=SR_IN)
            style = self.speaker((fbank - fbank.mean(0, keepdim=True))[None])
            mel = self._mel(ref[None])
            condition = self.regulator(self._content(ref16), ylens=torch.tensor([mel.size(2)], device=self.device),
                                       n_quantizers=3, f0=None)[0]
        return Target(condition, mel, style)

    @torch.inference_mode()
    def infer(self, ring16: torch.Tensor, target: Target, timing: Timing) -> torch.Tensor:
        """Convert the end of the ring; returns fade + search + block units, `right` units before the ring's end."""
        with self.lock:
            content = self._content(ring16)[:, timing.encoder_left - timing.decoder_left:]
            units = timing.decoder_left + timing.block + timing.lookahead
            frames = round(units * U_OUT / MEL["hop_size"])
            condition = self.regulator(content, ylens=torch.tensor([frames], device=self.device),
                                       n_quantizers=3, f0=None)[0]
            condition = torch.cat([target.condition, condition], dim=1)
            mel = self.cfm.inference(condition, torch.tensor([condition.size(1)], device=self.device),
                                     target.mel, target.style, None, n_timesteps=self.steps,
                                     inference_cfg_rate=self.cfg)
            wave = self.vocoder(mel[:, :, target.mel.size(-1):]).squeeze()
            tail = timing.right * U_OUT
            out = wave[-(timing.fade + timing.search + timing.block) * U_OUT - tail: -tail]
            if self.device.type == "cuda":
                torch.cuda.synchronize()
        return out


class SpeechGate:
    """Tells speech from noise and silence (Silero VAD), so that pauses stay silent instead of turning into babble."""

    WINDOW = 512

    def __init__(self, vad) -> None:
        self.vad = vad
        self.vad.reset_states()
        self.pending = np.zeros(0, dtype=np.float32)
        self.prob = 0.0

    @torch.inference_mode()
    def push(self, unit16: np.ndarray) -> float:
        self.pending = np.concatenate([self.pending, unit16])
        while len(self.pending) >= self.WINDOW:
            self.prob = float(self.vad(torch.from_numpy(self.pending[: self.WINDOW].copy()), SR_IN))
            self.pending = self.pending[self.WINDOW:]
        return self.prob


class Session:
    """One continuous stream: feed blocks of 16 kHz input, get blocks of 22.05 kHz output of the same duration."""

    HANGOVER = 15  # units the gate stays open after speech
    THRESHOLD = 0.4
    LEVEL_SMOOTHING = 0.12  # per unit, about 150 ms

    def __init__(self, converter: Converter, target: Target, timing: Timing = Timing()) -> None:
        self.converter, self.target, self.timing = converter, target, timing
        self.gate = SpeechGate(converter._new_vad())
        self.ring = torch.zeros(timing.ring * U_IN + ENCODER_EXTRA, device=converter.device)
        history = timing.ring + self.HANGOVER
        self.speech = np.zeros(history, dtype=np.float32)
        self.power = np.zeros(history, dtype=np.float64)
        self.fade_len = timing.fade * U_OUT
        self.fade_in = torch.sin(0.5 * torch.pi * torch.linspace(0, 1, self.fade_len, device=converter.device)) ** 2
        self.tail = torch.zeros(self.fade_len, device=converter.device)
        self.power_in = self.power_out = 1e-6
        self.gain = 0.0
        self.active = False

    def process(self, block16: np.ndarray) -> np.ndarray:
        t = self.timing
        if len(block16) != t.block * U_IN:
            raise ValueError(f"expected {t.block * U_IN} samples, got {len(block16)}")
        for unit in block16.reshape(t.block, U_IN):
            self.speech = np.append(self.speech[1:], self.gate.push(unit))
            self.power = np.append(self.power[1:], float(np.mean(np.square(unit, dtype=np.float64))))
        self.ring = torch.cat([self.ring[len(block16):], torch.from_numpy(block16).to(self.converter.device)])

        # The output block ends `lookahead` units before the newest input.
        first = len(self.speech) - t.lookahead - t.block
        is_open = np.array([self.speech[max(0, u - self.HANGOVER): u + t.lookahead + 1].max() > self.THRESHOLD
                            for u in range(first, first + t.block)])
        self.active = bool(is_open.any())
        if not self.active and self.gain == 0.0:
            self.tail.zero_()
            return np.zeros(t.block * U_OUT, dtype=np.float32)

        wave = self._align(self.converter.infer(self.ring, self.target, t))
        out = wave.cpu().numpy().astype(np.float32)
        return out * self._envelope(out, is_open, self.power[first: first + t.block])

    def _align(self, wave: torch.Tensor) -> torch.Tensor:
        """SOLA: slide the new block to where it best matches the end of the previous one, then crossfade."""
        t, n = self.timing, self.fade_len
        head = wave[None, None, : n + t.search * U_OUT]
        match = F.conv1d(head, self.tail[None, None])
        energy = torch.sqrt(F.conv1d(head**2, torch.ones(1, 1, n, device=wave.device)) + 1e-8)
        wave = wave[int(torch.argmax(match[0, 0] / energy[0, 0])):].clone()
        wave[:n] = wave[:n] * self.fade_in + self.tail * (1 - self.fade_in)
        size = t.block * U_OUT
        self.tail = wave[size: size + n].clone()
        return wave[:size]

    def _envelope(self, out: np.ndarray, is_open: np.ndarray, power_in: np.ndarray) -> np.ndarray:
        """Per-sample gain: follow the speaker's loudness (the model evens it out) and close the gate in pauses."""
        gains = [self.gain]
        for unit, speech, p_in in zip(out.reshape(-1, U_OUT), is_open, power_in):
            a = self.LEVEL_SMOOTHING
            self.power_in += a * (p_in - self.power_in)
            self.power_out += a * (float(np.mean(np.square(unit, dtype=np.float64))) - self.power_out)
            level = np.sqrt((self.power_in + 1e-9) / (self.power_out + 1e-9))
            gains.append(float(np.clip(level, 0.0, 6.0)) if speech else 0.0)
        self.gain = gains[-1]
        points = np.arange(len(gains)) * U_OUT
        return np.interp(np.arange(1, len(out) + 1), points, gains).astype(np.float32)
