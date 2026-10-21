"""One-time training script: builds orchestrator/voice/models/aanya.onnx
from your recordings in wakeword_training/positive_samples/ (see
record_samples.py) plus openWakeWord's small negative-data samples.

This is how the desktop app's wake-word model is made. Only run it again to
retrain with more/better recordings, then copy the result into
desktop/assets/wake/ (the app reads it from there). Needs a few extra
packages beyond the base project:

    pip install -e .[training]

Usage:
    python -m orchestrator.voice.wakeword_training.train
"""

import random
import sys
import urllib.request
import zipfile
from pathlib import Path

import numpy as np

_HERE = Path(__file__).parent
_POSITIVE_DIR = _HERE / "positive_samples"
_DATA_DIR = _HERE / "training_data"
_MODELS_DIR = _HERE.parent / "models"
_OUTPUT_MODEL = _MODELS_DIR / "aanya.onnx"

_FMA_URL = "https://f002.backblazeb2.com/file/openwakeword-resources/data/fma_sample.zip"
_FSD50K_URL = "https://f002.backblazeb2.com/file/openwakeword-resources/data/fsd50k_sample.zip"
# Common Voice on HuggingFace is gated (requires auth) — LibriSpeech test-clean
# is plain HTTP, no account, and serves the same purpose: negative speech data.
_LIBRISPEECH_URL = "https://www.openslr.org/resources/12/test-clean.tar.gz"

_SAMPLE_RATE = 16000
_WINDOW_SECONDS = 3.0
_WINDOW_SAMPLES = int(_WINDOW_SECONDS * _SAMPLE_RATE)
_SPEECH_NEGATIVE_CLIPS = 1200  # capped slice of LibriSpeech test-clean to actually use
_AUGMENTED_COPIES_PER_RECORDING = 8  # noise-mixed variants generated per recorded "aanya" clip


def _download_and_extract(url: str, name: str) -> Path:
    target = _DATA_DIR / name
    if target.is_dir() and any(target.iterdir()):
        return target
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = _DATA_DIR / f"{name}.zip"
    print(f"downloading {name} ({url})...")
    urllib.request.urlretrieve(url, zip_path)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(target)
    zip_path.unlink()
    return target


def _download_librispeech_negatives() -> Path:
    """Plain-HTTP, no-account negative speech data (LibriSpeech test-clean),
    converted from FLAC to 16kHz mono WAV. Capped to _SPEECH_NEGATIVE_CLIPS
    files — no need to convert all ~2600 in the archive."""
    import soundfile as sf
    import scipy.io.wavfile

    out_dir = _DATA_DIR / "librispeech_negatives"
    if out_dir.is_dir() and any(out_dir.iterdir()):
        return out_dir

    raw_dir = _DATA_DIR / "librispeech_raw"
    if not (raw_dir / "LibriSpeech").is_dir():
        raw_dir.mkdir(parents=True, exist_ok=True)
        tar_path = _DATA_DIR / "test-clean.tar.gz"
        print(f"downloading LibriSpeech test-clean ({_LIBRISPEECH_URL})...")
        urllib.request.urlretrieve(_LIBRISPEECH_URL, tar_path)
        print("extracting...")
        import tarfile

        with tarfile.open(tar_path) as tf:
            tf.extractall(raw_dir)
        tar_path.unlink()

    out_dir.mkdir(parents=True, exist_ok=True)
    flac_paths = sorted((raw_dir / "LibriSpeech").rglob("*.flac"))[:_SPEECH_NEGATIVE_CLIPS]
    print(f"converting {len(flac_paths)} LibriSpeech clips to 16kHz WAV...")
    saved = 0
    for i, flac_path in enumerate(flac_paths):
        try:
            audio, rate = sf.read(flac_path, dtype="int16")
        except Exception:
            continue
        if audio.ndim > 1:
            audio = audio[:, 0]
        if rate != _SAMPLE_RATE or len(audio) < _WINDOW_SAMPLES:
            continue
        scipy.io.wavfile.write(out_dir / f"ls_{i:05d}.wav", _SAMPLE_RATE, audio)
        saved += 1
        if saved % 200 == 0:
            print(f"  {saved} clips converted...")
    print(f"  {saved} usable LibriSpeech clips saved")
    return out_dir


def _load_wav_mono16k(path: Path) -> np.ndarray:
    import scipy.io.wavfile

    rate, data = scipy.io.wavfile.read(path)
    if data.ndim > 1:
        data = data[:, 0]
    if rate != _SAMPLE_RATE:
        raise ValueError(f"{path} is not 16kHz (got {rate}Hz)")
    return data.astype(np.int16)


def _collect_negative_clips(*dirs: Path) -> list[np.ndarray]:
    clips = []
    for d in dirs:
        for wav_path in sorted(d.rglob("*.wav")):
            try:
                data = _load_wav_mono16k(wav_path)
            except Exception:
                continue
            if len(data) >= _WINDOW_SAMPLES:
                clips.append(data)
    return clips


def _random_window(clip: np.ndarray) -> np.ndarray:
    if len(clip) <= _WINDOW_SAMPLES:
        return np.pad(clip, (0, _WINDOW_SAMPLES - len(clip)))
    start = random.randint(0, len(clip) - _WINDOW_SAMPLES)
    return clip[start : start + _WINDOW_SAMPLES]


