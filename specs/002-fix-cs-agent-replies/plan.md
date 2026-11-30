# Implementation Plan: Fix CS AI Agent Repeated Replies (DeltaNet only)

**Spec**: [spec.md](spec.md) | **Date**: 2026-12-01 | **Implementer**: Codex CLI (orchestrated/reviewed by Claude)

## Technical Context

- Python 3 / Flask monolith. Agent code in `cs_agent_tools.py`; WhatsApp webhook in `app.py` (~line 12280-12450, `msg_text` building at ~12296, background `_run_ai_reply` at ~12432); Inbox in `whatsapp_inbox.py` (`record_ai_reply`, `after_ai_reply`, `WhatsAppMessage` table).
- Smart model: Gemini via `query_gemini_agent` (cs_agent_tools.py:1650), system prompt `_build_gemini_system_instruction` (1586). Rule bot: `process_customer_message_ai` (1972). Orchestrator: `handle_whatsapp_cs_ai_reply` (2249); history query `.limit(4)` at 2327; Gemini history slice `[-4:]` (~1697-1703).
- TTS: `synthesize_speech_elevenlabs` (1248). STT failure leaves `"[AUDIO message received]"`.
- Tests: pytest, `tests/test_cs_agent_tools.py`, `tests/test_cs_agent_gemini_brain.py`, `tests/test_whatsapp_inbox_*.py`.

## Design

1. **Gate** — `config.py`: `CS_AGENT_V2_TENANTS = os.environ.get("CS_AGENT_V2_TENANTS", "")`. `cs_agent_tools.cs_agent_v2_enabled(appmod, tenant_id) -> bool`: matches tenant id or slug (case-insensitive, trimmed); empty list → False. Every change below is wrapped in `if v2:`; the non-v2 path stays identical.
2. **Skip non-conversational types (FR-001)** — in the webhook, for v2 tenants, `reaction`, `sticker`, `unsupported`, `system`, `ephemeral` messages are still recorded in the Inbox but do not start `_run_ai_reply`.
3. **History (FR-005)** — new helper `_v2_conversation_history(appmod, tenant_id, phone, limit=12)` built from the Inbox `WhatsAppMessage` table (direction in = user; out from AI or staff = model; staff text prefixed "[موظف]: "), oldest first, excluding the current incoming message. Fall back to `CSAgentMessageLog` (limit 12) if the Inbox has no rows. Passed to Gemini instead of the 4-item slice.
4. **Prompt (FR-006, FR-007)** — v2 appends a Lebanese style block to the system instruction: dialect do/don't examples, ≤3 short sentences, no re-greeting/menu after first turn (pass `is_first_turn`), answer the latest message, never repeat the previous reply verbatim, no markdown.
5. **Retry + fallback (FR-003, FR-004, FR-011)** — v2: on Gemini `None`/exception, retry once. If still none: if the message was an untranscribed voice note → one-time "ما قدرت إسمع الرسالة منيح، فيك تكتبلي ياها؟"; else rule bot may answer specific intents, but its generic catch-all/menu is replaced by one-time "ثواني، رح خلّي حدا من الفريق يرجعلك." Once-per-session tracked via the agent session (a small JSON/flag field if present, else by checking the last AI reply text in logs — prefer no migration). Repeat case → send nothing, flag `ai_failed`/needs-human via `after_ai_reply`.
6. **Duplicate guard (FR-002)** — `_normalize_reply(text)` (strip whitespace, punctuation, digits, tatweel, emojis); if equal to the last outgoing AI reply in this conversation → do not send, flag for human.
7. **Lebanese rule-bot texts (FR-008)** — v2-only Lebanese variants of rule-bot strings using `tenant.business_name`/company name instead of hard-coded "DeltaNet".
8. **Voice (FR-009, FR-010)** — v2 + voice input: synthesize first; if audio sent OK, skip the text send (still record text in Inbox via `record_ai_reply`); else send text. `_clean_for_speech(text)`: remove URLs, emojis, markdown `*_#~\``, the "رقم تذكرة المتابعة" line, collapse newlines.

## Constitution Check

Constitution is unfilled template — no gates. Project conventions: tenant isolation, tests for every behaviour, no migrations unless needed (generate random alembic ids + single head if one is added).

## Risks

- Gate mis-set → DeltaNet unchanged. Mitigated by owner setting env var; tests cover both paths.
- Production root cause unverified; all code-level causes addressed.
