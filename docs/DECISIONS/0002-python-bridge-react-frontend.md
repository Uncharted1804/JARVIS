# ADR-0002: Python (FastAPI) Bridge, React + TypeScript frontend

- Status: accepted, pending audit confirmation (2026-12-17)
- Context: Voice (faster-whisper, openWakeWord/Porcupine, kokoro-onnx), Windows UI Automation (pywinauto/uiautomation), psutil, and Playwright all have mature Python bindings. Claude has official Python SDKs (`anthropic`, `claude-agent-sdk`). A Node backend would still need a Python sidecar for voice.
- Decision: Bridge = Python 3.12+, FastAPI + uvicorn, asyncio, managed with `uv`. Frontend = Vite + React + TypeScript; reactor visual starts as CSS/SVG/canvas, Three.js (react-three-fiber) considered in Phase 2.
- Consequences: Two toolchains (uv + npm) but one backend runtime. If the audit shows Python is unavailable/blocked, revisit.
