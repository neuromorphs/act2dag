# Working with the tool: `act_seq_dag.py`

[`act_seq_dag.py`](./act_seq_dag.py) walks an ACT design from an entry `.act`
file, follows every `import` (path and namespace) into the stdlib by default,
parses each `chp {}` / `hse {}` body, and emits one Graphviz **`.dot`** DAG per
body where:

- **nodes** = statements / parallel-comma clusters / control structures
  (loops & selections), inlined so the `;` spine of one loop iteration is
  visible;
- **edges** = the `;` operators, each labeled with *why* it's necessary:
  - `RAW` (black), `WAR` (darkred), `WAW` (purple), `CHANNEL` (blue) —
    **necessary**, keep;
  - `SPURIOUS` (orange dotted) — **no hazard, the `;` could be a `,`**.
    These are your optimization targets.

## Quick start examples
There is a small self-contained sample in this directory, [`example.act`](./example.act).
Use any `.act` entry file in the same way (`design.act` below).
```sh
# one file; output defaults to <entry>.seq.dot
python3 act_seq_dag.py example.act -o example.dot --rank

# just one body by name (substring match, case-insensitive)
python3 act_seq_dag.py design.act --only soc --rank

# don't descend into std::/sim:: (faster, focus on your own code)
python3 act_seq_dag.py design.act --no-stdlib --rank

# machine-readable summary for a dashboard/CI
python3 act_seq_dag.py design.act --json design.json

# CI gate: fail if any spurious ; remains
python3 act_seq_dag.py design.act --fail-on-spurious

# also expand , branches as separate nodes (denser graph)
python3 act_seq_dag.py design.act --show-parallel -o design.dot
```
The tool searches `../act-reference/stdlib`, then `$ACT_HOME/act`, for imports. Add
`--stdlib-root DIR` / `-I DIR` if your project has its own library roots.

Render with graphviz:
```sh
dot -Tsvg example.dot -o example.svg      # or -Tpng
xdot example.dot                          # interactive
```

## What the `--rank` table means
Running it on the bundled sample gives:
```
=== example.act: 1 files, 1 bodies, 2 semicolons (1 necessary, 1 spurious) ===
  example                        chp     2 semi (  1 nec,   1 spur)  example.act:6  <-- spurious ;'s
```
Sort by the `spur` column descending — that's where the most layers can be
removed. `necessary` is a lower bound on how many `;`s you're *stuck* with
(may be slightly inflated by struct-root matching; see §3). In a large project the
table has one row per body and totals in the header, e.g.
`=== soc.act: 17 files, 149 bodies, 205 semicolons (72 necessary, 133 spurious) ===`.

## How the tool knows (and its limits)
It mirrors the ACT library's own model: the grammar in `act/act/lang.m4` (the
`chp_body`/`chp_comma_list` rules make `;` → `ACT_CHP_SEMI`, `,` →
`ACT_CHP_COMMA`) and the conflict checker `act/act/lang_chp.cc::
_check_concurrent_conflicts` + `_compute_rw_sets`. It is a **surface parser**,
not the compiler:

- It does **not** elaborate templates, resolve types, or expand
  `ptype`-passed processes. So a templated body appears once (not once per
  instantiation). That's fine for spotting the *pattern*, less fine for counting
  exact gate layers in a fully-expanded netlist.
- It matches hazards on the **root** identifier of dotted names (struct fields
  collapse to the struct). This is conservative: it never *misses* a real
  dependency, but it may mark a `;` necessary when two disjoint fields of one
  struct are touched. The tooltip lists the full field names so you can confirm.
- It treats every channel action as a write to the channel name (for CHANNEL
  hazard purposes), matching the compiler's "two parallel branches can't both
  touch one channel" rule.

When the tool and your intuition disagree, **trust the compiler**: if `actsim`
accepts `s1, s2` (no conflict warning), the `;` was spurious.

## A worked example, end-to-end

Take the bundled `example.act`. The `--rank` table says
`example: 2 semi (1 nec, 1 spur)`. Open `example.dot` and the orange dotted edge
between the two receives is the spurious `;`; the black `RAW y` edge into the send
is necessary. The same pattern generalises to a real memory/MMU-style loop:

```act
addr_core?addr; mode_core?mode;     // <-- (1) SPURIOUS: two different channels
op := mode.op;                       // <-- (2) reads mode.op, writes op
size := mode.size;                   // <-- (3) SPURIOUS vs (2): disjoint field+var
[ is_write := ... ];                 // reads op → necessary after (2)
[ is_read := ... ];                  // reads op → spurious vs the is_write select
...
```

Apply the checklist (§5) to each orange edge:

| edge | S1 writes | S2 reads | S2 writes | shared chan? | verdict | rewrite |
|---|---|---|---|---|---|---|
| `A?x -> B?y` | x | – | y | no (diff ch) | SPURIOUS | `A?x, B?y; O!(x+y)` |
| `B?y -> O!(x+y)` | y | x,y | O | no | RAW y → NECESSARY | keep `;` |

The necessary edge is a real data dependency (the send reads both `x` and `y`) and
must stay `;`.

After the rewrite (`A?x, B?y; O!(x+y)`), re-run the tool on `example.act`: the
`spur` count drops from 1 to 0. In a real memory/MMU loop the same rewrite removes
one handshake layer per spurious `;` from the transaction's critical path.

## Checklist before you commit

- [ ] Ran `python3 act_seq_dag.py <entry>.act --rank` and read the table.
- [ ] For each body with `spur > 0`, opened the `.dot`, found the orange edges.
- [ ] For each orange edge, ran the 4-question checklist (§5) and confirmed
      no RAW/WAR/WAW/CHANNEL.
- [ ] Rewrote the spurious `;` to `,`, parenthesizing for precedence (`,` binds
      tighter than `;`).
- [ ] Left necessary `;`s (channel pairs, real data deps, loop-guard feeds)
      alone — verified by the tool's `RAW`/`WAR`/`WAW`/`CHANNEL` labels.
- [ ] Re-ran the simulator (`actsim`) on the affected testbenches — semantics
      unchanged, only latency/area improved.
- [ ] Re-ran the DAG tool: `spur` count went down, `necessary` count
      unchanged (no new hazards introduced).

> **Golden rule.** If you can point at a `;` and say *specifically* which
> variable read or which channel forces the ordering, keep it. If you can't,
> it's a candidate — and the DAG tool will already have colored it orange.
