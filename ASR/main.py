"""Voxtral Mini 4B Realtime 2602 (4-bit quantized) transcription for Kate.

The model is loaded with bitsandbytes 4-bit quantization so it fits an 8 GB GPU
(the BF16 checkpoint is ~8.9 GB). Streaming transcription delay is set to
960 ms (12 tokens at 80 ms each), the accuracy sweet spot above the 480 ms
default.

Environment overrides (optional):
    KATE_ASR_MODEL          Hugging Face model id (default: mistralai/Voxtral-Mini-4B-Realtime-2602)
    KATE_ASR_DEVICE         e.g. "cuda:0", "cpu"      (default: cuda:0 if available)
    KATE_ASR_QUANT          "4bit" (default), "8bit", or "none"
    KATE_ASR_LATENCY_MS     streaming transcription delay in ms (default: 960)
    KATE_ASR_ATTN           e.g. "flash_attention_2", "sdpa", "eager"
"""
import io
import os
import re
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import torch
from transformers import (
    BitsAndBytesConfig,
    VoxtralRealtimeForConditionalGeneration,
    VoxtralRealtimeProcessor,
)

from .record import record_wav


def _load_env() -> None:
    """Load the repository .env before reading KATE_ASR_* settings on import."""
    path = Path(os.environ.get("ENV_FILE", Path(__file__).resolve().parent.parent / ".env"))
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        pass
    else:
        load_dotenv(path, override=False)
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = re.sub(r"\s+#.*$", "", value)
        os.environ.setdefault(key, value)


_load_env()

MODEL_ID = os.getenv("KATE_ASR_MODEL", "mistralai/Voxtral-Mini-4B-Realtime-2602").strip()
STREAMING_LATENCY_MS = int(os.getenv("KATE_ASR_LATENCY_MS", "960"))
MS_PER_TOKEN = 80
SAMPLE_RATE = 16000


def _runtime():
    """Choose device and compute dtype for this machine."""
    device = os.getenv("KATE_ASR_DEVICE", "").strip()
    if not device:
        device = "cuda:0" if torch.cuda.is_available() else "cpu"
    on_gpu = device.startswith("cuda")
    if on_gpu:
        dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    else:
        dtype = torch.float32
    return device, dtype


def _quantization_config(device: str, dtype: torch.dtype):
    """BitsAndBytes config for the requested quantization level."""
    quant = os.getenv("KATE_ASR_QUANT", "4bit").strip().lower()
    if quant in {"none", "off", "0", ""}:
        return None
    if not device.startswith("cuda"):
        return None  # quantization needs CUDA; fall back to full precision silently
    if quant in {"4bit", "int4", "nf4"}:
        return BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=dtype,
            bnb_4bit_use_double_quant=True,
        )
    if quant in {"8bit", "int8"}:
        return BitsAndBytesConfig(load_in_8bit=True)
    raise ValueError(f"Unknown KATE_ASR_QUANT={quant!r}; use '4bit', '8bit' or 'none'.")


DEVICE, DTYPE = _runtime()

QUANT_CONFIG = _quantization_config(DEVICE, DTYPE)

processor = VoxtralRealtimeProcessor.from_pretrained(MODEL_ID)
# The delay is read from tekken.json when the processor builds the prompt and
# right padding. 960 ms / 80 ms per token = 12 delay tokens.
if STREAMING_LATENCY_MS % MS_PER_TOKEN != 0:
    raise ValueError(f"KATE_ASR_LATENCY_MS must be a multiple of {MS_PER_TOKEN} ms, got {STREAMING_LATENCY_MS}")
processor.tokenizer.tokenizer.instruct_tokenizer.audio_encoder.audio_config.transcription_delay_ms = float(
    STREAMING_LATENCY_MS
)

_model_kwargs = {
    "device_map": DEVICE,
    "low_cpu_mem_usage": True,
    "dtype": DTYPE,
}
if QUANT_CONFIG is not None:
    _model_kwargs["quantization_config"] = QUANT_CONFIG
