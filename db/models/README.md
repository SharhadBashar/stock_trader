# messages and agent_runs

These two tables store what agents said and did in a chat.

A **conversation** is one chat. Every message belongs to one conversation (`conversation_id`). If you delete a conversation, its messages are deleted too. `agent_runs` has no conversation column. You reach the chat through the message that started the run.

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
- If you delete an agent run, its messages are deleted too.

## agent_runs

Each row is one time an agent was started. That can be the main orchestrator, or a sub-agent it called.

| Column | Meaning |
| --- | --- |
| `id` | Unique id for this run. |
| `message_id` | The message that started this run. Points to `messages.id`. |
| `agent_name` | Which agent ran (for example `orchestrator` or `robinhood`). |
| `parent_tool_call_id` | Which tool call started this run. Empty (`null`) only for the main orchestrator run. |
| `status` | `running`, `completed`, `failed`, or `cancelled`. New runs start as `running`. |
| `created_at` | When the run was saved (with timezone). |

## How they connect

- A conversation has many messages.
- Each message belongs to one agent run (`messages.run_id`).
- Each agent run points to the message that started it (`agent_runs.message_id`).

The orchestrator run starts from the user's message.

A sub-agent run starts from the parent agent's **response** that called it. `parent_tool_call_id` says which tool call in that response started this run.

## How to find things

**One agent's messages.** Filter `messages` by `run_id`. Sort by `position`.

**A run's parent.** Take `agent_runs.message_id`. Look up that row in `messages`. That message's `run_id` is the parent run.

**Parallel sub-agents.** Find runs that share the same `message_id`. They ran at the same time from the same parent response. Their order is the tool-call order inside that message's `payload`.

## What is not stored

System prompts and agent instructions are **not** stored in these tables. Only request and response messages are saved.

## Saving both tables

The two tables point at each other:

- `messages.run_id` must be a real `agent_runs.id`
- `agent_runs.message_id` must be a real `messages.id`

Those foreign keys (rules that say "this id must exist in the other table") are **deferred**. That means they are checked at commit, not on each insert.

So you make both ids first. Then you save both rows in **one transaction**. At commit, both sides must exist.

## Example

User asks: "How many Apple shares do I have?"

The orchestrator calls `robinhood` and `liquid` at the same time.

**agent_runs**

| id | message_id | agent_name | parent_tool_call_id | status |
| --- | --- | --- | --- | --- |
| r1 | m1 | orchestrator | | completed |
| r2 | m2 | robinhood | call_rh | completed |
| r3 | m2 | liquid | call_liq | completed |

**messages** (all in the same conversation)

| id | run_id | position | kind | what it is |
| --- | --- | --- | --- | --- |
| m1 | r1 | 1 | request | user asks about Apple shares |
| m2 | r1 | 2 | response | orchestrator calls robinhood, then liquid |
| m3 | r2 | 1 | request | robinhood starts |
| m4 | r2 | 2 | response | robinhood answer |
| m5 | r3 | 1 | request | liquid starts |
| m6 | r3 | 2 | response | liquid answer |

- Orchestrator messages: `run_id = r1`, order by `position` → m1, m2.
- Parent of robinhood (`r2`): `message_id` is m2, and m2's `run_id` is r1.
- Parallel sub-agents: r2 and r3 share `message_id` m2. robinhood is first because `call_rh` is first in m2's `payload`.
