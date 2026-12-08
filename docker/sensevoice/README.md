# SenseVoiceSmall — OpenAI-compatible STT

Runs [FunASR SenseVoiceSmall](https://github.com/FunAudioLLM/SenseVoice) in a
CPU-only Docker container and exposes the OpenAI transcription contract:

```text
POST /v1/audio/transcriptions
GET  /v1/models
GET  /health
```

DeepTutor can use it through **Settings → Voice → Speech-to-Text → SenseVoice
(local Docker)**, or any tool that speaks the OpenAI audio API.

## Build and start

```bash
cd docker/sensevoice
docker compose up -d --build
docker compose logs -f sensevoice
```

The first build downloads PyTorch (CPU), FunASR and the model weights, so it
takes a while. Later starts need no network access: both models and their
resolved paths are baked into the image.

The service listens on `127.0.0.1:8002` on the host and `8000` inside the
container. The loopback binding keeps it off the LAN.

## Smoke test

```bash
curl http://127.0.0.1:8002/health
curl http://127.0.0.1:8002/v1/models

curl -s http://127.0.0.1:8002/v1/audio/transcriptions \
  -F file=@sample.wav \
  -F model=SenseVoiceSmall \
  -F language=zh \
  -F response_format=json
```

WAV, WebM/Opus, MP3, M4A, OGG and FLAC are accepted; the container normalizes
everything to 16 kHz mono WAV with FFmpeg before inference.

## DeepTutor configuration

The provider is registered as `sensevoice` in
`deeptutor/services/config/provider_runtime.py`, so the settings UI shows
**SenseVoice (local Docker)**. The matching catalog entry is:

```json
{
  "binding": "sensevoice",
  "base_url": "http://localhost:8002/v1",
  "api_key": "",
  "models": [
    {
      "name": "SenseVoiceSmall",
      "model": "SenseVoiceSmall",
      "language": "zh"
    }
  ]
}
```

Language codes: `auto`, `zh`, `en`, `yue`, `ja`, `ko`.

## Resource use

- CPU only; no NVIDIA Container Toolkit required.
- Model weights are about 1 GB; the image is about 7 GB because it includes
  PyTorch CPU and FFmpeg. Resident memory at idle is roughly 1.4 GB.
- `SENSEVOICE_THREADS` (default `8`) controls intra-op threads. Lower it if
  the container competes with other workloads.
- On a laptop CPU, a 7.6-second Chinese clip transcribes in about 0.4 s
  including FFmpeg normalization.
- SenseVoice has no hotword/biasing input, so mixed-language brand names may
  come back phonetically (for example "DeepTutor" as "DP图"). Prefer `zh` for
  Chinese dictation and `auto` or `en` for English-only audio.

## Troubleshooting

```bash
docker compose logs --tail=100 sensevoice   # model load / request errors
docker stats deeptutor-sensevoice           # CPU and memory
docker compose down                         # stop
```

If the health check never turns healthy, check the logs for a missing model
path or an FFmpeg error. Model weights and their resolved paths are baked into
the image, so normal starts do not need network access.
