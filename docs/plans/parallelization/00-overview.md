# Survey parallelization — plan sequence

This folder breaks the [parallelization architecture](./architecture/index.md) into a
**series of independently shippable plans**. Each plan is built on top of the ones
before it, and each is designed so that **after it lands the whole system still
works end-to-end** — you can stop after any plan and production is fine. No plan
depends on a later plan to be correct.

The architecture docs in [`architecture/`](./architecture/) are the reference
("what" and "why"); these numbered files are the implementation plans ("how", in
what order, how to validate). Read the architecture doc a plan cites before
implementing it. Start with [fragment-store.md](./architecture/fragment-store.md):
fragments are entries in a **content-addressed store** (keyed by code + params +
input URLs), a `ProcessVersion` is a **manifest** of keys, and a re-run resolves each
key to **link / attach / launch**. 01–04 build the execution model up to that store;
**05 introduces it** (identity, layout, resolution, retryable failure, concurrent
re-runs).

## The ordering and why each step is safe

The **Commit** column is the single-line, attribution-free message used when that
subplan lands (see [Execution](#execution)).

| # | Plan | What it adds | Why it doesn't break anything | Commit |
|---|------|--------------|-------------------------------|--------|
| 01 | [execution-model-fragments-and-batches](./01-execution-model-fragments-and-batches.md) | `VersionFragment` + `Batch` DB models; version→batch→Job wiring; version state **derived** from fragments | Pure refactor: every version is one root fragment in one batch = one Job, **byte-identical external behaviour** to today | `Parallelization 01: execution model — version fragments and batches` |
| 02 | [rootless-reader-support](./02-rootless-reader-support.md) | Frontend + backend tolerate a dataset with **no root file** (assemble "all" from parts; nullable `url`) | No producer emits rootless datasets yet; on today's rooted datasets every path is unchanged. Validated with a synthetic rootless fixture | `Parallelization 02: rootless reader support` |
| 03 | [fanout-and-rootless-output](./03-fanout-and-rootless-output.md) | **Fragmentable** processes: fan out one fragment per input part, pod loops fragments, each writes its slice + an atomic per-fragment `index.json` marker, backend merges → rootless dataset | Opt-in per process type; non-fragmentable processes keep the single-root-fragment path from 01. Rootless output is already viewable thanks to 02 | `Parallelization 03: fan-out and rootless output` |
| 04 | [parallelism-batching](./04-parallelism-batching.md) | `parallelism` knob: spread launchable fragments across `min(P, n)` pods; cancel all batches; deadline scaling | `P` defaults to 1 = one pod looping all fragments = exactly 03's behaviour | `Parallelization 04: parallelism and batching` |
| 05 | [fragment-reuse](./05-fragment-reuse.md) (**content-addressed store**) | Content-key fragment store: resolve each fragment **link / attach / launch**; relocate output to `fragments/{hash}/`; **retryable FAILED**; **link-don't-copy** so a 2-line edit reruns 2 fragments, and a re-run started mid-flight **attaches** in-flight fragments | Missed reuse is always safe (it only ever recomputes); with the store empty you get 03's "launch every fragment" behaviour. See [fragment-store.md](./architecture/fragment-store.md) | `Parallelization 05: content-addressed fragment store (reuse, retry, concurrency)` |
| 06 | [join-concat](./06-join-concat.md) | `join` process: rootless → rooted for **line-partitioned** (non-overlapping) datasets (trivial concat) | New opt-in process type; closes the "can't export / feed a whole-survey consumer a rootless dataset" gap | `Parallelization 06: join process (concatenation path)` |
| 07 | [grid-split](./07-grid-split.md) | `grid-split` process: repartition a survey into overlapping UTM cells, record per-cell core bbox | New opt-in process type; produces a rootless *gridded* dataset (viewable per-part; whole-survey view waits for 08's blend) | `Parallelization 07: grid-split process` |
| 08 | [join-blend-and-sci](./08-join-blend-and-sci.md) | `join`'s blend branch (match overlap duplicates by `(line_id, xdist)`, log-linear separable-bilinear blend); mark inversion fragmentable; full SCI flow | Extends the existing `join` with the overlapping-input branch; LCI/processing flows untouched; no external dependency | `Parallelization 08: join blend branch and SCI end-to-end` |
| 09 | [manual-edits-as-parts](./09-manual-edits-as-parts.md) | Manual edit becomes a **dataset with one diff part per line** (via a new parts-map dataset-construction endpoint, frontend-driven reuse/replace/revert); delivers the edit-a-line / re-run-partial / edit-another-mid-flight scenario | Builds on 03+05; a single-file `diff` still works (forward-only), just without per-line reuse | `Parallelization 09: manual edits as a parts dataset` |

## External dependency

**None.** Join's blend (08) matches overlap-duplicated soundings by their
**`(line_id, xdist)`** — a stable per-sounding key already present in the data and
carried verbatim through split and inversion — so there is **no dependency on the
sounding-links feature**. Every plan (01–09) can proceed on its own prerequisites.

## Two natural stopping points

- **After 05 (+ 09)** the *fast-iteration* win is fully delivered for LCI/processing:
  big surveys run as content-addressed per-flightline fragments, and once the
  manual-edit flow is reshaped into per-line parts (09) a one-line edit recomputes one
  fragment, re-runs started mid-flight **attach** rather than recompute, failed
  fragments **retry in place**, and `join` (06) persists a root when you need to
  export. This is the whole "processing / LCI by flightline" flow from the
  architecture. (05 makes fragments reuse-aware; 09 makes the edit input per-line so
  that reuse actually triggers on a line edit — 09 depends on 03+05 and can land any
  time after 05.)
- **After 08** the *spatial* (SCI) flow is delivered: import → grid-split → parallel
  per-cell inversion → blend-join.

## A note on sequencing 03/04/05

04 (parallelism) and 05 (the content-addressed store) are both layered on 03 and are
**independent of each other** — they can be built in either order or in parallel. 04
distributes whatever launchable set exists across pods; 05 decides that set (link /
attach / launch), relocates output into the store, and adds retry — neither needs the
other. The numbering reflects a suggested order (parallelism is smaller and more
isolated; the store is subtler), not a hard dependency. Each plan states its real
dependencies explicitly.

## Design decisions still open

Per the repo workflow (CLAUDE.md rule 2), each plan carries a **"Design decisions to
confirm"** section. Those must be settled with the operator before that plan's
implementation session begins; the architecture docs resolve most of them already and
are cited inline.

## Execution

The series is implemented by running the subplans **in order** (01→09), one at a
time, each in its own implementation subagent, with a test-then-commit gate between
them. Because every subplan leaves the system working end-to-end (the invariant
above), that gate catches a regression at a single already-committed boundary rather
than smeared across the series.

Why one subagent per subplan: each subplan is large and self-contained, so a fresh
context stays focused on one plan, and the gate attributes any breakage to exactly
one commit.

**Order is a hard gate.** Never start subplan N+1 until N is implemented, green under
Playwright, and committed. 04 and 05 are independent of each other (see the sequencing
note above), but the numeric order is a valid total order — just follow it.

For each subplan N = 01 … 09:

1. **Implement in a subagent.** Spawn one fresh general-purpose subagent for subplan
   N, with:
   - the subplan file as the source of truth for *what* to build;
   - the instruction to read the architecture doc(s) the subplan cites (under
     [`architecture/`](./architecture/)) **before** implementing;
   - the repo conventions from `CLAUDE.md` it must obey — never start app servers
     (rule 1; restart by hand only after a dependency change), real-entropy migration
     revision IDs and UUIDs (rules 9/10), never swallow errors (rule 8), drive the
     running system through the `localymer` MCP server rather than ad-hoc curl
     (rule 11);
   - the instruction **not** to commit — the orchestrator commits in step 3;
   - the instruction to resolve the subplan's "Design decisions to confirm" from the
     cited architecture docs where they settle them, and to stop and surface anything
     genuinely unsettled to the operator rather than guessing.

   Wait for the subagent to report completion before proceeding.

2. **Test with Playwright.** Validate the running system against the local frontend
   (`http://localhost:3000`) on the local backend (`http://localhost:8000`):
   - exercise the specific validation scenario the subplan describes (each subplan
     has a validation / acceptance section — use it);
   - confirm the baseline still works (app loads, a project opens, an existing
     process's outputs render) — the end-to-end invariant is the gate.

   Set up any needed processes/datasets through the `localymer` MCP server (rule 11),
   not hand-rolled HTTP. **If the check fails, do not commit** — feed the failure back
   to a subagent and return to this step until green.

3. **Commit.** Once Playwright is green, commit **only subplan N's changes** with the
   single-line message from the **Commit** column of the ordering table — no body, no
   attribution trailer (no `Co-Authored-By`, no "Generated with" line). Example:

   ```bash
   git add -A
   git commit -m "Parallelization 03: fan-out and rootless output"
   ```

   If the working tree is on `master`, branch first and stay on that branch for the
   whole series so the nine commits land together — confirm the target branch with the
   operator before the first commit.

4. **Advance** to subplan N+1 and repeat. Stop after 09.

One commit per subplan → nine clean, independently-working boundaries. Plan files
move to `docs/plans/done/` on completion per CLAUDE.md rule 2 — the operator does that
move (do not move plan files silently).
