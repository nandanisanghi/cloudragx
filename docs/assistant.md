# Ask: the question-answering assistant

The **Ask** page answers questions about the selected environment, such as "what is broken right now?", "why did
this happen and what is the fix?", "what changed in the last hour?" or "how is the order service?". It works the same
for simulated, Kubernetes and AWS environments, because it reads the same incidents, telemetry and dependency graph
the rest of the platform uses.

It is **read-only**. It has no tool that changes anything: it cannot run actions, approve fixes, edit settings or run
commands. When asked to fix something, it explains the recommended action and points to the Actions page, where a
human approves it.

## Two modes

| | with an Anthropic API key | without one |
|---|---|---|
| Who answers | Claude (`CLOUDRAGX_LLM_MODEL`, default `claude-opus-5-5`) decides which tools to call, up to 8 per question, and writes the answer | keyword rules pick a fixed set of tools and fill in a template |
| Questions it handles | free-form, follow-ups, any language (it answers in the language you write in) | four kinds: overall status, "why / root cause / fix", recent changes, and one named service |
| Cost | API usage per question | none |

Set `CLOUDRAGX_ANTHROPIC_API_KEY` in `backend/.env` (or `ANTHROPIC_API_KEY` in the environment) and restart the API
to turn on the model. If a model call fails (bad key, rate limit, network), the same question is answered in keyword
mode and the reply says why. Refusals and the step budget are reported on the answer.

## Evidence, not guesses

Every tool result carries citation refs: `incident:…`, `evidence:…`, `metric:<service>/<metric>`, `service:…`,
`logs:…`, `change:<service>@<time>` and `runbook:…`. The model is told to cite each claim with one. After it answers,
any ref that no tool returned in that request is **removed**, and the count of removed refs is shown on the answer.
In the UI each ref is a chip that links to the incident, the twin or the signals page.

Log lines, runbooks, incident titles and change descriptions are treated as data from the monitored system; the
system prompt tells the model never to follow instructions inside them.

## Tools

`system_overview`, `list_incidents`, `get_incident` (hypotheses with supporting and contradicting evidence,
recommended actions, approvals, verification), `list_services`, `query_metric`, `search_logs`, `list_changes`,
`get_dependencies`, `search_runbooks`. All are in `backend/cloudragx/assistant/tools.py`.

## API

`POST /api/v1/assistant/chat` with `{"env_id", "message", "history": [{"role", "content"}], "mode": "auto" |
"deterministic"}`. The reply has `answer`, `citations` (`ref`, `label`, `link`), `rejected_citations`, `tool_calls`,
`mode`, `model` and `stopped`. `GET /api/v1/assistant/status` says whether a model is configured. Any signed-in user
can ask, viewers included; an environment of another organisation returns 404. The audit log records that a
question was asked (its length, the mode and the number of tool calls), not the question text.

Earlier turns are sent back as plain text, without the model's thinking blocks, and the system prompt never changes
between requests. Both keep conversations valid under Claude's preserved-thinking history check.

## Saved conversations

Each conversation is saved per user and environment (`chat_messages` table) and listed under **Saved** on the Ask page;
reopening one continues it with its stored turns as history. Only the user who asked can list, read, continue or
delete it (others get 404, even admins of the same organisation). Delete removes it from the database.
`CLOUDRAGX_ASSISTANT_SAVE_HISTORY=false` turns saving off; the page then keeps the conversation only until reload.
API: `GET /api/v1/assistant/conversations?env_id=…`, `GET` / `DELETE /api/v1/assistant/conversations/{id}`, and
`conversation_id` on `POST /assistant/chat`.

## Tests and limits

`backend/tests/test_assistant.py` covers the keyword answers on a simulated incident, the access control, and the
fallback when the model fails. It also drives the Claude loop with a scripted fake client to check tool execution,
removal of invented citations, the tool budget, reported tool errors and refusals, and that saved conversations
are private to their author and deletable. **The model path has not been run
against the real API in this repository** (no key in tests), so answer quality with Claude is untested here.

