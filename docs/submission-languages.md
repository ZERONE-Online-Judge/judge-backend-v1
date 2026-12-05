# Submission languages and runtime identity

The active catalog is `boj-2026-12-v1`. `app/judge_catalog.py` is generated
from Core's canonical `packages/judge-language-catalog/catalog.json`.
Its 22 profiles are:

`c99`, `c11`, `c17`, `cpp14`, `cpp17`, `cpp20`, `cpp23`, `python311`, `python313`, `python314`, `pypy3`, `java8`, `java17`, `java21`, `java25`, `kotlin`, `kotlin24`, `javascript`, `typescript`, `csharp`, `go`, `rust2024`.

New problem creation/import with omitted choices defaults to the active
catalog. An explicit nonempty unique list is preserved; empty, duplicate,
null problem lists and unknown IDs are rejected. A contest may leave its
language list unset; otherwise it is the first restriction. A problem may
further restrict that list, never expand it. All participant, mock, preview,
and operator verification submissions enforce the final contest/problem
intersection on the server as well as in the UI.

Existing current-configuration whitelists and manual limits are not widened.
Only the obsolete Editor configuration ID `python3` maps to `python311`.
`python313` is real CPython 3.13.1, not an alias for 3.11; C17 and Java17 remain
independent profiles. Migration 0051 historically enabled the then-current
six languages; that is migration provenance, not the current default policy.

Every new submission persists `language_catalog` and
`language_catalog_digest`; dispatch adds `catalog_id`, `catalog_digest` and
`runtime_profile_id`. A matching language string alone cannot identify the
runtime. Old Contest/Problems submission records retain their raw language,
source, timestamps and verdict. Do not infer a current version from a legacy
raw ID or rewrite it while changing problem configuration.

Read APIs expose `legacy_language`, `runtime_profile_id`, `rejudge_allowed`
and `rejudge_unavailable_reason`. Legacy records are read-only and cannot
be retried, rejudged, updated by a late callback, or overwritten by staged
apply. `legacy_submission_immutable` explains the restriction. Runtime
eligibility does not replace ordinary permission/status checks.

A previous verification code asset may create a NEW current-catalog
submission, with an explicitly selected final allowed language. Its old
source and previous submissions are retained. If a saved language is no
longer allowed, require selection instead of silently changing the language.
`ProblemAsset.source_language` preserves a known version (including PyPy);
only metadata-absent files use supported extension inference. An unknown
extension without explicit language must fail closed.

## Versions, commands and corrections

The generated profile's `version`, `compile`, `run`, `timeMultiplier`,
`timeBonusMs`, `memoryMultiplier` and `memoryBonusMb` are authoritative.
The common [judging guide](https://contest.zoj.kr/judge-status) displays them.
C/C++ use the chosen GNU standard; Java8 is OpenJDK 16 targeting 8, while
Java17/21/25 use their matching JDK. Kotlin 1.9's approved OpenJDK8 substitute
and Kotlin 2.4/JDK21 are explicit profiles. PyPy runs Python 3.10. JavaScript
has no compile phase; TypeScript uses pinned offline Node types, C# an
offline self-contained .NET6 build, and Go/Rust their catalog compilers.

JVM options include UTF-8, SerialGC, `ActiveProcessorCount=1`, `-Xss512m`
and the approved dynamic ZOJ heap budget, not an additional memory allowance.
Ordinary source/entrypoint substitutions never change the catalog profile.

Per-language limits accept optional `time_limit_ms`, `memory_limit_mb` and
strict boolean `disable_auto_adjustment`. Explicit fields take precedence;
if correction is disabled, unspecified fields use the problem base.
Testcase overrides take precedence over every per-language setting. Copy,
archive roundtrip, Editor snapshots and package updates preserve the policy.

Dated old benchmark snapshots retain their original runtime identities.
Current-catalog estimates require a matching full digest and actual measured
samples. An old measurement must not be relabelled as a replacement version.
