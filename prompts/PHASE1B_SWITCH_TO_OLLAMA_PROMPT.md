# Phase 1b — Switch the Phase 1 brain to local Ollama (paste into Claude Code)

**Why:** Phase 1 was built from the older Claude version of the prompt. The
owner chose a free local model instead (ADR-0005, on `main`). The rest of the
Phase 1 build (Bridge, Face, protocol, security, tests) is good and stays.
This is a targeted change, not a rewrite.

**Before running, in a normal PowerShell window:**
```powershell
cd "$([Environment]::GetFolderPath('Desktop'))\JARVIS"
ollama --version            # if it warns "could not connect", start the Ollama app
ollama pull qwen3:8b        # ~5.2 GB, one-time
ollama run qwen3:8b "Say ready."
claude
```
Paste everything below the line.

---

You are continuing JARVIS Phase 1 on branch `feat/phase1-foundation`
(3 local commits: c02f8fa, 2605d5c, 4aeb7dd). The owner decided JARVIS
should run on a **local LLM through Ollama**, with no API key and no cost.
Your job: make Ollama the working brain with the smallest sensible change,
and verify it live.

## 0. Sync and read
1. `git status` must be clean; stop and tell me if not.
2. `git fetch origin`, then `git merge origin/main` into
   `feat/phase1-foundation`. `main` has ADR-0005 and updated docs. Resolve
   doc conflicts by keeping both: your Phase 1 implementation details
   (protocol, quick start, known limits) **plus** ADR-0005's direction
   (Ollama is the default brain). Never drop ADR-0005 content. Show me the
   list of conflicted files and how you resolved each.
3. Read `docs/DECISIONS/0005-local-ollama-brain-for-phase1.md` and
   `prompts/PHASE1_FOUNDATION_PROMPT.md` (the Ollama version: sections 2, 4,
   5 and 8 define the Ollama behaviour, error codes, health fields and
   acceptance tests). Treat that file as the spec for what follows.
4. Check the official `ollama` Python library's current README/API before
   writing calls (`AsyncClient`, streaming `chat`, `think`, `keep_alive`,
   `options`, final-chunk fields `done`, `done_reason`,
   `prompt_eval_count`, `eval_count`, `eval_duration`, `ResponseError`,
   connection errors). Do not guess.

## 1. Changes
1. **Add `brain/ollama_provider.py`** implementing the existing
   `LLMProvider` protocol, per the Phase 1 prompt §2: AsyncClient on
   `llm.base_url` (default `http://127.0.0.1:11434`, refuse non-loopback),
   model `qwen3:8b`, `think=false`, `num_ctx=8192`, `keep_alive="10m"`,
   timeout; thinking text never shown as the answer; tokens/s from
   `eval_count`/`eval_duration`; cancel stops generation promptly; error
   codes `llm_unavailable`, `model_missing`, `llm_timeout`, `llm_error` with
   the user-facing messages from the spec; `health()` checks reachability
   and whether the model is pulled, without loading it.
2. **Config:** add `llm.provider` with values `"ollama"` (default) and
   `"claude"`. Provider is chosen at startup by a small factory.
3. **Keep `ClaudeProvider`, but make it optional and dormant:**
   - Move `anthropic` to an optional dependency group/extra (e.g.
     `[project.optional-dependencies] claude = ["anthropic>=…"]`), import it
     lazily inside the Claude provider only, and make the default `uv sync`
     work without it.
   - Its mocked-transport tests stay, but skip cleanly when the extra isn't
     installed (`pytest.importorskip("anthropic")`).
   - Mark it in docs as "implemented, not verified live, not used by
     default".
4. **Cost vs speed:** the cost meter and daily spend cap apply only when the
   provider is paid (`claude`). For Ollama, the header shows model name and
   last reply's tokens/s; no "$" shown. `chat.done` carries
   `prompt_tokens`, `output_tokens`, `tokens_per_s` for Ollama (cost fields
   only for Claude). Keep the existing protocol additions (hello message,
   `stop_reason: "cancelled"`, session_id on every message), and document
   `done_reason` vs `stop_reason` naming so the UI handles both.
