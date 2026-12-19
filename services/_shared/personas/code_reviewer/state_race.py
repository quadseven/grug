"""Deterministic check for a state and concurrency race in a changed file (grug#2150).

Elder reads a diff one hunk at a time, so a check-then-act race shows up in
the code's shape rather than in any single line. This scan fires on that shape
in added TypeScript, Rust, Swift and Kotlin files and on no other language.

The shape, per function or handler body, in line order:

- a read of shared state: a store read call (`get`, `one`, `findOne`,
  `streak`, `contains` and the like) on a subject, or a guard or condition that
  reads a field the body later writes;
- an interleaving point after that read: an `await`, a `yield`, or, in a Kotlin
  `suspend fun`, any call on a dependency, because it may suspend;
- a write to the same subject after the interleaving point, where the write
  depends on the read, by a bound name, a name derived from it, or the key the
  read was keyed by.

A read inside a `withLock { }` or `synchronized (...) { }` block is not
judged. A read whose first same-subject write comes before the interleaving
point is not judged either: no other caller can interleave there.

One medium `state-concurrency-race` finding per race, at the write line, naming
the state, the interleaving point and the overlapping call. Advisory: medium
never blocks, and the suggestion carries the pass-1 model-test prompt.

Pure: hunks and file contents in; findings out. The rules are added in the
change that follows this skeleton; this module holds only the contract so far.
"""

from __future__ import annotations
