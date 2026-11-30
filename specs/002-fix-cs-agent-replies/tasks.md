# Tasks: Fix CS AI Agent Repeated Replies (DeltaNet only)

All tasks: implementer Codex CLI. Tests first where marked [TDD]. New tests go in `tests/test_cs_agent_v2.py`.

## Phase 1 — Setup
- [ ] T001 Add `CS_AGENT_V2_TENANTS` to `config.py` and `cs_agent_v2_enabled(appmod, tenant_id)` to `cs_agent_tools.py` [TDD: id match, slug match case-insensitive, empty → False, other tenant → False]

## Phase 2 — US1 No identical replies (P1)
- [ ] T002 [TDD] Webhook: v2 tenants skip AI for reaction/sticker/unsupported/system (still stored in Inbox); non-v2 unchanged
- [ ] T003 [TDD] `_normalize_reply` + duplicate guard in `handle_whatsapp_cs_ai_reply` (v2): identical to last AI reply → not sent, conversation flagged for human
- [ ] T004 [TDD] Gemini retry once; one-time Lebanese fallback per session; generic catch-all/menu at most once per session; second failure → silent + flag
- [ ] T005 [TDD] Untranscribed voice note → one-time "please type it" message (v2)

## Phase 3 — US2 Memory (P1)
- [ ] T006 [TDD] `_v2_conversation_history` from Inbox (12 msgs, roles, staff prefix, oldest first, excludes current), fallback to logs; wired into Gemini call for v2
- [ ] T007 [TDD] System instruction v2 block: no re-greet after first turn, short replies, answer latest, no verbatim repeat

## Phase 4 — US3 Lebanese text & voice (P2)
- [ ] T008 Lebanese dialect guidance with do/don't examples in v2 prompt
- [ ] T009 v2 Lebanese rule-bot strings using tenant business name
- [ ] T010 [TDD] `_clean_for_speech`; voice input → voice-only reply, text only on TTS failure; text still recorded in Inbox

## Phase 5 — Polish
- [ ] T011 Full test suite green (`python -m pytest -q`); non-v2 tests unchanged
