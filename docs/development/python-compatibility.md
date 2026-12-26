# Python compatibility branch

`compat/py39` supports CPython 3.9–3.14 with the same `python-vk-bot` distribution and
`python_vk_bot` import names. Package metadata permits Python >=3.9; later interpreters
and other Python implementations have not been verified. The default contributor
interpreter remains Python 3.14.

Before the public processor transfer, the library installed, imported and passed
all 498 regression tests on the checked 3.9–3.14 interpreters. Current production-stage
results include failures pending test adaptation; see the verification log. Before the media API transfer, both base wheel installation and sdist installation with the
Callback extra were also checked in clean Python 3.9 consumer environments.
See [exact results and reproduction commands](verification.md).

Current installation, runtime choices and verification commands come first.
Transfer records and source reviews follow from newest to oldest; dates retain
the scope of their original checks. Undated media history precedes the baseline
source review and does not imply a fresh verification.

## Public update processor transfer (2026-12-26, production stage)

Source: main `112f4734bc9842d6ac6e8a7e242d5c78b25dee5a`; target base `a28a8cd`.
The public processor, bounded admission, producer quiescence, lifecycle behavior and
shared documentation are transferred. Annotations, unslotted dataclasses, lazy
asyncio primitives, explicit generator cleanup and private queue closing preserve
Python 3.9 compatibility. Grouped cleanup failures use exceptiongroup>=1.3,<2 on
Python <3.11, with the built-in class on newer versions. The dev group also installs
the backport for type checking the Python 3.9 target from the contributor interpreter.
HTTPX and branch-specific dependencies remain in place. At the user’s request,
package version 0.9.0 and changelog date 2026-12-26 identify this transfer. Main-only
verification history and release version 0.10.0 are excluded. Tests remain unchanged pending approval of the transferred main code.
See [verification](verification.md) for current check results and limitations.
No target commit is created; the user will commit the visible working-tree changes.

## Installation

The branch must be pushed before another machine can install it from Git. These commands
are templates: replace `OWNER` with the repository owner. They do not imply publication
of either the branch or a new PyPI release. Run them in the consumer project's environment.

```bash
python -m pip install "python-vk-bot @ git+https://github.com/OWNER/python-vk-bot.git@compat/py39"

# With the optional Callback server dependencies:
python -m pip install "python-vk-bot[callback] @ git+https://github.com/OWNER/python-vk-bot.git@compat/py39"

# Alternatively, from a uv consumer project:
uv add git+https://github.com/OWNER/python-vk-bot.git --branch compat/py39
```

For a local checkout, switch it to this branch and install its working tree from the
consumer project (replace the path):

```bash
uv add /path/to/python-vk-bot
```

Runtime dependencies are installed automatically from the branch's package metadata.
The library's development dependency group is not installed into consumer projects.
Consumers resolve their own dependency set; this repository's uv.lock is for reproducing
contributor environments, not a constraint imposed on downstream users. For reproducible
Git installations, select a reviewed commit or release tag and lock the consumer project.
Installing the branch and main into the same environment does not provide two independent
libraries: they have the same distribution and import names.

## HTTP transport and bundled skill transfer (2026-11-26)

Selectively transferred main commits
`7e56db9a7d8962759d950356c9863cf214dc0408` and
`f3e4d7c938dea56a92805befcbd619a5c995de8a`:

- Invalid Long Poll URL parsing raises sanitized InvalidResponseError, including
  malformed bracketed hosts before HTTPX normalization.
- Applicable transport ownership, timeout, logging/error secrecy and ordinary
  redirect regressions use HTTPX and Python 3.9-compatible traceback formatting.
- The bundled migration skill describes the current 0.8.1 compatibility branch,
  including media, typed buttons, identifiers and internal event/task lifecycle.
- The clarification rule and branch-aware HTTP client guidance are retained.

