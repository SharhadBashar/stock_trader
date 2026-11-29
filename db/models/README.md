# conversations, messages, and agent_runs

These tables store a chat, the messages in it, and each time an agent ran.

## conversations

Each row is one chat. It belongs to one user. It has a title. Messages live in this chat.

| Column | Meaning |
| --- | --- |
| `id` | Unique id for this chat. |
| `user_id` | Which user owns this chat. Points to `users.id`. Required. |
| `title` | Name of the chat. Required. |
| `created_at` | When the chat was created. |
| `updated_at` | When the chat was last changed. |
| `archived_at` | When the chat was archived. Empty (`null`) if it is still open. |

## messages

Each row is one message in an agent run. It is either a **request** (sent to the model) or a **response** (returned by the model). The full message body is stored as JSON in `payload`.

| Column | Meaning |
| --- | --- |
| `id` | Unique id for this message. |
| `conversation_id` | Which chat this message is in. Points to `conversations.id`. |
| `run_id` | Which agent run this message belongs to. Points to `agent_runs.id`. |
| `position` | Order of this message inside that run. |
| `kind` | `request` or `response`. Nothing else is allowed. |
| `payload` | The full message as JSON. |
| `created_at` | When the row was saved (with timezone). |

Rules:

- A run cannot have two messages with the same `position`.
- If you delete a conversation, its messages are deleted too.
- If you delete an agent run, its messages are deleted too.

## agent_runs

Each row is one time an agent was started. That can be the main orchestrator, or a sub-agent it called.

`agent_runs` has no conversation column. You reach the chat through the trigger message: `agent_runs.message_id` → `messages.id` → `messages.conversation_id`.

| Column | Meaning |
| --- | --- |
| `id` | Unique id for this run. |
| `message_id` | The message that started this run. Points to `messages.id`. |
| `agent_name` | Which agent ran (for example `orchestrator` or `robinhood`). |
| `parent_tool_call_id` | Which tool call started this run. Empty (`null`) only for the main orchestrator run. |
| `status` | `running`, `completed`, `failed`, or `cancelled`. New runs start as `running`. |
| `created_at` | When the run was saved (with timezone). |

## How they connect

- A conversation has many messages (`messages.conversation_id`).
- Each message belongs to one agent run (`messages.run_id`).
- Each agent run points to the message that started it (`agent_runs.message_id`).
- So a run belongs to a conversation **through** that message.

The orchestrator run starts from the user's message.

A sub-agent run starts from the parent agent's **response** that called it. `parent_tool_call_id` says which tool call in that response started this run.

## How to find things

**All messages in a chat.** Filter `messages` by `conversation_id`.

**One agent's messages.** Filter `messages` by `run_id`. Sort by `position`.

**A run's parent.** Take `agent_runs.message_id`. Look up that row in `messages`. That message's `run_id` is the parent run.

**A run's chat.** Same lookup: the trigger message's `conversation_id`.

**Parallel sub-agents.** Find runs that share the same `message_id`. They ran at the same time from the same parent response. Their order is the tool-call order inside that message's `payload`.

## What is not stored

System prompts and agent instructions are **not** stored in these tables. Only request and response messages are saved.

## Saving messages and agent_runs

Those two tables point at each other:

- `messages.run_id` must be a real `agent_runs.id`
- `agent_runs.message_id` must be a real `messages.id`

Those foreign keys (rules that say "this id must exist in the other table") are **deferred**. That means they are checked at commit, not on each insert.

So you make both ids first. Then you save both rows in **one transaction**. At commit, both sides must exist.

The conversation row is saved first. Messages need a real `conversation_id`.

## Example

User asks: "How many Apple shares do I have?"

The orchestrator calls `robinhood` and `liquid` at the same time.

**conversations**

| id | user_id | title | archived_at |
| --- | --- | --- | --- |
| c1 | u1 | Apple shares | |

**agent_runs**

| id | message_id | agent_name | parent_tool_call_id | status |
| --- | --- | --- | --- | --- |
| r1 | m1 | orchestrator | | completed |
| r2 | m2 | robinhood | call_rh | completed |
| r3 | m2 | liquid | call_liq | completed |

**messages** (all have `conversation_id = c1`)

| id | run_id | position | kind | what it is |
| --- | --- | --- | --- | --- |
| m1 | r1 | 1 | request | user asks about Apple shares |
| m2 | r1 | 2 | response | orchestrator calls robinhood, then liquid |
| m3 | r2 | 1 | request | robinhood starts |
| m4 | r2 | 2 | response | robinhood answer |
| m5 | r3 | 1 | request | liquid starts |
| m6 | r3 | 2 | response | liquid answer |

- Chat messages: `conversation_id = c1`.
- Orchestrator messages: `run_id = r1`, order by `position` → m1, m2.
- Parent of robinhood (`r2`): `message_id` is m2, and m2's `run_id` is r1. Chat is still c1.
- Parallel sub-agents: r2 and r3 share `message_id` m2. robinhood is first because `call_rh` is first in m2's `payload`.
