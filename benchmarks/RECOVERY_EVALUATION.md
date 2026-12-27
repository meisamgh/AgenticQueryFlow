# Recovery comparison: scripted smoke run

Run `PYTHON=.venv/bin/python bash benchmarks/compare_recovery_holdout.sh /tmp/recovery-output`
from the repository root with CrewAI and the test dependencies installed. Each
revision is imported from its own Git archive. The first JSONL record identifies
the imported source; the remaining records contain per-case outcomes and timings.

The fixture set has 25 query templates across four synthetic SQLite snapshots.
These are clustered cases, not 100 independently authored analytical problems.
The responses are deliberately conservative: INFORM for a reported empty result
and ESCALATE otherwise. The harness directly invokes the recovery handler for
failure cases and validates and runs bypass examples independently. It does not
replay a chat turn, exercise repair or dynamic delegation, or measure live tokens.

Use the results for compatibility, action conformance, and operation accounting
only. In particular, matching an INFORM label does not mean the underlying cause
was diagnosed. Historical traces that omit an explicit action are recorded as
such; they are not automatically classified as incorrect final answers.

The standalone baseline is `6c7b91c`, the parent of the first CrewAI commit
`b76c9af`. No historical product code is patched.

## Measured smoke run

Each row had 100 completed cases and no harness exceptions. The allowance was
8 model calls, 6 database calls, and 30 seconds per case. Probes here exclude
initial fixture execution, which is not an investigation.

| Revision | Model calls | Diagnostic database calls |
| --- | ---: | ---: |
| `6c7b91c` | 88 | 32 |
| `33a75b7` | 176 | 32 |
| `69cb1f8` | 88 | 0 |
| `e84bf99` | 88 | 0 |
| `3d86240` | 88 | 0 |

The zero-probe rows reflect this script's lack of tool requests, not measured
efficiency on equivalent investigations. Do not use this run to recommend one
approach over another for real workloads.