5. **Health and UI banner:** `/health` → `llm: {provider, model, reachable,
   model_present}`. The UI banner shows "Ollama isn't running. Start the
   Ollama app and try again." or "Model qwen3:8b isn't downloaded. Run:
   ollama pull qwen3:8b" as appropriate. The no-credential banner only
   appears when provider is `claude`.
6. **Scripts:** `start-dev.ps1` checks Ollama on 127.0.0.1:11434 (exit 1
   with "Start the Ollama app" if down; never install or launch services).
   `check-env.ps1` adds Ollama reachability, whether `qwen3:8b` is pulled,
   and a warning if `OLLAMA_HOST` is set to a non-loopback address. Drop the
   credential check from the default path (keep it only when provider is
   `claude`). PowerShell 5.1 compatible.
7. **System prompt:** add that JARVIS runs as a local model, may be wrong,
   and should flag uncertainty. Keep the "never claim unverified actions" and
   "no tools in this phase" rules.
8. **Tests:**
   - Unit (no Ollama needed): Ollama provider with a fake/mocked client —
     streaming deltas, done metrics, tokens/s math, thinking text not
     leaked into the answer, cancel, each error code mapping, loopback
     enforcement for `llm.base_url`, provider factory selection, `/health`
     shape for both providers.
   - Live (`@pytest.mark.live`, `JARVIS_LIVE_TESTS=1`) against real local
     Ollama: "Reply with the word ready." → non-empty streamed reply and
     `tokens_per_s > 0`; and a cancel test (long answer, cancel after first
     deltas, generation stops within 2 s). The existing Claude live test
     must skip (not fail) when provider/extra/credential aren't present.
9. **Docs:** README quick start (uv, Node, Ollama + `ollama pull
   qwen3:8b`; how to switch model or provider in `config/jarvis.local.toml`),
   ARCHITECTURE §3/§4 to match, PROJECT_STATUS, CHANGELOG, INTEGRATIONS.

## 2. Rules
- Smallest change that meets the spec; do not refactor unrelated code.
- Never call bare `python`/`pip` (PATH has 3.11.9); use `uv run`.
- No Claude attribution in commits (no `Co-Authored-By: Claude`, no
  "Generated with Claude Code").
- Before each commit: diff stat, tests, secret grep on staged files.
- **Do not push and do not merge to main.**

## 3. Acceptance (all must be shown with evidence)
1. `uv sync` (no extras) + all non-live tests pass; ruff, `tsc --noEmit`,
   `npm run build` pass.
2. `JARVIS_LIVE_TESTS=1 uv run pytest -m live`: Ollama live tests pass;
   Claude live test is skipped.
3. `scripts\start-dev.ps1` → typing "Good evening, JARVIS" gives a real
   streamed reply from `qwen3:8b`; reactor goes thinking → speaking → idle.
4. Stop during "Explain TCP congestion control in detail" halts streaming
   within ~2 s; the session stays usable.
5. Header shows `qwen3:8b` and tokens/s; no "$" with Ollama.
6. With the Ollama app quit, the UI shows the "Ollama isn't running" banner
   and nothing crashes; setting `llm.model = "does-not-exist"` in
   `jarvis.local.toml` shows the pull-command banner.
7. Items 5–7 from the original Phase 1 acceptance (loopback refusal, token
   and origin rejection, audit log without content) still pass.

## 4. What to send back
1. Merge conflict list and resolutions.
2. `git log --oneline main..HEAD` and `git diff --stat main..HEAD`.
3. Pytest output: normal run and live run.
4. `npm run build` tail.
5. If you can take screenshots, take: mid-stream, after Stop, and the
   "Ollama isn't running" banner. Otherwise say so, and I'll take them
   myself.
6. `nvidia-smi` output captured while a reply is streaming.
7. One audit log line from an Ollama reply.
8. Anything not done, and why.
