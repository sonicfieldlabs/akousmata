"""Offline 24 kHz representations in a disposable, pinned environment."""

import hashlib
import json
import math
from pathlib import Path
import resource
import sys


def digest(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def load(request):
    kind = request["adapter"]
    path = request["model"]
    if kind == "mert-95m":
        from transformers import AutoModel, Wav2Vec2FeatureExtractor

        # The admission gate pins both Python sources for this local checkpoint.
        model = AutoModel.from_pretrained(path, local_files_only=True, trust_remote_code=True)
        processor = Wav2Vec2FeatureExtractor.from_pretrained(path, local_files_only=True)
        return model.float().eval(), processor
    if kind == "muq":
        from muq import MuQ

        return MuQ.from_pretrained(path, local_files_only=True).float().eval(), None
    if kind == "muq-mulan":
        from muq import MuQMuLan

        # The upstream constructor resolves its two nested encoders by name.
        # Bind them directly to verified directories, without consulting a shared cache.
        config = json.loads((Path(path) / "config.json").read_text())
        config["audio_model"]["name"] = request["companions"]["muq"]
        config["text_model"]["name"] = request["companions"]["xlm-roberta-base"]
        # The local Hub mixin assumes safetensors, but this pinned release is a .bin.
        import torch

        model = MuQMuLan(config)
        weights = torch.load(
            Path(path) / "pytorch_model.bin", map_location="cpu", weights_only=True
        )
        model.load_state_dict(weights, strict=True)
        return model.float().eval(), None
    raise ValueError("Unknown music encoder")


def run(request):
    import numpy as np
    import soundfile as sf
    from scipy.signal import resample_poly
    import torch

    torch.set_num_threads(2)
    torch.manual_seed(0)
    np.random.seed(0)
    model, processor = load(request)
    kind = request["adapter"]
    outputs = []
    with torch.inference_mode():
        for item in request["items"]:
            if "text" in item and kind == "muq-mulan":
                vector = model(texts=[item["text"]])[0]
                receipt = dict(kind="text")
            else:
                path = Path(item["path"])
                sha = digest(path)
                with sf.SoundFile(path) as stream:
                    sr, channels = stream.samplerate, stream.channels
                    start = round(item.get("start_seconds", 0) * sr)
                    n = round(item["seconds"] * sr)
                    if (
                        channels > 8
                        or sr > 384000
                        or start < 0
                        or not 0 < n <= 10 * sr
                        or start + n > stream.frames
                    ):
                        raise ValueError("Unsupported source or interval")
                    stream.seek(start)
                    audio = stream.read(n, dtype="float32", always_2d=True).mean(axis=1)
                if not np.isfinite(audio).all() or digest(path) != sha:
                    raise ValueError("Invalid or changed source")
                g = math.gcd(sr, 24000)
                mono = np.asarray(resample_poly(audio, 24000 // g, sr // g), dtype="<f4")
                # Preserve the true interval for short tails even when the encoder needs padding.
                padded = np.pad(mono, (0, max(0, 24000 - len(mono))))
                wavs = torch.from_numpy(padded)[None, :]
                if kind == "muq-mulan":
                    vector = model(wavs=wavs)[0]
                else:
                    if processor:
                        wavs = processor(
                            padded, sampling_rate=24000, return_tensors="pt"
                        ).input_values
                    hidden = model(wavs, output_hidden_states=True).hidden_states[-1]
                    vector = hidden.mean(dim=1)[0]
                receipt = dict(
                    kind="audio",
                    source_sha256=sha,
                    start_seconds=start / sr,
                    end_seconds=(start + n) / sr,
                    sample_rate_hz=24000,
                    channels=1,
                    original_sample_rate_hz=sr,
                    original_channels=channels,
                    view_sha256=hashlib.sha256(padded.tobytes()).hexdigest(),
                    transformations=[
                        "channel mean",
                        "polyphase to 24 kHz",
                        "zero-pad to minimum 1 second",
                    ],
                )
            if vector.dtype != torch.float32:
                raise ValueError("FP32 is required")
            normalized = vector / vector.norm()
            if not torch.isfinite(normalized).all():
                raise ValueError("Non-finite or zero embedding")
            outputs.append(dict(vector=normalized.tolist(), receipt=receipt))
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return dict(
        items=outputs, peak_memory_mib=rss / (1024**2 if sys.platform == "darwin" else 1024)
    )


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(
        json.dumps(run(json.loads(Path(sys.argv[1]).read_text())), allow_nan=False)
    )
