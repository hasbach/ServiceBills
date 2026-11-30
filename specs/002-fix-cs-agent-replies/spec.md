# Feature Specification: Fix CS AI Agent Repeated Replies and Lebanese Arabic Quality

**Feature Branch**: `fix/cs-agent-and-collector-payments`

**Created**: 2026-12-01

**Status**: Draft

**Input**: User description: "Fix agent replies of DeltaNet tenant: it keeps sending the same message again and again and it is not interactive; also the Arabic Lebanese speech is very bad."

## User Scenarios & Testing *(mandatory)*

### User Story 1 - No more identical replies on repeat (Priority: P1)

A customer chats with Yara (the WhatsApp support agent) on WhatsApp. Today, whenever the smart model fails, gets a voice note it could not transcribe, or receives a reaction/sticker, the customer receives the same canned paragraph again and again. After this fix, the agent never sends the same canned text twice in a row in a conversation; when it truly cannot help, it says so once, briefly, and flags the conversation for a human in the admin Inbox.

**Why this priority**: This is the visible failure the owner reported; it makes the business look broken.

**Independent Test**: Send several unmatched / failing messages in a row in a test conversation and confirm that at most one fallback text is sent and the conversation is flagged for a human.

**Acceptance Scenarios**:

1. **Given** the smart model is unavailable, **When** the customer sends 3 different messages in a row, **Then** the customer receives at most one generic "a colleague will follow up" style fallback and the Inbox conversation is flagged as needing a human.
2. **Given** the customer reacts with an emoji to the agent's message, **When** the reaction arrives, **Then** no reply is sent.
3. **Given** the customer sends a sticker, **When** it arrives, **Then** no reply is sent.
4. **Given** the agent's generated reply is identical (ignoring spacing/punctuation) to the last reply it sent in this conversation, **When** it is about to send it, **Then** it does not send the duplicate and flags the conversation for a human instead.

---

### User Story 2 - Interactive conversation with memory (Priority: P1)

The agent remembers what was said earlier in the conversation (including what a human staff member typed from the Inbox), does not re-greet or repeat the menu mid-conversation, and answers the customer's actual question.

**Why this priority**: "Not interactive" is the second half of the complaint; without memory the model restarts every turn.

**Independent Test**: Hold a 6-turn conversation; verify the model receives the earlier turns and does not greet again after the first turn.

**Acceptance Scenarios**:

1. **Given** a conversation of 8 previous messages, **When** a new message arrives, **Then** the model is given at least the last 12 messages (customer, agent, and staff) in order with correct speaker roles.
2. **Given** the agent already greeted in this conversation in the last 30 minutes, **When** the customer writes again, **Then** the reply does not open with a greeting or repeat the service menu.
3. **Given** a staff member replied manually from the Inbox, **When** the customer replies, **Then** the agent sees that staff reply as part of the history.

---

### User Story 3 - Natural Lebanese Arabic in text and voice (Priority: P2)

Text replies are written in natural, short, spoken Lebanese Arabic (not Modern Standard Arabic), and voice replies sound natural: no URLs, ticket lines, emojis or markdown read aloud.

**Why this priority**: Quality issue reported by owner; important but secondary to the broken behaviour.

**Independent Test**: Inspect the instructions given to the model and the rule-based fallback texts; send a voice note and confirm the spoken text is cleaned.

**Acceptance Scenarios**:

1. **Given** a customer writes in Lebanese Arabic, **When** the agent replies, **Then** the instructions it follows include Lebanese style guidance with examples (e.g. "شو", "هلق", "بدك", "منيح", "ما في مشكلة") and forbid formal MSA phrasing ("يرجى", "سوف", "حضرتكم").
2. **Given** a fallback rule-based reply, **When** it is sent, **Then** it is in Lebanese dialect and uses the tenant's business name rather than a hard-coded name.
3. **Given** the customer sent a voice note, **When** the agent replies, **Then** it replies with a voice note only (text is sent only if voice generation fails), so the customer does not get the same message twice.
4. **Given** the reply contains a URL, a ticket-number line, emojis or markdown, **When** it is converted to speech, **Then** those are removed or replaced with speakable words before synthesis.

