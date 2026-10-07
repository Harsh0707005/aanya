# STT playground

Standalone page for comparing speech-to-text engines on your own voice. It does not touch aanya's voice pipeline.

    .venv/bin/python scripts/stt_playground/server.py     # then open http://127.0.0.1:8765

Setup, once:

    .venv/bin/pip install mlx-whisper parakeet-mlx          # local models (Apple Silicon)
    orchestrator/voice/apple_stt/build.sh                   # Apple engines (needs Xcode command line tools)

Engines: Apple SpeechAnalyzer, DictationTranscriber and SFSpeechRecognizer (all on-device, macOS 26);
Whisper tiny/base/small/large-v3-turbo and Parakeet v2 (local, MLX); OpenAI whisper-1, gpt-4o-mini-transcribe, gpt-4o-transcribe.

Workflow: record or upload, type what you said (for a word error score), pick engines, run. Every run saves its clip
under ~/.aanya/stt_playground/, so "Run all saved clips" gives an average speed and accuracy table per engine.
Engines run one after another so timings are not skewed. A local model's first call downloads it; that shows as
"first load" and the time column is a second, warm run.

Apple's engines need Speech Recognition permission for your terminal on first use (System Settings > Privacy & Security).