HTTPX >=0.28,<1 remains the HTTP client on every supported interpreter. No conditional
HTTPX2 dependency, new client type check or public signature change is introduced.
Main's HTTPX2 imports, TLS/logging defaults, dependency files, decision 0005 and
release version 0.9.0 are excluded. Tests for HTTPX2's invalid-Location handling are
also excluded: that upstream behavior is not provided by HTTPX 0.28.1. Ordinary
redirects remain disabled and covered. Version 0.8.1 and its date are unchanged;
new changelog entries are grouped under 0.8.1 at the user's request.
No commit or publication is implied.
See the [dated verification results](verification.md).

## Runtime choices

- Keyboard limits are transferred from main commit
  `94921e3714ffbc35ae407730c027b2cb00695d8c`. Dimensions, known labels and
  location/vkpay row rules are checked at validation and JSON serialization.
  Self uses typing_extensions and evaluated unions retain Python 3.9 syntax.
  By explicit user request, version 0.7.0 and changelog date 2026-11-16
  match main; branch-specific dependencies remain unchanged. All 474 tests pass on Python 3.9–3.14.

- Donut subscription events are transferred from main commit
  `31acf2b1d21543c6c72bb9b1f9e453bf96b3b49e`. The typed view, handler, filters and
  Callback example retain the same contracts. Optional/Union annotations and a
  native StrEnum / str-Enum fallback support Python 3.9–3.14. A frozen set of event
  strings avoids newer Enum containment semantics; the example uses if/elif.
  At the user’s explicit request, version 0.5.0 and changelog date 2026-11-05
  match main; branch-specific dependencies and Python targets are preserved. All 370 tests pass on each checked interpreter.
- Typed keyboard buttons are transferred from main commit
  `2740cfd3d6e9ca49d1aa8db42b0dfb1071f1d455`. They use `typing.Union` and
  `typing_extensions.TypeAlias`. Button enums use native `StrEnum` on Python 3.11+
  and `str`/`Enum` with value-based `str()` on Python 3.9/3.10; serialized VK values
  and Pydantic validation are equivalent across the checked runtimes. That keyboard transfer used
  version 0.3.0 and changelog date 2026-11-02. Python-specific dependencies and
  interpreter targets remain configured for this branch.
- Annotations use Optional/Union, explicit forward references and postponed evaluation.
  Self and TypeAlias come from typing_extensions. Pydantic remains at v2 boundaries.
- Context is a regular dataclass with the same fields, defaults and error repr policy.
- Application creates its internal locks on first use in async code, allowing ASGI
  construction before the event loop starts on Python 3.9. Use one loop per instance.
- Long Poll generators close in finally. run_polling waits without forwarding caller
  cancellation to the child automatically, then cancels and awaits owned polling during
  cleanup. stop() can cancel polling without cancelling the owner; external owner
  cancellation propagates after cleanup.
- Callback uses the standard asyncio timeout on Python >=3.11 and async-timeout >=5.0.1,<6
  on 3.9/3.10. The backport is part of the callback extra only; the base package imports
  without server dependencies. Timeout errors are caught through asyncio.TimeoutError,
  which also works before its aliasing to the built-in TimeoutError.
- Python 3.9 selects pydantic-settings >=2.11,<2.12. Python >=3.10 selects >=2.12,<3.
  Other dependencies are resolved using their declared Python requirements.

## Verification workflow

Run the contributor checks on Python 3.14, then the explicit compatibility matrix:

```bash
uv sync --locked --all-extras
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest --strict-markers
./python_compatibility_tests/run_python_compatibility.sh
./python_compatibility_tests/run_runtime_compatibility.sh
```

The runtime script uses a separate uv environment for each already-installed Python,
installs locked runtime/dev/Callback dependencies and runs all tests with strict markers.
It does not replace the contributor .venv or download Python interpreters. Package
installation may need network access; unit tests block live sockets and DNS. Missing
interpreters, dependency errors and failed tests cause a nonzero exit status.
Pass version arguments to select a subset, such as `3.9 3.11`.

