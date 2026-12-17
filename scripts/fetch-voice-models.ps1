<#
.SYNOPSIS
  Download the voice model files (Whisper STT, Kokoro TTS, openWakeWord) into models\ and verify them.
  Run: powershell -ExecutionPolicy Bypass -File scripts\fetch-voice-models.ps1

  Sources (pinned, see backend\jarvis\voice\models.py):
    - huggingface.co/Systran/faster-whisper-<size> at a fixed commit (size = voice.stt.model)
    - github.com/thewh1teagle/kokoro-onnx release model-files-v1.1
    - github.com/dscripka/openWakeWord release v0.5.1 (hey_jarvis; CC BY-NC-SA 4.0, personal use)
  Every file is checked against the hash its source publishes; a mismatch is deleted.
  Files already present and valid are skipped. About 0.8 GB for the default "small".
  The JARVIS Bridge itself never downloads anything.
#>
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
    & uv run --quiet python -m jarvis.voice.models fetch
    $code = $LASTEXITCODE
} finally { Pop-Location }
if ($code) {
    Write-Host "[jarvis] Some voice model files failed to download or verify (see above)." -ForegroundColor Red
    exit $code
}
Write-Host "[jarvis] Voice models ready." -ForegroundColor Green
