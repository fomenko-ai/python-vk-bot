# Examples

Run these examples from the repository root on Python 3.9–3.14. Each script is a separate
application; start one at a time for the same community.

## Setup

Install the checkout and configure `VK_TOKEN` (a community token) and `VK_GROUP_ID`
(a positive community ID) in the environment:

```bash
uv sync --locked
```

`BotSettings` reads the environment at startup; it does not load `.env` automatically.
See [settings](../README.md#settings) for optional configuration and explicit dotenv use.

For the Long Poll examples, enable Bots Long Poll in the community settings and select
the events listed below. Use API version 5.199, matching the library's default.
The Callback example uses its own HTTP delivery setup instead.

| Example | Demonstrates | Events |
| --- | --- | --- |
| [echo.py](echo.py) | Text messages, filters and Long Poll lifecycle | `message_new` |
| [keyboards.py](keyboards.py) | Ordinary and inline keyboards, payloads and message editing | `message_new`, `message_event` |
| [interactive_map.py](interactive_map.py) | Photo upload and replacement with inline navigation | `message_new`, `message_event` |
| [callback.py](callback.py) | A Callback API receiver using an ASGI factory | `message_new` |
| [donut_subscriptions.py](donut_subscriptions.py) | Typed Donut notifications and a private `/donut` command | Five `donut_subscription_*` events and `message_new` |
| [dialog_processor.py](dialog_processor.py) | FIFO per dialog, round-robin scheduling and bounded concurrency through UpdateProcessor | `message_new` |
| [background_result.py](background_result.py) | Managed computation, TypeHandler and event dispatch stopping | `message_new` |

## Echo bot

```bash
uv run python examples/echo.py
```

Send a text message to the community. The bot replies with the same text. This is the
smallest example of `Application`, `BotSettings`, `MessageHandler` and `filters.TEXT`.

## Ordinary and inline keyboards

The example constructs Pydantic `TextButton`, `CallbackButton`, `OpenLinkButton` and
`LocationButton` objects and uses `ButtonColor` enum members for text/callback colors.
Dictionary payloads are JSON encoded by the library; callback answers use `ShowSnackbar`.
See the [keyboard API](../docs/development/keyboards.md) for model payloads and serialization.

```bash
uv run python examples/keyboards.py
```

- `/keyboard` opens a persistent ordinary keyboard with **Помощь**, **О боте** and
  **Скрыть клавиатуру**. Text buttons are handled through `MessageHandler`; actions are
  selected by their JSON `payload`, independently of the displayed label. Hiding sends
  an empty ordinary keyboard. Send `/keyboard` to show it again. A separate location
  button opens VK's location chooser; the selected location is sent to the chat.
- `/inline` sends a message with **Подтвердить** and **Отмена** callback buttons.
  `MessageEventHandler` acknowledges the click with a snackbar, then edits that message
  using `conversation_message_id`. Both buttons remain available for repeated use.
  A separate link button opens the VK bot documentation.

The example validates the payload namespace, structure and supported actions. Ordinary
message payloads are JSON strings; event payloads can also be objects. In a conversation,
any participant can change the inline selection: this demonstrates UI interaction,
without performing a privileged action or storing a confirmation workflow.

VK edit errors propagate through the application's error handling; there is no fallback
send. Running the example against a community is a live operation, not a unit test.

## Interactive map

```bash
uv run python examples/interactive_map.py
```

Send `/map`. The bot renders a synthetic PNG grid using the standard library, uploads
it and adds navigation and zoom buttons. Each click renders and uploads a replacement
photo, then edits the same message with an explicit caption and keyboard.

One active map per peer is stored in memory. Only its creator can navigate it, and a
lock serializes render/upload/edit operations. Restarting the process loses the state;
send `/map` again. The grid is a demonstration image, not geographical map data.

Actual photo replacement has not yet been verified against live VK. See the
[media guide](../docs/development/media-api.md) for limitations and the opt-in integration
test. Upload and edit are separate operations; a failed edit can leave an unused photo.

## Callback API receiver

Set `VK_CALLBACK_SECRET` and `VK_CALLBACK_CONFIRMATION` in addition to `VK_TOKEN` and
`VK_GROUP_ID`, then run:

```bash
uv run --extra callback uvicorn examples.callback:create_app --factory
```

Expose the application's `/callback` endpoint through your HTTPS deployment. Configure
that address, the same secret and the `message_new` event in the community's Callback
API settings. The confirmation value must match the code provided by VK.

The receiver echoes text messages. `CallbackSettings` extends `BotSettings` with the
required secret and confirmation fields, and the ASGI lifespan manages the application's
resources. See [Callback API](../README.md#callback-api) for delivery semantics.

## Donut subscription events

Use the same environment configuration as the Callback receiver above. Enable VK Donut
in the community and select `donut_subscription_create`, `donut_subscription_prolonged`,
`donut_subscription_cancelled`, `donut_subscription_expired`,
`donut_subscription_price_changed` and `message_new` in Callback API settings.

```bash
uv run --extra callback uvicorn examples.donut_subscriptions:create_app --factory
```

Configure the HTTPS `/callback` URL, matching secret and confirmation code. Send `/donut`
privately to the community to see the latest received event for your user. Event handling
does not send unsolicited messages. The remembered event is process-local and is not
evidence of current paid access; no history is recovered after a restart. See the
[Donut guide](../docs/development/donut.md) for complete setup and the public API.

## Background calculation

```bash
uv run python examples/background_result.py
```

Send `/background hello`. The command acknowledges the request, starts an owned finite
coroutine and raises ApplicationHandlerStop to skip later groups. The local coroutine
counts characters after a short asynchronous delay, then puts a BackgroundResult in the
same queue as incoming VK events. Its TypeHandler sends the result and updates peer_data.
The calculation uses no AI, speech models, database or broker. Running the full example
uses live VK for polling and messages; configure can also register the handlers on an
Application with a mocked Bot for offline verification.

The background coroutine never changes shared state directly. Queue admission does not
persist the job; restarts can lose it. Finite tasks are awaited on shutdown with the
consumer still active, but results not yet admitted when stop closes admission cannot
be published. Applications requiring final result publication during shutdown should
quiesce their producers in `pre_stop` before admission closes. See [queue and lifecycle contracts](../docs/development/event-processing.md).

## Dialog scheduling

```bash
uv run python examples/dialog_processor.py
```

Send messages to the community from different dialogs. The bot echoes each message.
`DialogProcessor` implements the public `UpdateProcessor` protocol and connects through
`Application(..., update_processor=DialogProcessor())`.

Events within one dialog run in FIFO order. Ready dialogs are selected in round-robin
order, with at most eight active dialogs by default. Waiting events in an active dialog
do not occupy additional execution slots, so other ready dialogs can start. Change
`max_active_dialogs` when constructing the processor to adjust its execution limit.

The example groups events by `peer_id`, falls back to `user_id`, and treats events without
either scope independently. These keys are application policy. SDK admission separately
limits all accepted unfinished events with `max_in_flight_updates=256`; moving an event
into the processor does not release that capacity.

Shared `bot_data` and user state accessed from different dialogs still require application
synchronization. Queues are in memory, and running the script uses live VK for polling and
replies. See [the processor and lifecycle contracts](../docs/development/event-processing.md).