def _build_positive_window(wake_clip: np.ndarray, background: np.ndarray, snr_db: float) -> np.ndarray:
    """Place wake_clip so it ends within the last ~200ms of a _WINDOW_SECONDS
    window (teaches the model to fire right after the word ends, for low
    latency), mixed with background noise at the given SNR for robustness."""
    wake_clip = wake_clip[:_WINDOW_SAMPLES]
    max_offset = max(0, _WINDOW_SAMPLES - len(wake_clip))
    end_slack = min(int(0.2 * _SAMPLE_RATE), max_offset)
    offset = max(0, max_offset - random.randint(0, end_slack))

    window = _random_window(background).astype(np.float32)
    wake_f = wake_clip.astype(np.float32)

    wake_power = float(np.mean(wake_f**2)) + 1e-6
    bg_power = float(np.mean(window**2)) + 1e-6
    target_bg_power = wake_power / (10 ** (snr_db / 10))
    window = window * np.sqrt(target_bg_power / bg_power)

    mixed = window.copy()
    mixed[offset : offset + len(wake_f)] += wake_f
    return np.clip(mixed, -32768, 32767).astype(np.int16)


def main() -> None:
    positive_paths = sorted(_POSITIVE_DIR.glob("aanya_*.wav"))
    if len(positive_paths) < 10:
        print(f"Only {len(positive_paths)} recorded sample(s) found in {_POSITIVE_DIR}.")
        print("Run `aanya-record-wakeword` first — recommend at least ~20-30 samples.")
        sys.exit(1)

    try:
        import torch
        from torch import nn
        import openwakeword.utils
    except ImportError as exc:
        print(f"Missing a training-only dependency: {exc}")
        print("Run: pip install -e .[training]")
        sys.exit(1)

    print(f"Training on {len(positive_paths)} recorded positive sample(s) of 'aanya'.")

    fma_dir = _download_and_extract(_FMA_URL, "fma_sample")
    fsd_dir = _download_and_extract(_FSD50K_URL, "fsd50k_sample")
    speech_dir = _download_librispeech_negatives()

    print("indexing negative background audio...")
    negative_clips = _collect_negative_clips(fma_dir, fsd_dir, speech_dir)
    print(f"  {len(negative_clips)} usable negative clips")
    if not negative_clips:
        print("error: no usable negative clips found — downloads may have failed.")
        sys.exit(1)

    positive_clips = [_load_wav_mono16k(p) for p in positive_paths]

    # openwakeword's pip package doesn't bundle its pretrained feature-extractor
    # models — fetch them (idempotent: skips files that already exist).
    print("ensuring openWakeWord's pretrained feature-extractor models are present...")
    openwakeword.utils.download_models()

    features = openwakeword.utils.AudioFeatures()
    n_frames, embedding_dim = features.get_embedding_shape(_WINDOW_SECONDS)

    print("computing negative embeddings...")
    n_negative_windows = max(len(positive_clips) * _AUGMENTED_COPIES_PER_RECORDING * 4, 800)
    negative_windows = np.stack([_random_window(random.choice(negative_clips)) for _ in range(n_negative_windows)])
    negative_features = features.embed_clips(negative_windows, batch_size=64)

    print("computing positive embeddings (with background-mixing augmentation)...")
    positive_windows = []
    for wake_clip in positive_clips:
        for _ in range(_AUGMENTED_COPIES_PER_RECORDING):
            bg = random.choice(negative_clips)
            snr = random.uniform(5, 20)
            positive_windows.append(_build_positive_window(wake_clip, bg, snr))
        positive_windows.append(_build_positive_window(wake_clip, np.zeros(_WINDOW_SAMPLES, dtype=np.int16), 40))
    positive_windows = np.stack(positive_windows)
    positive_features = features.embed_clips(positive_windows, batch_size=64)

    print(f"training set: {len(negative_features)} negative, {len(positive_features)} positive windows")

    X = np.vstack([negative_features, positive_features]).astype(np.float32)
    y = np.array([0] * len(negative_features) + [1] * len(positive_features), dtype=np.float32)[..., None]

    batch_size = 64
    dataset = torch.utils.data.TensorDataset(torch.from_numpy(X), torch.from_numpy(y))
    loader = torch.utils.data.DataLoader(dataset, batch_size=batch_size, shuffle=True)

    layer_dim = 32
    model = nn.Sequential(
        nn.Flatten(),
        nn.Linear(n_frames * embedding_dim, layer_dim),
        nn.LayerNorm(layer_dim),
        nn.ReLU(),
        nn.Linear(layer_dim, layer_dim),
        nn.LayerNorm(layer_dim),
        nn.ReLU(),
        nn.Linear(layer_dim, 1),
        nn.Sigmoid(),
    )

    # Weight negatives higher than positives to bias toward fewer false
    # positives, given the small positive set relative to real-world usage.
    pos_weight = 10.0
    loss_fn = nn.BCELoss(reduction="none")
    optimizer = torch.optim.Adam(model.parameters(), lr=1e-3)

    n_epochs = 15
    print(f"training for {n_epochs} epochs...")
    for epoch in range(n_epochs):
        total_loss = 0.0
        for xb, yb in loader:
            optimizer.zero_grad()
            pred = model(xb)
            per_sample_loss = loss_fn(pred, yb)
            weights = torch.where(yb > 0.5, torch.tensor(1.0), torch.tensor(pos_weight))
            loss = (per_sample_loss * weights).mean()
            loss.backward()
            optimizer.step()
            total_loss += loss.item()
        print(f"  epoch {epoch + 1}/{n_epochs}: loss={total_loss / max(len(loader), 1):.4f}")

    _MODELS_DIR.mkdir(parents=True, exist_ok=True)
    model.eval()
    example_input = torch.zeros((1, n_frames, embedding_dim))
    torch.onnx.export(model, args=example_input, f=str(_OUTPUT_MODEL))
    print(f"\nSaved trained model to {_OUTPUT_MODEL}")
    print("To use it in the desktop app, copy aanya.onnx and aanya.onnx.data into desktop/assets/wake/.")


if __name__ == "__main__":
    main()
