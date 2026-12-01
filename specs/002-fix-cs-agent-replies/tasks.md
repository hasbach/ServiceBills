# Tasks: Fix CS AI Agent Repeated Replies

All tasks: implementer Codex CLI. Tests first where marked [TDD]. New tests go in `tests/test_cs_agent_v2.py`.

## Phase 1 — Setup
- [ ] T001 Remove the per-tenant gate and use the improved behavior for all tenants with the CS agent activated (FR-000).

## Phase 2 — US1 No identical replies (P1)
- [ ] T002 [TDD] Webhook: when the AI would run, skip AI for reaction/sticker/unsupported/system (still stored in Inbox)
- [ ] T003 [TDD] `_normalize_reply` + duplicate guard in `handle_whatsapp_cs_ai_reply`: identical to last AI reply → not sent, conversation flagged for human
- [ ] T004 [TDD] Gemini retry once; one-time Lebanese fallback per session; generic catch-all/menu at most once per session; second failure → silent + flag
- [ ] T005 [TDD] Untranscribed voice note → one-time "please type it" message

## Phase 3 — US2 Memory (P1)
- [ ] T006 [TDD] `_conversation_history` from Inbox (12 msgs, roles, staff prefix, oldest first, excludes current), fallback to logs; wired into Gemini call
- [ ] T007 [TDD] System instruction: no re-greet after first turn, short replies, answer latest, no verbatim repeat

## Phase 4 — US3 Lebanese text & voice (P2)
- [ ] T008 Lebanese dialect guidance with do/don't examples in the prompt
- [ ] T009 Lebanese rule-bot strings using tenant business name
- [ ] T010 [TDD] `_clean_for_speech`; voice input → voice-only reply, text only on TTS failure; transcript recorded on the Inbox audio entry

## Phase 5 — Polish
- [ ] T011 Full test suite green (`python -m pytest -q`)
