"""Render the approved English narrator in the channel's isolated local Qwen runtime."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


PROVIDER = "Qwen3-TTS"
MODEL = "Qwen/Qwen3-TTS-12Hz-0.6B-Base"
REVISION = "5d83992436eae1d760afd27aff78a71d676296fc"
REFERENCE_SHA256 = 'REQUIRES_OWNER_CONFIG'
REFERENCE_FILE = 'REQUIRES_OWNER_CONFIG.wav'
REFERENCE_TEXT = 'REQUIRES_OWNER_CONFIG'
WEIGHTS = {
    "model.safetensors": "180b3b10eb1c9f1b4db7806d5475bae3071c0243c299d49926bab1da3b6946f6",
    "speech_tokenizer/model.safetensors": "836b7b357f5ea43e889936a3709af68dfe3751881acefe4ecf0dbd30ba571258",
}
RATE = 24000
PROFILE = {"provider": PROVIDER, "model": MODEL, "revision": REVISION, "reference_sha256": REFERENCE_SHA256,
           "sample_rate": RATE, "voice": "REQUIRES_OWNER_CONFIG"}


def matches_profile(profile):
    return isinstance(profile, dict) and all(profile.get(key) == value for key, value in PROFILE.items())


def locations():
    base = Path.home() / ".local/share/asg/voices"
    return base / "qwen-runtime", base / "approved"


def validated_request(texts, output_paths):
    texts = list(texts)
    paths = [Path(path).resolve() for path in output_paths]
    if not texts or len(texts) != len(paths) or len(set(paths)) != len(paths):
        raise ValueError("Each narration beat needs its own WAV output")
    if any(not isinstance(text, str) or not text.strip() or len(text) > 1400 for text in texts):
        raise ValueError("Invalid narration beat")
    if any(path.suffix.lower() != ".wav" or not path.parent.is_dir() for path in paths):
        raise ValueError("Narration outputs require existing directories and WAV filenames")
    return texts, paths


def sha256(path):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def synthesize_batch(texts, output_paths):
    """Load the model once per edition; keep its Python packages outside the publisher."""
    texts, paths = validated_request(texts, output_paths)
    runtime, _ = locations()
    python = runtime / "venv/bin/python"
    threads = max(1, min(8, int(os.environ.get("ATH_VOICE_THREADS", "4"))))
    env = {key: os.environ[key] for key in ("HOME", "LANG", "LC_ALL", "PATH", "TMPDIR") if key in os.environ}
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1",
               HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false", XDG_CACHE_HOME=str(runtime / "cache"),
               HF_HOME=str(runtime / "cache/huggingface"), TORCH_HOME=str(runtime / "cache/torch"),
               OMP_NUM_THREADS=str(threads), MKL_NUM_THREADS=str(threads), OPENBLAS_NUM_THREADS="1")
    request = json.dumps({"texts": texts, "paths": [str(path) for path in paths]})
    child = subprocess.run([str(python), "-B", str(Path(__file__).resolve()), "--worker", "--threads", str(threads)],
                           input=request, text=True, encoding="utf-8", cwd=runtime, env=env,
                           capture_output=True, timeout=2100)
    if child.returncode:
        # Report technical failures without printing narration, environment, or files.
        categories = ("reference mismatch", "model checksum mismatch", "invalid model PCM", "no speech",
                      "approved preset mismatch", "unexpected output rate", "ModuleNotFoundError", "ImportError",
                      "OutOfMemoryError", "MemoryError", "FileNotFoundError")
        reason = next((term for term in categories if term in child.stderr), "voice worker exit " + str(child.returncode))
        raise subprocess.SubprocessError("Approved Qwen voice failed: " + reason)
    result = json.loads(child.stdout.strip().splitlines()[-1])
    if not matches_profile(result):
        raise RuntimeError("Unexpected narrator identity")
    return result


def generate(request, threads):
    import resource
    import numpy as np
    import soundfile as sf
    import torch
    from qwen_tts import Qwen3TTSModel

    texts, paths = validated_request(request["texts"], request["paths"])
    runtime, approved = locations()
    model_dir = runtime / "models" / REVISION
    reference = approved / REFERENCE_FILE
    preset = json.loads((approved / "selected-voice.json").read_text(encoding="utf-8-sig"))
    if preset.get("reference_sha256") != REFERENCE_SHA256 or preset.get("transcript") != REFERENCE_TEXT:
        raise ValueError("approved preset mismatch")
    if sha256(reference) != REFERENCE_SHA256:
        raise ValueError("reference mismatch")
    started = time.monotonic()
    if any(sha256(model_dir / name) != expected for name, expected in WEIGHTS.items()):
        raise ValueError("model checksum mismatch")
    torch.set_num_threads(threads)
    torch.set_num_interop_threads(1)
    model = Qwen3TTSModel.from_pretrained(str(model_dir), device_map="cpu", dtype=torch.float32,
                                         attn_implementation="sdpa", local_files_only=True)
    with torch.inference_mode():
        prompt = model.create_voice_clone_prompt(ref_audio=str(reference), ref_text=REFERENCE_TEXT, x_vector_only_mode=False)
        setup_time = time.monotonic() - started
        staged, durations, synthesis_times = [], [], []
        try:
            for scene, (text, output) in enumerate(zip(texts, paths), start=1):
                tick = time.monotonic()
                torch.manual_seed(24022022 + scene)
                wavs, rate = model.generate_voice_clone(text=text, language="English", voice_clone_prompt=prompt,
                                                       max_new_tokens=240, temperature=.7, top_p=.9, repetition_penalty=1.05)
                audio = np.asarray(wavs[0], dtype=np.float32).reshape(-1)
                if rate != RATE:
                    raise ValueError("unexpected output rate")
                if not RATE // 5 <= audio.size <= RATE * 21 or not np.isfinite(audio).all():
                    raise ValueError("invalid model PCM")
                if np.sqrt(np.mean(audio ** 2)) < .001:
                    raise ValueError("no speech")
                with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".wav", delete=False) as temp:
                    staged.append((Path(temp.name), output))
                sf.write(staged[-1][0], audio, rate, subtype="PCM_16")
                durations.append(round(audio.size / rate, 3))
                synthesis_times.append(round(time.monotonic() - tick, 3))
            for temp, output in staged:
                temp.replace(output)
        finally:
            for temp, _ in staged:
                temp.unlink(missing_ok=True)
    return {**PROFILE, "threads": threads, "device": "cpu", "dtype": "float32", "temperature": .7, "top_p": .9,
            "repetition_penalty": 1.05, "base_seed": 24022022, "setup_seconds": round(setup_time, 3),
            "synthesis_seconds": synthesis_times, "clip_seconds": durations,
            "peak_worker_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true", required=True)
    parser.add_argument("--threads", type=int, choices=range(1, 9), required=True)
    args = parser.parse_args()
    print(json.dumps(generate(json.load(sys.stdin), args.threads)), flush=True)
