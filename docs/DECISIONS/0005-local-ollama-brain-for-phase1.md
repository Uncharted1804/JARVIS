# ADR-0005: Local Ollama model as the Phase 1 brain

- Status: accepted (2026-12-17). Supersedes the model/provider choice in ADR-0003; ADR-0003's analysis of Claude surfaces stays valid for when a Claude provider is added.
- Context: The owner does not want recurring API cost right now. The laptop has an RTX 4060 Laptop GPU (8 GB VRAM) and Ollama 0.40.4 installed. Free local inference keeps all data on the laptop.
- Decision: Phase 1 implements `OllamaProvider` behind the existing `LLMProvider` protocol using the official `ollama` Python library (AsyncClient, streaming) against `http://127.0.0.1:11434`. Default model `qwen3:8b` (~5.2 GB, tool-calling and thinking capable); configurable. Thinking mode off by default for chat latency. No Claude provider is built in Phase 1.
- Consequences:
  - Zero per-token cost; no credential needed; nothing leaves the laptop.
  - Lower reasoning and tool-use reliability than frontier models. Phase 3 (computer control) will re-evaluate: options are a larger local model, a hybrid where only hard tasks go to Claude (Haiku 5.5 is ~$0.0006 per chat turn), or staying local with tighter tool scopes.
  - VRAM is shared with Phase 2 STT (faster-whisper). Budget: ~5–6 GB LLM + ~1–2 GB STT; may need `qwen3.5:4b` or STT on CPU.
  - The cost meter becomes a token/speed meter; the daily spend cap is dropped until a paid provider exists.
  - Security: Ollama's own server must stay bound to loopback (`OLLAMA_HOST` unset or 127.0.0.1).
