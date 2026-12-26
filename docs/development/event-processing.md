# Event processing and background tasks

The public entry points are Application, UpdateQueue, UpdateProcessor, UpdateDispatch,
ProcessingStats, TypeHandler, ApplicationHandlerStop and Context.event. The processor
and lifecycle contracts have network-free regression coverage. See the
[verification log](verification.md#public-update-processor-version-0100-2026-12-26)
for checks and their limits.

## Admission and scheduling

Application owns one event admission path. Without update_processor, dispatch remains
sequential in successful admission order. With a custom processor, Application starts
bounded processing tasks and the processor selects dispatch order and concurrency.
Managed-task error notifications use the same path. Waiting producers have no separate
ordering guarantee. These limits are local policy, not VK API limits:

- max_in_flight_updates defaults to 256 and limits all accepted unfinished events:
  the SDK queue, waiting inside the processor, and active events including error handling
  and cancellation cleanup. Acceptance reserves capacity before creating a processing task.
  Moving to the processor or starting dispatch never releases this reservation.
- update_queue_size defaults to 256 and additionally limits pending events, including
  events already waiting in the processor. Starting dispatch releases pending capacity.
- Both limits must be positive. External put waits when either is reached; put_nowait
  raises asyncio.QueueFull. The processor separately limits active dialogs.

`await application.process_update(event)` inserts an event and waits for its dispatch.
It returns True after success or False for an already processed VK event. Handler errors
are reported and propagate to the caller. Cancelling this call skips its queued event
or cancels and awaits the active handler; other events continue normally.

`application.update_queue` is an application-owned UpdateQueue producer interface:

| Operation | Behavior |
| --- | --- |
| `await put(event, user_id=None, peer_id=None)` | Wait for capacity, then return after insertion |
| `put_nowait(event, user_id=None, peer_id=None)` | Insert immediately or raise asyncio.QueueFull |
| `qsize()`, `empty()`, `maxsize` | Pending count/limit, including processor waiting; excludes active events |
| `full()` | Either the pending limit or total in-flight limit prevents acceptance |

There is no public get, task_done, join or shutdown: Application owns consumption and
completion. Constructing or replacing a separate UpdateQueue is not a supported way to
feed an Application. The property is read-only. Reacquire it after restarting the lifecycle;
references to the closed queue from a previous run reject new events.

In a handler, put raises QueueFull if full, instead of waiting for the consumer that is
awaiting that handler. Recursive process_update is rejected with LifecycleError. Do not
wait for an event's result from its own handler, including indirectly through another task.

Admission before start and after shutdown raises LifecycleError. At the stop request,
external admission stops immediately and blocked producers wake. Already active handlers
and registered managed tasks can still submit until pre_stop finishes. Handlers that
start during draining have no such privilege. The hook itself is not a producer.
Admission closes in finally even if pre_stop fails. All still-blocked producers wake and
receive LifecycleError if their event was not accepted. Accepted events drain but can no
longer submit more work. No new managed tasks are admitted after stop begins.

All operations belong to the application's event loop; the queue is not thread-safe.
Capacity does not limit the number of producer coroutines or tasks the caller creates.

## VK delivery

Callback authenticates group/secret and handles confirmation before entering the queue.
It waits for process_update before returning `ok`. Its HTTP timeout covers waiting for
queue capacity, queued time and handler execution. A timeout cancels the corresponding
queued/active event and awaits cooperative cleanup. Handler failure still returns an HTTP
error, permitting retry. Repeated cancellation does not abandon active handler cleanup.

Long Poll keeps its acquisition, cursor advancement and reconnection behavior. Sequential
mode awaits each event; custom-processor mode waits only for bounded admission and continues
reading. Application observes each result/error; one handler failure does not stop polling.
Graceful stop interrupts idle polling and drains accepted work. Runner cancellation cancels
its current sequential receipt; processor-mode events already accepted remain SDK-owned.
The ASGI server owns its listener and lifetime: stopping Application does not stop the
server. Use one transport mode per Application instance.

Every Update is checked for the configured group, including direct queue insertion.
An in-flight event ID has a shared completion: duplicate arrivals wait for the original,
then return False after success or receive its failure. Cancelling a duplicate does not
cancel the original. Duplicate receipts also consume bounded admission capacity.
Cached event IDs represent successful processing only. Failed/cancelled processing is not intentionally cached; handlers
must cooperate with cancellation rather than suppress it and return success.

Internal Python objects, including plain dictionaries, are not parsed into VK Updates and
never enter VK deduplication. Direct Python admission is trusted application code and is
not a substitute for Callback authentication.

## Handlers and state

Numeric groups run in ascending order; only the first matching handler in each group runs.
Handler, MessageHandler, MessageEventHandler, CommandHandler and filters receive only
Update objects. TypeHandler accepts any chosen type, including Update:

```python
application.add_handler(TypeHandler(BackgroundResult, handle_result))
application.add_handler(TypeHandler(Update, inspect_vk_event), group=-1)
```

Matching uses isinstance by default; strict=True matches only the exact type. Callbacks
are always awaited. Groups within one event run sequentially; a custom processor can
allow independent events to execute concurrently. There is no block=False mode.

Context.event holds the current Python object. VK state scopes come from Update.user_id
and Update.peer_id; overriding them during insertion is rejected. Internal events have
temporary empty user_data/peer_data unless insertion explicitly supplies those identifiers.
Context.bot_data is shared. An internal object is not inspected for attributes that happen
to be named user_id or peer_id. All state is process-local and remains caller-managed.

Raise ApplicationHandlerStop from a handler to stop remaining groups successfully. For a
VK event this still records successful deduplication. From an error callback it stops the
remaining error callbacks, but the original failure still propagates to process_update;
it does not acknowledge a failed VK event as successful. In a background coroutine it is
an ordinary task failure and cannot stop an unrelated or completed dispatch. In lifecycle
hooks it is an ordinary hook failure with the usual cleanup path.

Error callbacks retain `(Update | None, Context)`. An internal event supplies None as the
first argument and its object in Context.event. Context.error holds the exception. A failed
queued event is reported once and the consumer continues, without retry. Library logs
include exception types, not payloads or exception text.

## Managed tasks

```python
task = application.create_task(compute_and_enqueue(), update=source_update, name="compute")
worker = application.create_task(worker_loop(), name="worker", cancel_on_stop=True)
```

The method accepts a coroutine and returns an asyncio.Task with its result/exception.
Only RUNNING admits tasks. Calls before start, from post_init, during stop or after
shutdown raise LifecycleError and close the rejected coroutine without running it.
To start a worker at application startup, use the body of async with or explicit
initialize/start. No implicit services or worker processes are launched.

Ordinary errors are submitted through the same processor and retained on the returned
Task. The optional update argument is the originating object; absent or internal origins
give error callbacks a None first argument. Internal task origins have no automatic
user/peer scopes. CancelledError is not reported as an error. The Application retains
tasks until completion and retrieves exceptions to avoid unobserved-task warnings.

Default tasks must be finite: stop awaits them with the consumer still alive. Workers
marked cancel_on_stop receive cancel after pre_stop and admission closure; their finally
blocks are awaited but cannot enqueue more events. To publish final results, coordinate
producer completion in pre_stop before admission closes. A caller can
also cancel the returned Task itself. Tasks spawned separately with asyncio.create_task
are owned by their creator, not automatically adopted by Application.

Background coroutines must not directly mutate shared Context state. Publish a result and
update state in its TypeHandler. Do not await a managed task from a handler if it can need
queue capacity, dispatch or error callbacks: the consumer is awaiting that handler.
In particular, even a task failure needs the consumer to finish error reporting.

## Public processor contract

Implement UpdateProcessor structurally; inheritance is optional:

```python
async def initialize(self) -> None: ...
async def process_update(
    self, event: UpdateDispatch, dispatch: Callable[[], Awaitable[bool]]
) -> bool: ...
async def shutdown(self) -> None: ...
```

Pass one processor to one Application using update_processor=. Do not share it between
applications. The processor calls dispatch exactly once and awaits its real result;
it must not retain the callback or leave child dispatch tasks running after completion.
The SDK rejects skipped/repeated dispatch and premature completion, and cancels/awaits
an unfinished owned dispatch on failure. Processor exceptions use existing error handlers.
The processor must cooperate with cancellation, remove queued work and await its child tasks.
Dispatch failures cannot be converted into successful acknowledgements by the processor.

UpdateDispatch is an immutable dataclass with event, group_id, user_id, peer_id, event_id
and received_at. VK scopes come from Update; internal scopes come from explicit admission
arguments. Background error notifications preserve the originating event. received_at is
the event loop's monotonic time of successful acceptance; capacity waiting before acceptance
is excluded. This scheduling description is distinct from the handler Context.

Application.processing_stats returns one immutable ProcessingStats snapshot:

- pending: accepted events whose dispatch has not begun;
- active: dispatch has begun and the event has not finished, including cleanup;
- in_flight: pending + active.

Dispatch invocation marks the transition to active, rather than processor entry. Measure
execution start with loop.time() immediately before awaiting dispatch in a wrapper. An
in-flight duplicate waiting for its original remains pending. Separate dispatch tasks carry
independent execution context. Shared bot_data and cross-peer user_data still require
application synchronization. The SDK supplies no dialog-key or business-state policy.
See [the round-robin dialog processor](../../examples/dialog_processor.py).

## Lifecycle and cleanup

1. initialize initializes Bot, initializes the processor, then calls post_init.
2. start opens admission and starts the consumer.
3. stop immediately stops external intake and new managed-task registration.
4. A dedicated coordinator calls optional async pre_stop(application) once per started cycle.
5. In finally, admission closes and blocked producers wake, including when the hook fails.
6. Cancel-on-stop workers are cancelled; managed tasks and all accepted events finish.
7. shutdown awaits stop, shuts down the processor, calls post_stop, closes Bot, then calls
   post_shutdown. Each cleanup stage runs even after earlier failures.

pre_stop stops internal producers without waiting for accepted events to drain or closing
resources those events need. post_stop releases application resources after draining.
Direct stop does not invoke post_stop or processor.shutdown. run_polling, context exit and
Callback ASGI lifespan exit own the full shutdown sequence.

A successful stop permits start again after the stop coordinator finishes. Admission opens
with a fresh queue; reacquire update_queue. The processor stays initialized. Each subsequent
stop calls pre_stop once; repeated stop of an already stopped run does not repeat it.
After a stop failure, shutdown is required before another initialize/start cycle. shutdown
releases the processor; a later initialize initializes it again. Completed managed tasks
are never recreated automatically. post_stop runs once at shutdown, even across intermediate
stop/start cycles. start while running is a no-op; nested context managers are rejected.

A handler or registered managed task calling stop requests stopping without awaiting itself.
An external owner can await completion. Calling initialize/start/shutdown from a handler or
managed task raises LifecycleError. Hooks must not invoke lifecycle methods recursively.

On Python 3.9/3.10 grouped failures use the `exceptiongroup` backport; Python
3.11+ use the built-in class. One cleanup error propagates directly; independent errors form BaseExceptionGroup, without
repeating the same error identity. stop reports errors after draining; shutdown still
performs remaining cleanup. Caller cancellation is shielded during mandatory cleanup,
including repeated cancellation, then re-raised with cleanup failures as its cause.
Context exit preserves a body exception; cleanup failure is chained to body cancellation.
Repeated shutdown awaits the same completion without repeating side effects.
Initialization failure shuts down attempted processor resources and Bot without post hooks.

## Migration

The default total limit is now 256 in both modes. With one active event, at most 255 more
can be pending, even when update_queue_size=256. Raise max_in_flight_updates explicitly
when a larger total is needed; it must remain finite.

Arrange final producer publication before pre_stop completes. Publishing from managed-task
cleanup after admission closure now raises LifecycleError; cancel_on_stop alone is not a
producer-quiescence hook. Keep required external resources open until post_stop. In-flight
duplicates wait for the original outcome; cancelled queued events release their capacity
after cleanup. Queue inspection therefore need not include cancelled tombstones.

Cancellation must be cooperative. Blocking code or a coroutine that suppresses cancellation
can prevent completion. Finite network/computation operations need their own timeouts;
there is no automatic deadline or forceful termination of arbitrary user code.

## Stability and limits

The documented APIs are public; underscore-prefixed queues, receipts and tasks are private
and have no compatibility guarantees. The library remains pre-1.0: public breaking changes
must be documented in CHANGELOG and migration notes; PTB source compatibility is not promised.

An in-memory insertion is not durable job acceptance. There is no persistence, distributed
deduplication, exactly-once guarantee, business retry policy, JobQueue or ConversationHandler.
Callback retry can repeat partial side effects; restarts lose queued work. Persist business
operations separately when required. No Telegram identifiers, events or permissions are
introduced into VK models.
