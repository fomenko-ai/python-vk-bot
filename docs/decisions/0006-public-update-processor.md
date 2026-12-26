# 0006: Public scheduling with bounded admission and producer quiescence

Status: accepted
Date: 2026-12-26
Task: VKSDK-20261226-public-update-processor

## Context

Independent dialogs need concurrent execution with application-defined FIFO and fairness.
A serial consumer and serial Long Poll receipt wait prevent this. Moving events into an
unbounded user queue would defeat SDK overload protection. Producers need to stop publishing
before draining while keeping resources used by accepted events available.
This decision supersedes [0004](0004-unified-event-queue.md) and extends the sequential
baseline of [0001](0001-async-framework.md) with an optional processor.
The user approved the module architecture and detailed contracts before implementation.

Reference: stable PTB **22.8**, verified 2026-12-26 against its
[BaseUpdateProcessor](https://docs.python-telegram-bot.org/en/stable/telegram.ext.baseupdateprocessor.html)
and [Application](https://docs.python-telegram-bot.org/en/stable/telegram.ext.application.html)
documentation. PTB separates scheduling from Application but wraps processor execution
in a semaphore; this SDK requires admission limits independent of dialog execution slots.

## Decision

Keep lifecycle, receipts, task ownership, deduplication and dispatch in Application.
Keep admission, pending/active accounting and queue shutdown in queues.py. Add the public
update_processor.py module with a structural UpdateProcessor protocol, frozen UpdateDispatch
and ProcessingStats dataclasses. Expose them at package root. The processor receives a
single-use deferred dispatch callable and awaits its actual completion. Without it dispatch
stays sequential. Custom-mode Long Poll awaits admission only; Callback awaits completion.

Reserve max_in_flight_updates (default 256) at admission before creating a task; hold it
through error handling and cancellation cleanup. Retain update_queue_size as an additional
pending limit including waiting inside the processor. Application code selects dialog keys,
FIFO, fairness and active-dialog limits. No pre-scheduling SDK execution semaphore is added.
In-flight duplicates await original completion independently; success-only bounded caching
remains in Application. Internal objects retain explicit scopes and native Python identity.

Use a dedicated stop coordinator. Reject external intake immediately, allow existing active
handlers and registered tasks to publish until pre_stop finishes, then close all intake in
finally and drain. Cancel-on-stop worker cleanup happens after intake closes. At shutdown,
release processor resources, call post_stop, close Bot and call post_shutdown. Run each
cleanup stage despite earlier failure. Propagate one error directly or group independent
errors by identity. Caller cancellation waits for mandatory cleanup and chains failures.

Successful stop permits start after completion, with fresh admission and the same initialized
processor. Failed stop requires shutdown. initialize following shutdown reinitializes the
processor. pre_stop runs once per started cycle; post_stop remains once at shutdown.
Managed producers are recreated by their application, never implicitly by the SDK.

## Alternatives Considered

### Subclass private Application methods

Requires application coupling to queue items, lifecycle fields and transport internals.

### Execution semaphore before user scheduling

Waiting events from one dialog could occupy all slots and block other dialogs.

### Bound only the pending queue

An eager processor could start arbitrarily many tasks as admission slots are released.

### Stop producers through post_stop or task cancellation alone

post_stop is too late; cancellation does not separate final publication from resource release.

## Consequences

### Positive

- Public extension point supports application scheduling without exposing queue internals.
- All accepted unfinished events remain bounded, including eager processors.
- Producer quiescence and resource release have separate lifecycle phases.

### Negative

- Total default capacity and publication during stop change compatibility deliberately.
- Shared application state requires application synchronization across parallel dialogs.
- User processors and handlers must cooperate with cancellation and lifecycle contracts.
- No persistence, distributed deduplication or business retry guarantee is added.

## Documentation

- [Event processing and migration](../development/event-processing.md)
- [Package architecture](../architecture/project-architecture.md)
- [PTB reference](../architecture/python-telegram-bot-compatibility.md)

## Python 3.9 compatibility transfer

The compatibility branch uses lazy asyncio primitives, an internal closed flag and
an availability event instead of asyncio.Queue.shutdown. Frozen dataclasses omit
slots and annotations retain Python 3.9-compatible typing. Long Poll generators
close in finally. Python 3.9/3.10 use exceptiongroup>=1.3,<2 for grouped cleanup
failures; Python 3.11+ use the built-in class. HTTPX and branch release metadata
remain unchanged. Source: main 112f4734bc9842d6ac6e8a7e242d5c78b25dee5a.