### Edge Cases

- Voice note that cannot be transcribed: agent asks once, in Lebanese, to send it as text ("ما قدرت إسمع الرسالة منيح، فيك تكتبلي ياها؟"); a second failure in a row does not repeat it — flags for a human instead.
- Smart model errors transiently: retried once before falling back.
- Customer sends the exact same text twice: the agent may answer, but must not send a reply identical to its previous one.
- Images / documents / locations: agent replies once acknowledging receipt (not the generic menu); repeated media do not trigger repeated acknowledgements.
- Conversation paused or auto-reply off: unchanged (no reply).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: System MUST NOT send an AI reply for WhatsApp reaction, sticker, or unsupported/system message types.
- **FR-002**: System MUST NOT send an outgoing AI text that is identical (after normalising whitespace, punctuation and digits) to the previous AI reply in the same conversation; instead it MUST flag the conversation for a human.
- **FR-003**: When the smart model fails, the system MUST retry once; if it still fails, it MUST send at most one short Lebanese "a colleague will get back to you" message per conversation until a human or a successful AI reply intervenes, and flag the conversation for a human.
- **FR-004**: The rule-based keyword bot MAY still answer specific intents (balance, renewal, outage) when the smart model is unavailable, but its generic catch-all/menu reply MUST NOT be sent more than once per conversation session.
- **FR-005**: The model MUST receive at least the last 12 conversation messages, including staff replies sent from the Inbox, with correct speaker roles, oldest first.
- **FR-006**: The model instructions MUST tell it not to greet again or repeat the menu after the first turn, to answer the latest message directly, and to keep replies short (≤ 3 short sentences unless listing data).
- **FR-007**: The model instructions MUST contain explicit Lebanese dialect guidance with do/don't examples.
- **FR-008**: All rule-based fallback texts MUST be in Lebanese dialect and use the tenant's business name.
- **FR-009**: When the customer sent a voice note and voice synthesis succeeds, the system MUST send only the voice reply; it MUST send the text reply only if synthesis fails. The text is still recorded in the Inbox.
- **FR-010**: Text sent to voice synthesis MUST be stripped of URLs, emojis, markdown symbols and the ticket-number line.
- **FR-011**: Failed voice transcription MUST produce a one-time Lebanese request to type the message, not the generic menu.
- **FR-000 (scope gate)**: ALL behaviour changes in this spec (FR-001..FR-011) MUST apply ONLY to tenants listed in a server setting `CS_AGENT_V2_TENANTS` (comma-separated tenant ids or slugs, case-insensitive, empty = no tenant). It will be set to the DeltaNet tenant. Every other tenant MUST keep today's agent behaviour byte-for-byte.
- **FR-012**: Existing behaviours MUST be preserved: duplicate-webhook protection, pause/auto-reply switches, handoff-claim ticket guard, tenant isolation of settings and caches.

### Key Entities

- **Conversation history**: the ordered set of customer, AI and staff messages for one customer phone in one tenant.
- **Agent session**: the active support session per customer; tracks whether the greeting/menu or the fallback was already sent.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: In a scripted test of 5 consecutive messages with the smart model disabled, the customer receives no two identical replies.
- **SC-002**: Reactions and stickers produce zero replies.
- **SC-003**: Customers who send a voice note receive exactly one reply message per incoming voice note.
- **SC-004**: The owner, reviewing 10 real replies after deployment, judges them as natural Lebanese Arabic (owner sign-off).
- **SC-005**: All existing CS-agent and Inbox tests continue to pass.

## Assumptions

- Owner decision (2026-12-01): the AI-agent changes are for the DeltaNet tenant only; the collector change (spec 003) is for all tenants.

- The DeltaNet tenant has (or will have) a Gemini key configured; the exact production failure cause was not verified from logs, so all likely causes found in code are addressed.
- Voice synthesis voice/model selection is left as configured by the tenant; only the text fed into it is cleaned.
- "Flag for a human" reuses the existing Inbox needs-attention / ai_failed flag; no new UI.