Both production and tests use Ruff's Python 3.9 target. ty also targets 3.9 by default;
the test dependency group includes async-timeout on every interpreter so its conditional
production import can be type-checked from Python 3.14. Consumer installations still
receive that backport only with `[callback]` on Python <3.11.

The public class and method names remain those documented in the architecture. This is
an alpha library; compatibility work does not add a stable-API guarantee. Exact generated
JSON Schema layout and runtime typing implementation objects are not stability guarantees.
VK API version, methods, payloads and delivery policies are not changed by this work.

## Detailed send result transfer (2026-11-26)

The production portion of main commit c9b7f13 adds MessageSendResult and the
send_message_and_get_ids / forward_message_and_get_ids methods. Evaluated
Pydantic annotations use Optional; Bot signatures use Optional/Union. No
new dependencies or transport/lifecycle changes are required. Existing 474
tests pass on Python 3.9–3.14; transfer of the 110 new source regression cases
awaits production-code approval. See [verification](verification.md).

## Native buttons and HTTP delay metadata transfer (2026-11-06)

Source `ad23faf6641b50f761c8b2c0dd8b1d25da3c4e60` adds OpenLinkButton,
LocationButton, ShowSnackbar and HTTPError.retry_after. Runtime annotations use
Union/Optional/TypeAlias; HTTP dates use timezone.utc and portable exception syntax.
All 439 tests and syntax checks pass on Python 3.9–3.14. By explicit user request, version 0.6.0 and release date 2026-11-06 match main.
Branch-specific dependencies and enum fallbacks are preserved. See [verification](verification.md).

## Unified event transfer (2026-11-03)

The event queue, TypeHandler, managed tasks and post_stop are transferred from main
commit `9874493ab5d3d62e6327bcbd93f5dd6eb433796b`. Queue shutdown uses a private
closed flag and availability event: accepted items drain before the consumer exits.
No asyncio.Queue.shutdown or QueueShutDown dependency is required. Loop-bound
queue primitives and the lifecycle lock are created on first async use; inspecting
queue capacity before initialization does not bind primitives to a loop.

Generic syntax uses TypeVar/Generic and typing_extensions; dataclasses remain
unslotted. Waiting for child completion with asyncio.wait separates child cancellation
from owner cancellation without Task.cancelling. Long Poll generators close in
finally and owned polling cleanup is awaited. No new dependencies are introduced. At the user’s explicit request, version 0.4.0
and changelog date 2026-11-03 match main.

All 327 tests and syntax checks pass on Python 3.9–3.14, including adapted queue/task
regressions. Polling stop and runner cancellation share one cancellation request per
run so suspended cleanup is not interrupted a second time. Both operation orders and
repeated runner cancellation have regression coverage. See the dated verification log
for current results and the historical record for the preceding release.

## Media transfer

Media API, keyboard and map examples are transferred from main commit
`f3b906b66b2192e5a1e42431f191e6a98e04ed36`. Runtime aliases and model annotations
use Python 3.9-compatible typing, and the map state is a regular dataclass.
New concurrency tests use portable timeout and owned-task helpers. Branch-specific
dependencies, Python targets and lifecycle safeguards are retained.

## References verified on 2026-11-01

- [pydantic-settings 2.11.0](https://pypi.org/project/pydantic-settings/2.11.0/)
  declares Python >=3.9; [2.12.0](https://pypi.org/project/pydantic-settings/2.12.0/)
  declares Python >=3.10.
- [async-timeout 5.0.1](https://pypi.org/project/async-timeout/5.0.1/) documents
  conditional imports and its status as an upstreamed, deprecated backport.
- [Python 3.11 asyncio](https://docs.python.org/3.11/library/asyncio-task.html)
  documents timeout, cancellation and task waiting.
- [Python 3.9 release schedule](https://peps.python.org/pep-0596/) records upstream
  end of life on 2025-10-31.
- [pip Git sources](https://pip.pypa.io/en/stable/topics/vcs-support/) and
  [uv dependency sources](https://docs.astral.sh/uv/concepts/projects/dependencies/)
  document branch, tag and revision installation.