_attn = os.getenv("KATE_ASR_ATTN", "").strip()
if _attn:
    _model_kwargs["attn_implementation"] = _attn

hf_model = VoxtralRealtimeForConditionalGeneration.from_pretrained(MODEL_ID, **_model_kwargs)
hf_model.eval()

print(
    f"ASR: {MODEL_ID} ({os.getenv('KATE_ASR_QUANT', '4bit') if QUANT_CONFIG else 'full'}, "
    f"streaming delay {STREAMING_LATENCY_MS} ms / {processor.num_delay_tokens} tokens) on {DEVICE}"
)


class VoxtralASR:
    """Small Qwen-compatible adapter: transcribe(...) returns [obj with .text]."""

    def __init__(self, hf_model, processor, device, dtype):
        self.hf_model = hf_model
        self.processor = processor
        self.device = device
        self.dtype = dtype

    @torch.inference_mode()
    def transcribe(self, audio, language=None, **kwargs):
        if isinstance(audio, tuple):
            samples, sample_rate = audio
        else:
            samples, sample_rate = audio, SAMPLE_RATE
        samples = np.asarray(samples, dtype=np.float32).reshape(-1)
        if sample_rate != SAMPLE_RATE:
            import soxr

            samples = soxr.resample(samples, sample_rate, SAMPLE_RATE)
        if samples.size == 0:
            return [SimpleNamespace(text="")]

        inputs = self.processor(samples, return_tensors="pt")
        inputs = inputs.to(self.device)
        inputs["input_features"] = inputs["input_features"].to(dtype=self.dtype)
        outputs = self.hf_model.generate(**inputs, do_sample=False)
        text = self.processor.batch_decode(outputs, skip_special_tokens=True)[0].strip()
        return [SimpleNamespace(text=text)]


model = VoxtralASR(hf_model, processor, DEVICE, DTYPE)


def wav_to_array(wav_bytes: bytes):
    """Convert in-memory .wav bytes to a (float32 array, sample_rate) tuple."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        sr = wf.getframerate()
        data = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
    return data.astype(np.float32) / 32768.0, sr


def trim_silence(
    audio: np.ndarray,
    sample_rate: int,
    threshold: float = 0.006,
    lead_seconds: float = 0.15,
    tail_seconds: float = 0.15,
) -> np.ndarray:
    """Trim silent lead-in/out while keeping short pads, so ASR encodes less dead air."""
    audio = np.asarray(audio, dtype=np.float32)
    frame = max(1, int(sample_rate * 0.02))
    if audio.size < frame * 3:
        return audio
    frames = audio.size // frame
    rms = np.sqrt(np.mean(
        np.square(audio[: frames * frame].reshape(frames, frame), dtype=np.float64),
        axis=1,
    ))
    peak = float(np.max(rms))
    if peak <= 0:
        return audio
    active = np.flatnonzero(rms >= max(threshold, peak * 0.02))
    if not active.size:
        return audio
    start = max(0, int(active[0]) * frame - int(sample_rate * lead_seconds))
    end = min(audio.size, (int(active[-1]) + 1) * frame + int(sample_rate * tail_seconds))
    return audio[start:end]


def warmup() -> None:
    """Call once at startup: the first transcription allocates buffers and is slow."""
    try:
        model.transcribe(audio=(np.zeros(SAMPLE_RATE, dtype=np.float32), SAMPLE_RATE))
    except Exception as exc:      # a silent clip is not worth failing the whole server
        print(f"ASR warmup skipped: {exc}")


def asr(prefix_pcm: bytes = b"", on_level=None, on_done=None):
    wav = record_wav(prefix=prefix_pcm, on_level=on_level, on_done=on_done)  # nothing saved to disk
    print("Transcribing...")
    audio, sample_rate = wav_to_array(wav)
    audio = trim_silence(audio, sample_rate)

    results = model.transcribe(audio=(audio, sample_rate))

    return (results[0].text or "").strip()
