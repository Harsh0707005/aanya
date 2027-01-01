# Wake-word models (vendored)

These ONNX files ship inside the Electron app so a normal user can run voice
with no Python, no venv, and no repo checkout.

| File | Source |
|---|---|
| `aanya.onnx` + `aanya.onnx.data` | `orchestrator/voice/models/` — Harsh's custom-trained openWakeWord classifier (the `.data` external-weights file MUST sit next to the `.onnx`) |
| `melspectrogram.onnx` | `openwakeword` package `resources/models/` — frozen audio front-end used by training and by `OpenWakeWordDetector._score()` |
| `embedding_model.onnx` | same — produces the 96-d frame embeddings the classifier consumes |

They are vendored (not downloaded at runtime) because:
1. The wake detector must be local (always-on, low latency, trained model).
2. Bit-exact parity with the Python path was already proved against these exact files (`docs/voice-in-dmg.md`).
3. Packaging puts them under `Contents/Resources/wake/` via `extraResources` so the native onnxruntime binding can read them from disk (outside `app.asar`).
