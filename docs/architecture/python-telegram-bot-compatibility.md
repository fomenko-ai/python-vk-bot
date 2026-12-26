# python-telegram-bot design reference

The implemented-design overview comes first. Reference reviews then follow in reverse
chronological order by verification date; dates describe the individual review,
not a new verification of every linked source.

## Implemented design

| PTB | python-vk-bot | Compatibility | Difference |
| --- | --- | --- | --- |
| Application | Application | Responsibility | Awaitable runner; no event-loop ownership |
| Bot | Bot | Responsibility | Community token, VK methods and peer IDs |
| Update | Update with typed message/event objects | Conceptual | VK event_id, group_id, v; unknown events retained |
| Updater | LongPoll | Partial | VK key/server/ts and failed recovery |
| MessageHandler | MessageHandler | Conceptual | VK message_new; geo remains part of message |
| CallbackQueryHandler | MessageEventHandler | Different name | VK message_event is not a Telegram callback query |
| CallbackContext | Context | Partial | user_data, peer_data, bot_data; no Telegram chat aliases |
| filters | filters | Small subset | Text, location, regex and boolean composition |
| Error handlers | Application.add_error_handler | Partial | Error callback receives Context.error; failure still propagates |
| ConversationHandler | None | Deferred | Application state can implement simple levels |
| ApplicationBuilder | None | Deferred | Direct construction is sufficient |
| BaseUpdateProcessor | UpdateProcessor | Responsibility | Deferred dispatch callable; SDK bounds admission separately |
| Explicit Bot / ApplicationBuilder configuration | BotSettings plus explicit constructors | Deliberate extension | Optional use of environment-backed settings, not a builder |

Callback API is HTTP event delivery, distinct from an interactive message_event. Long
Poll and Callback feed the same validated update/dispatch pipeline but have different
acknowledgement and resource semantics. No Telegram transport, permission, keyboard,
or message identifier assumptions are copied. No PTB implementation code is copied.

## Public update processor

