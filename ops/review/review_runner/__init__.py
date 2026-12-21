"""The automated review runner, ported from ops/review/run-review.ps1 one stage at a time (#993).

Stage 1 holds the pure functions: backend, model and effort resolution (`config`), the review marker and mode
decision (`markers`), the verdict and acceptance-criteria parsing (`verdict`), and the diff and spec budgets
(`budgets`). Each function names the PowerShell function it ports and returns what that function returns for the same
input, as the parity tests in tests/test_review_runner.py check. Stage 2 adds the publication safety scan (`scan`),
and line withholding and entity escaping (`withhold`), with the .NET facts they need captured from .NET itself
(`_dotnet_tables`, written by ops/review/gen-dotnet-tables.ps1). `run-review.ps1` stays the runner `review.yml` calls until stage 6 switches it.

PowerShell's string semantics are copied where they decide an answer (`_dotnet`): .NET whitespace, invariant lower
casing, case-insensitive `-match` and `-eq`, and UTF-16 lengths. The one exception is culture-aware comparison:
PowerShell's `-eq` and `-contains` call two strings equal when they differ only by characters ICU collation ignores (a
soft hyphen, a zero-width space), so `co<soft hyphen>dex` passes as a backend there. Python compares by code point
and rejects those strings, which is the answer that fails closed.
"""
