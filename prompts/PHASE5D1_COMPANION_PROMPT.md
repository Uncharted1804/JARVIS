# Phase 5d.1: companion conversation, text and tone (paste into Claude Code)

Work in `C:\Users\shaur\Desktop\JARVIS`. The other session has finished, so you can use the folder again.

## Git
- Run `git status` first. The checkout should be `feat/ui-living-core` and clean. If it isn't, stop and tell me.
- Create `feat/phase5d1-companion` from `feat/ui-living-core`, not from main. The running app uses this folder, and the interim UI isn't merged yet. That UI is already built, so don't follow `UI_INTERIM_LIVING_CORE_PROMPT.md`.
- Small conventional commits. **No Co-Authored-By lines, no "Generated with" footers, no Claude attribution.**
- Don't push, open a PR or merge. Don't rebuild or reinstall the desktop app.

## Objective
Casual and personal chat should sound like a close friend, not an assistant: how are you, talking through my day, venting, good news, advice about friends or someone I like. JARVIS reads my mood from my words and adjusts its tone. Facts, tools, memory and approvals must work exactly as before.

**Out of scope:** mood from the sound of the voice (that's 5d.2), new models, new dependencies.

## Inspect first, then show me a short plan and continue
- `backend/jarvis/app.py`: the chat turn (recall, plan_turn, asks_about_user, PERSONAL_NOTE, the extractor, Agent)
- `backend/jarvis/brain/agent.py` and `grounding.py`: the personal and web guards, PERSONAL_FALLBACK, search_intent
- `backend/jarvis/tools/turn.py`
- `backend/jarvis/memory/judge.py` and `episodes.py`: what gets saved, and the chat summaries
- `config/system_prompt.md`, `config/persona_examples.toml`, and PersonaConfig in `config.py`
- `scripts/tool_eval.py` and `memory_eval.py`, as the pattern for the new eval
- ADR-0007 to ADR-0011, and ROADMAP.md row 5d

## Build
1. **Turn type.** A small module, e.g. `backend/jarvis/brain/companion.py`, that decides whether a turn is companion chat and gives a mood: low, stressed, angry, happy or neutral.
   - Start with cheap, deterministic rules. Use the previous turns, so that "yeah, she said no" stays in companion mode.
   - Use a structured model call only if the eval shows the rules aren't enough. Measure the first-word delay it adds and report it.
   - A tool, search, file, integration or memory request always wins over companion mode. When unsure, treat it as a normal turn.
   - Handle negation, sarcasm, and Hinglish such as "yaar aaj ka din bekar tha".
2. **Tone.** On companion turns, add a short per-turn note, not a longer system prompt.
   - React to what I said before anything else. Match my energy.
   - Usually 1 to 4 sentences; longer when I ask for advice.
   - At most one question, and not in every reply.
   - Give a real opinion when asked for advice, and disagree kindly when needed.
   - No therapist phrases, no lists, no "As an AI", no repeating my words back.
   - Never invent a life, a body or past experiences for JARVIS. Never claim to know something about me that isn't in memory or this conversation.
   - Add 3 or 4 persona examples at most, and report how many tokens they add.
3. **Guards.** The fact guards must not block or bend a companion reply, for example by swapping an ordinary opinion for "You haven't told me that yet".
   - Keep the check against inventing facts about me.
   - A factual claim inside a companion chat still goes through the web path.
   - Don't weaken a guard for any other turn type.
4. **Privacy.**
   - Companion turns aren't saved to long-term memory automatically. "Remember ..." still saves.
   - Chat summaries leave out companion turns by default, including what I told JARVIS about other people.
   - Add a config setting, off by default, that allows saving them.
   - Never put the message text or the mood label in logs or the audit file. Counts only.
   - Say in the docs that the chat history itself is still stored on this laptop, as today.
5. **Safety.** If I seem to be in danger, or mention hurting myself:
   - drop the jokes and respond warmly and directly
   - encourage me to contact someone I trust
   - give the Indian emergency number 112 and Tele-MANAS 14416

   Check both numbers on official government pages first. Use fixed, tested text for the numbers, never model output. This must work offline.
6. **Errors.** If the companion or mood step fails, answer as a normal turn.

## Tests
- **Unit tests:** routing, mood, follow-up turns, negation, tool requests inside personal chat, the memory and summary rules, the safety reply, and the failure path.
- **`scripts/companion_eval.py`:** at least 40 offline prompts.
  - Cover small talk, a bad day, anger, good news, friend advice, a crush, Hinglish and multi-turn chats.
  - Include 12 look-alikes that must stay normal turns.
  - Use made-up people only.
  - Run it against the real local model with a temporary database, never my real one.
- **Check the replies for:** banned phrases, length, number of questions, invented facts about me, and wrong tool calls. Save the replies in a git-ignored file, and paste 12 varied ones in the report so a person can judge the tone.
- Run `tool_eval.py` and `memory_eval.py` before and after. Also run the full backend suite, the frontend tests, ruff and tsc.
- **Memory:** close nothing of mine. If committed memory is above 90% before the model loads, stop and tell me. When you're done, unload only qwen3:8b.

## Acceptance
- Look-alikes: 12 of 12 stay normal turns.
- Companion prompts: at least 90% routed correctly.
- 0 invented facts about me, 0 wrong tool calls, and 0 automatic saves from companion turns.
- The safety reply is correct every time.
- `tool_eval` and `memory_eval` are no worse than before.
- The first-word delay on normal turns grows by no more than 150 ms at the median.

## Docs
Write a new ADR with the next free number. Update ARCHITECTURE, SECURITY (the privacy rules), ROADMAP (split 5d into 5d.1 and 5d.2), PROJECT_STATUS and CHANGELOG.

## Report
- The branch and commits.
- Each acceptance line with its measured number.
- The 12 replies.
- What failed or wasn't tested.
- Anything I need to decide.

Don't start 5d.2.