Reviewed on **2026-12-26** against stable **PTB 22.8**, identified by the
[stable BaseUpdateProcessor documentation](https://docs.python-telegram-bot.org/en/stable/telegram.ext.baseupdateprocessor.html)
and [Application documentation](https://docs.python-telegram-bot.org/en/stable/telegram.ext.application.html).
UpdateProcessor follows the separation between application ownership and pluggable event
scheduling, including initialize/shutdown. It is a structural protocol accepting an immutable
UpdateDispatch and a deferred dispatch callable. PTB accepts an awaitable and places a
semaphore around do_process_update. Here total admission is bounded by Application before
creating tasks; no SDK execution semaphore can consume dialog slots before user scheduling.
VK peers, internal-object scopes, completion receipts and Callback acknowledgement remain
native contracts. pre_stop is an Application hook for producer quiescence before draining;
post_stop remains at shutdown. These are deliberate lifecycle semantics, not PTB API aliases.
See [decision 0006](../decisions/0006-public-update-processor.md) and
[current contracts and migration](../development/event-processing.md).
These additions have focused network-free regression coverage; see the
[verification log](../development/verification.md#public-update-processor-version-0100-2026-12-26).

## HTTPX2 transport

Reviewed on **2026-11-26** against stable **PTB 22.8**, identified by its
[stable documentation](https://docs.python-telegram-bot.org/en/stable/).
PTB's [tagged dependencies](https://github.com/python-telegram-bot/python-telegram-bot/blob/v22.8/pyproject.toml)
still specify HTTPX; [issue 5258](https://github.com/python-telegram-bot/python-telegram-bot/issues/5258)
remains open. This review does not claim PTB has migrated to HTTPX2.

Main uses HTTPX2 as a deliberate implementation difference. Bot handles VK methods,
HTTPTransport owns or borrows one reusable async client, Application owns application
lifecycle, and LongPoll owns polling recovery. These responsibilities remain aligned
with the principles behind PTB's
[HTTPXRequest](https://docs.python-telegram-bot.org/en/v22.8/telegram.request.httpxrequest.html),
without copying its implementation or adding a request abstraction. Dependency
identity is not architectural compatibility. VK query keys, upload stages and
per-request community authorization remain VK-specific.

Client injection requires HTTPX2 types. See the
[migration contract and security details](../development/httpx2-migration.md) and
[decision 0005](../decisions/0005-httpx2-transport.md).

## Message send results

### Message lookup validation

Reviewed on **2026-11-26** against stable **PTB 22.8** using the
[Bot method reference](https://docs.python-telegram-bot.org/en/stable/telegram.bot.html).
PTB has no equivalent lookup by VK peer and conversation-scoped message ID.
Bot.get_message therefore retains VK's native identifiers and Message | None
contract. Validation stays local to this method: strict response count and
identifiers, confirmed absence only, and InvalidResponseError for unreliable
responses. Shared Message conversion rules and transport behavior are unchanged.

Rechecked on **2026-11-26** against stable **PTB 22.8**, identified by the
[stable Bot documentation](https://docs.python-telegram-bot.org/en/stable/telegram.bot.html):

- [Bot.send_message](https://docs.python-telegram-bot.org/en/v22.8/telegram.bot.html#telegram.Bot.send_message)
- [Bot.forward_message](https://docs.python-telegram-bot.org/en/v22.8/telegram.bot.html#telegram.Bot.forward_message)

PTB returns a Message from sending and forwarding. VK's peer_ids response contains
identifiers rather than a complete message, so send_message_and_get_ids and
forward_message_and_get_ids return MessageSendResult instead of fabricating a
Message or performing another request. The result distinguishes global and
conversation-scoped IDs; Telegram's chat/message ID semantics are not imported.
Forwarding accepts explicit source identifiers, with VK's native source peer and
conversation_message_ids serialized in forward. Models stay in models/api.py,
method orchestration stays in Bot, and transport/lifecycle contracts are unchanged.
See [current usage and stability](../../README.md#send-edit-and-forward-using-conversation-ids).

## Keyboard limits reference

Keyboard limits reviewed on **2026-11-16** against stable **PTB 22.8**, identified
by the [stable InlineKeyboardMarkup documentation](https://docs.python-telegram-bot.org/en/stable/telegram.inlinekeyboardmarkup.html).
The row-based button layout remains the conceptual reference. VK's own dimensions,
location/vkpay row rules and label policy are centralized in `python_vk_bot.limits`
and enforced by existing Pydantic models; no Telegram numeric limits are imported.
Keyboard JSON serialization rechecks mutable rows and raw dictionaries. No layout
builder or additional validator abstraction is introduced. See the
[keyboard validation contract](../development/keyboards.md#references-and-limits).

## Native buttons, event answers and HTTP delays

Rechecked on **2026-11-06** against stable **PTB 22.8**, identified by the
[stable documentation](https://docs.python-telegram-bot.org/en/stable/):

- [InlineKeyboardButton](https://docs.python-telegram-bot.org/en/stable/telegram.inlinekeyboardbutton.html)
- [KeyboardButton](https://docs.python-telegram-bot.org/en/stable/telegram.keyboardbutton.html)
- [CallbackQuery.answer](https://docs.python-telegram-bot.org/en/stable/telegram.callbackquery.html#telegram.CallbackQuery.answer)
- [RetryAfter](https://docs.python-telegram-bot.org/en/stable/telegram.error.html#telegram.error.RetryAfter)

OpenLinkButton and LocationButton follow the object-construction convenience of PTB's
URL and request_location buttons. VK uses one Keyboard with independent action types;
its location action has no label or color and lets the user choose a location.
These models extend decision 0003's private serialization implementation and existing
TypedButton union. Keyboard stays in models/messages.py. Raw dictionaries are retained.

ShowSnackbar is a focused outgoing Pydantic model in models/event_answers.py, encoded
at the Bot boundary. PTB's callback answer takes text directly and has no corresponding
ShowSnackbar model. This library exposes the VK event_data object without introducing
another handler, callback shortcut or generic action framework.

PTB RetryAfter reads Telegram Bot API parameters and exposes int/timedelta seconds.
HTTPError.retry_after here is float/None parsed from the HTTP Retry-After header in
the transport. It does not infer a delay from VK error 6 or schedule retries.
The existing polling recovery policy remains separate. These are protocol-specific
contracts, not a Telegram compatibility layer. See the [API contract](../development/api-compatibility.md)
and [keyboard API](../development/keyboards.md).

## Donut event handlers

Rechecked on **2026-11-04** against stable **PTB 22.8**, as identified by the
[stable documentation](https://docs.python-telegram-bot.org/en/stable/):

- [BaseHandler](https://docs.python-telegram-bot.org/en/stable/telegram.ext.basehandler.html)
- [Application source, handler groups](https://github.com/python-telegram-bot/python-telegram-bot/blob/v22.8/src/telegram/ext/_application.py)
- [TypeHandler](https://docs.python-telegram-bot.org/en/v22.8/telegram.ext.typehandler.html)
- [CallbackContext](https://docs.python-telegram-bot.org/en/v22.8/telegram.ext.callbackcontext.html)
- [Update](https://docs.python-telegram-bot.org/en/v22.8/telegram.update.html)
- [Filters source](https://github.com/python-telegram-bot/python-telegram-bot/blob/v22.8/src/telegram/ext/filters.py)

DonutSubscriptionHandler follows the specialized-handler pattern: select a validated
update and await the user's callback through the existing Handler. Group ordering and
first-match behavior remain owned by Application. TypeHandler routes Python types,
whereas DonutSubscriptionHandler selects VK event names within Update. The optional
event_types argument and existing predicate compose selection without another dispatcher.

The typed Update view and user_id-based Context follow the role of PTB's typed Update
fields and user context. VK Donut has no direct Telegram counterpart. Donut events have
no conversation identifier, so peer_id stays None. Filters use this library's synchronous
callable predicates and boolean composition; they do not implement PTB's data filters.
No Telegram payments, membership states or entitlement policy are mapped onto VK events.
These additions follow decisions 0001/0004 without changing transport or lifecycle contracts.
See the [current Donut API and stability contract](../development/donut.md).

## Unified queue and lifecycle reference

Rechecked on **2026-11-03** against stable **PTB 22.8**, confirmed by
[PyPI](https://pypi.org/project/python-telegram-bot/) and stable documentation:

- [Application](https://docs.python-telegram-bot.org/en/v22.8/telegram.ext.application.html)
- [TypeHandler](https://docs.python-telegram-bot.org/en/v22.8/telegram.ext.typehandler.html)
- [Custom events example](https://docs.python-telegram-bot.org/en/v22.8/examples.customwebhookbot.html)
- [Tagged Application source](https://github.com/python-telegram-bot/python-telegram-bot/blob/v22.8/src/telegram/ext/_application.py)

The user selected a unified FIFO for VK events, internal Python objects and managed-task
error callbacks. This historical reference is extended by decision 0006 above.
See [decision 0004](../decisions/0004-unified-event-queue.md),
[current contracts](../development/event-processing.md) and [verification](../development/verification.md).

| PTB mechanism | python-vk-bot contract | Material difference |
| --- | --- | --- |
| update_queue | Application-owned bounded UpdateQueue; put/put_nowait and size inspection | Producer facade, no public consumption/join; full put inside a handler raises QueueFull |
| process_update | Enqueue and wait for completion | Every call uses the FIFO; cancellation skips/cancels its own item |
| TypeHandler | isinstance or strict exact-type routing | Existing VK handlers/filters remain Update-only; no block=False |
| ApplicationHandlerStop | Successful stop of remaining groups | Successful VK event is deduplicated; stopping error callbacks does not suppress the original processing error |
| create_task | Owned coroutine; optional originating object; errors reported serially | Requires RUNNING; cancel_on_stop explicitly marks workers; no automatic adoption of external tasks |
| post_stop | Called by shutdown after stop and before closing Bot | Direct stop does not invoke it; full shutdown/context/ASGI lifecycle does, rather than only convenience runners |
| Context for arbitrary objects | Context.event, explicit user_id/peer_id admission scope | VK peer_data, no Telegram chat aliases or fabricated updates |

PTB's queue and background-task lifecycle are design references, not an implementation to
copy. This library keeps its consumer alive while owned producers finish publishing, then
closes admission and drains. Finite tasks must not rely on post_stop to terminate, and
handlers must not await tasks that require this same consumer for error reporting/results.
Callback authentication/confirmation and Long Poll cursor recovery stay transport-specific.
HTTP acknowledgement waits for dispatch, not just insertion into volatile memory.

## Keyboard API reference

Rechecked on **2026-11-02** against stable **PTB 22.8**:

- [Inline keyboard example](https://docs.python-telegram-bot.org/en/v22.8/examples.inlinekeyboard.html)
- [Ordinary keyboard example](https://docs.python-telegram-bot.org/en/v22.8/examples.conversationbot.html)
- [InlineKeyboardMarkup](https://docs.python-telegram-bot.org/en/v22.8/telegram.inlinekeyboardmarkup.html)

PTB's button objects arranged in rows inform TextButton and CallbackButton. VK's
Keyboard retains inline/one_time settings, action types, colors and JSON payload
semantics. ButtonColor and ButtonType are StrEnum values. Flat Pydantic constructors
serialize to VK action envelopes in JSON mode. Raw VK dictionaries remain accepted.
Callback buttons emit message_event rather than Telegram callback queries. No Telegram
callback-data cache, string keyboard shorthand or layout builder is implemented.
See the [keyboard contract](../development/keyboards.md) and
[decision](../decisions/0003-typed-keyboard-buttons.md).

## Media API

Rechecked on **2026-11-01** against stable **PTB 22.8**:

- [Bot media methods](https://docs.python-telegram-bot.org/en/v22.8/telegram.bot.html#telegram.Bot.edit_message_media)
- [InputMediaPhoto](https://docs.python-telegram-bot.org/en/v22.8/telegram.inputmediaphoto.html)
- [InputFile](https://docs.python-telegram-bot.org/en/v22.8/telegram.inputfile.html)
- [Delete message](https://docs.python-telegram-bot.org/en/v22.8/telegram.bot.html#telegram.Bot.delete_message)
- [Tagged Bot source](https://github.com/python-telegram-bot/python-telegram-bot/blob/v22.8/src/telegram/_bot.py)

PTB's file inputs and media-edit convenience inform the public API. VK keeps upload,
save and messaging separate: `upload_photo` / `upload_document` return VK attachments;
`edit_message_media` currently replaces photos and returns VK's boolean status, not a
Telegram Message. It accepts a saved photo or local file; no InputMedia hierarchy is
needed. Peer IDs, message IDs/cmid, caption-as-message and VK keyboards retain their
native meanings. Removal for recipients requires explicit `delete_for_all=True`.

Raw `Message.attachments` and additive typed views coexist. No Telegram file IDs,
album constraints, deletion windows or live-location behavior are inferred. See the
[media contracts and verification limits](../development/media-api.md).

Upload client defaults rechecked on **2026-11-01** against stable **PTB 22.8** and
its [HTTPXRequest reference](https://docs.python-telegram-bot.org/en/v22.8/telegram.request.httpxrequest.html).
PTB exposes HTTPX configuration through its request implementation. This library
borrows an AsyncClient with explicit ownership checks; VK's separate upload URLs
must retain their server-issued query parameters. Multipart uploads therefore reject
default client query parameters and Content-Type instead of rewriting a borrowed
client's settings. Typed attachment views deep-copy raw JSON, including unknown
nested fields; they remain independent snapshots rather than mutable message state.

## Framework reference

Verified on 2026-10-31 against stable documentation for **22.8** and its tagged source:

- [Application](https://docs.python-telegram-bot.org/en/stable/telegram.ext.application.html)
- [Tagged implementation](https://github.com/python-telegram-bot/python-telegram-bot/blob/v22.8/src/telegram/ext/_application.py)
- [Bot](https://docs.python-telegram-bot.org/en/stable/telegram.bot.html)
- [Handlers and filters](https://docs.python-telegram-bot.org/en/stable/telegram.ext.html)
- [ApplicationBuilder configuration](https://docs.python-telegram-bot.org/en/stable/telegram.ext.applicationbuilder.html)

PTB separates API methods in Bot from update retrieval in Updater and dispatch/lifecycle
in Application. Application initializes resources, starts processing, stops, then shuts
down. Its convenience runners also invoke lifecycle hooks. Handler groups are ordered;
the first matching handler in each group runs. Context exposes user/chat/bot state;
error callbacks receive processing exceptions. Conversation management is an additional
handler abstraction, not a requirement for ordinary dispatch. Async execution does not
itself make shared mutable state safe under concurrency.

Settings addition reviewed on 2026-10-31 against the same PTB 22.8 reference.
PTB's builder accepts token and request settings explicitly. BotSettings is our reusable
configuration-loading convenience, not a claimed PTB-equivalent class. It can be inherited
by user projects; creating clients and managing lifecycle remain separate responsibilities.
Loading follows [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/).
