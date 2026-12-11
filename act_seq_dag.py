#!/usr/bin/env python3
"""
act_seq_dag.py — Walk an ACT design and emit a Graphviz .dot DAG of the
sequential (``;``) dependencies in every CHP / HSE body.

WHY
---
In ACT's CHP sublanguage, `;` is the *sequential* composition operator and
`,` is the *parallel* composition operator (`,` binds tighter).  An ACT
compiler has no optimizer that turns a `;` into a `,`, so **every `;` you
write becomes one more layer of async control-flow handshake at the gate
level**, regardless of whether the two sides actually depend on each other.

A `;` is *necessary* only when one side writes a variable / channel that the
other side reads or writes (a RAW, WAR, or WAW hazard, or a shared channel).
Otherwise the `;` is spurious — the two statements could legally be a `,`
instead, removing a handshake layer for free.  Spotting these by eye in a
multi-hundred-line CHP body is hard; this tool emits one DAG per body so the
opportunities jump out.

WHAT IT EMITS
-------------
For every process / cell / channel / type that has a `chp{}`, `chp-txt{}`,
or `hse{}` body, the tool builds a DAG whose nodes are the *statements*
reachable through sequencing (parallel `,` branches are folded into a single
"cluster" node so the sequential spine is what you see; the `;`s nested
inside loop/select bodies are inlined so their edges are visible too), and
whose edges are the `;` operators.  Each edge is annotated with:
the `;` operators.  Each edge is annotated with:

  * the kind of hazard that *forces* the edge to be sequential
    (RAW / WAR / WAW / CHANNEL),
  * or `[SPURIOUS]` when no data hazard exists — i.e. the `;` could be a `,`.
    These are the optimization opportunities.

The reference for the `;`/`,` AST and the read/write-set hazard model is the
ACT library's own grammar
(`act/lang.m4` rules `chp_body` / `chp_comma_list`) and conflict checker
(`act/lang_chp.cc::_check_concurrent_conflicts` / `_compute_rw_sets`).
actsim (https://github.com/asyncvlsi/actsim) is built on that library.

SCOPE / LIMITS
--------------
This is a *surface* parser, not the compiler: it does not elaborate
templates, resolve types, or expand ptype-passed processes — so a templated
body appears once, not once per instantiation.  Hazards are matched on the
*root* identifier of dotted names (a surface parser cannot resolve a struct
field to its electrical node the way the compiler's ``act_connection`` does),
so the analysis is conservative: it never *misses* a real dependency, but
may mark a `;` necessary when two disjoint fields of one struct are touched.
The tooltip lists the full field names so a human can confirm.  When the tool
and your intuition disagree, trust the compiler: if `actsim` accepts
``s1, s2`` (no conflict warning), the `;` was spurious.

`dataflow {}` bodies are not analyzed (dataflow is a static graph, not
`;`/`,` composition).  `spec { timing ... }` timing-fork constraints can be
extracted via ``parse_spec_timing()`` but are not currently drawn as edges.

USAGE
-----
    python3 act_seq_dag.py <entry.act> [-o out.dot] [--no-stdlib]
    python3 act_seq_dag.py actnow/tests/alu_test.act -o alu.dot

    -o, --out PATH       output .dot file (default: <entry>.dot beside it)
    --no-stdlib         don't follow imports into std:: / sim:: namespaces
    --stdlib-root DIR   path to the stdlib root (default: search ACT_PATH-style
                        heuristics; the offline mirror at
                        ../act-reference/stdlib is tried first)
    -I, --include DIR    add a directory to the import search path
    --only NAME         only emit DAGs for bodies whose qualified name
                        matches the substring NAME (case-insensitive)
    --show-parallel     also expand `,` branches as separate nodes
                        (default: fold them into one cluster node so the
                         sequential spine is the visual focus)
    --rank              also emit a per-body summary: #semicolons, #spurious
    --json PATH         write a machine-readable summary to PATH

The script is a *parser*, not the compiler: it does not elaborate templates,
resolve types, or expand syntactic replication loops with runtime indices.
It walks the surface syntax of every body it can reach through `import`
statements (mirroring the ACT compiler's import walk) and builds the DAG from
the `;`/`,`/selection/loop structure exactly as written.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Optional


# =========================================================================
#  Lexer
# =========================================================================

# Token kinds we care about.  We keep it coarse: the structural level
# (defproc/import/...) is scanned by line-oriented heuristics, and the CHP
# body is tokenized properly here.
class Tok:
    __slots__ = ("kind", "text", "line", "col")

    def __init__(self, kind: str, text: str, line: int, col: int):
        self.kind = kind
        self.text = text
        self.line = line
        self.col = col

    def __repr__(self):
        return f"Tok({self.kind!r},{self.text!r}@{self.line}:{self.col})"


# Multi-char operators, longest first so the lexer is greedy.
# (Order matters: e.g. "||" before "|", "<=" before "<", "->" before "-",
#  ":=" before ":", "::" before ":", "[]" before "[".)
_MULTICHAR = [
    "<=", ">=", "!=", "<<", ">>>", ">>", "||", "->", "=>", "#>", ":=",
    "::", "[]", "++", "--", "..", "&&", "||",
]
# (some of the above are not ACT tokens, e.g. && / ++ / -- ; kept out below)
_MULTICHAR = [
    "<=", ">=", "!=", "<<", ">>>", ">>", "->", "=>", "#>", ":=",
    "::", "[]", "..",
]


def _is_ident_start(c: str) -> bool:
    return c.isalpha() or c == "_"


def _is_ident_cont(c: str) -> bool:
    return c.isalnum() or c in "_"


def _is_digit(c: str) -> bool:
    return c.isdigit()


class Lexer:
    """A small lexer for the CHP / HSE / dataflow sublanguage bodies.

    It is *not* a full ACT lexer; it expects to be fed the text *inside* a
    single ``chp { ... }`` / ``hse { ... }`` / ``dataflow { ... }`` block
    (braces already stripped) plus a starting line offset.  Strings and
    numbers are handled; comments are stripped.
    """

    def __init__(self, text: str, line_offset: int = 0, filename: str = ""):
        self.s = text
        self.i = 0
        self.n = len(text)
        self.line = line_offset + 1
        self.col = 1
        self.filename = filename

    def _adv(self, k: int = 1):
        for _ in range(k):
            if self.i < self.n:
                if self.s[self.i] == "\n":
                    self.line += 1
                    self.col = 1
                else:
                    self.col += 1
                self.i += 1

    def _skip_ws_comments(self):
        while self.i < self.n:
            c = self.s[self.i]
            if c in " \t\r\n":
                self._adv()
            elif c == "/" and self.i + 1 < self.n and self.s[self.i + 1] == "/":
                # line comment to EOL
                while self.i < self.n and self.s[self.i] != "\n":
                    self._adv()
            elif c == "/" and self.i + 1 < self.n and self.s[self.i + 1] == "*":
                self._adv(2)
                while self.i < self.n:
                    if self.s[self.i] == "*" and self.i + 1 < self.n and self.s[self.i + 1] == "/":
                        self._adv(2)
                        break
                    self._adv()
            else:
                break

    def tokens(self):
        toks = []
        while True:
            self._skip_ws_comments()
            if self.i >= self.n:
                break
            start_line, start_col = self.line, self.col
            c = self.s[self.i]
            # string literal
            if c == '"':
                j = self.i + 1
                buf = ['"']
                while j < self.n and self.s[j] != '"':
                    if self.s[j] == "\\" and j + 1 < self.n:
                        buf.append(self.s[j])
                        j += 1
                    buf.append(self.s[j])
                    j += 1
                if j < self.n:
                    buf.append('"')
                    j += 1
                txt = "".join(buf)
                self._adv(j - self.i)
                toks.append(Tok("STRING", txt, start_line, start_col))
                continue
            # number: 0b / 0x / 0o / decimal, with optional unary already
            # handled by the expression parser.  We just grab the literal.
            if c.isdigit():
                j = self.i
                if c == "0" and j + 1 < self.n and self.s[j + 1] in "bBoOxX":
                    j += 2
                    while j < self.n and (self.s[j].isalnum() or self.s[j] == "_"):
                        j += 1
                else:
                    while j < self.n and (self.s[j].isdigit() or self.s[j] == "_"):
                        j += 1
                txt = self.s[self.i:j]
                self._adv(j - self.i)
                toks.append(Tok("NUM", txt, start_line, start_col))
                continue
            # identifier / keyword
            if _is_ident_start(c):
                j = self.i
                while j < self.n and _is_ident_cont(self.s[j]):
                    j += 1
                txt = self.s[self.i:j]
                self._adv(j - self.i)
                toks.append(Tok("ID", txt, start_line, start_col))
                continue
            # multi-char operators (longest match)
            matched = False
            for mc in _MULTICHAR:
                L = len(mc)
                if self.s[self.i:self.i + L] == mc:
                    self._adv(L)
                    toks.append(Tok("OP", mc, start_line, start_col))
                    matched = True
                    break
            if matched:
                continue
            # attribute block [name=val; ...] inside prs — but in chp, a
            # leading '[' is the selection statement, handled as OP below.
            # single-char punctuation
            if c in "()[]{}<>,;:&|^~+-*/%?:=!.#@'":
                # '<' could be do-while '<-' already caught; plain '<' ok
                self._adv()
                toks.append(Tok("OP", c, start_line, start_col))
                continue
            # unknown char — skip, but record so we don't loop
            self._adv()
            toks.append(Tok("OP", c, start_line, start_col))
        return toks


# =========================================================================
#  Surface scanner: find language bodies & imports in a whole .act file
# =========================================================================

@dataclass
class BodySpan:
    """A located `chp{}` / `hse{}` / `dataflow{}` / `spec{}` block."""
    lang: str            # "chp" | "hse" | "dataflow" | "spec"
    owner: str           # qualified name of the enclosing defproc/cell/chan/type
    file: str
    body_start_line: int # line of the text *inside* the block (after '{')
    text: str            # the raw text inside the { }


@dataclass
class ImportSpec:
    """An `import` statement, resolved to a (candidate) file path."""
    raw: str
    is_path: bool       # True for `import "x.act"`; False for `import ns::path;`
    target: str         # the path or namespace path


# Stripping comments from the *structural* view needs care: we can't just
# regex them out because of strings.  A tiny state machine over the whole
# file gives us a comment/string-free view while preserving newlines (so
# line numbers stay accurate).
def _strip_comments_keep_lines(src: str) -> str:
    out = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            # line comment: copy nothing, but advance to and incl. newline
            while i < n and src[i] != "\n":
                i += 1
            # fall through: the newline (if any) is emitted by next iter
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i < n:
                if src[i] == "*" and i + 1 < n and src[i + 1] == "/":
                    i += 2
                    break
                if src[i] == "\n":
                    out.append("\n")
                i += 1
            continue
        if c == '"':
            out.append(c)
            i += 1
            while i < n and src[i] != '"':
                if src[i] == "\\" and i + 1 < n:
                    out.append(src[i]); out.append(src[i + 1]); i += 2
                    continue
                if src[i] == "\n":
                    out.append("\n")  # keep line count (strings rarely span)
                else:
                    out.append(src[i])
                i += 1
            if i < n:
                out.append('"'); i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


# Regex helpers over the comment-stripped structural text.
_RE_IMPORT_STR = re.compile(r'\bimport\s+"([^"]+)"\s*;')
_RE_IMPORT_NS = re.compile(r'\bimport\s+(?:\:\:)?([A-Za-z_][\w:]*)\s*(?:->\s*\w+\s*)?;')
_RE_IMPORT_MOVE = re.compile(r'\bimport\s+([A-Za-z_][\w:]*)\s*=>\s*([A-Za-z_]\w*)\s*;')

# A type definition header.  We capture the keyword, the (possibly
# template-prefixed) name, and stop at the port-list '(' or '{' or ';'.
# This is intentionally permissive: we only need the *name* to label the
# body, not a full parse of the header.
# A type definition header.  We capture only the keyword and the FIRST
# identifier (the type being defined); the parent type, template args, and
# port list that follow can contain '<', '>', '(', '::' and are scanned for
# the body '{' separately (paren-depth only) so they don't break this regex.
_RE_TYPEDEF = re.compile(
    r'\b(?:template\s*<[^>]*>\s*)?'
    r'(defproc|defcell|defchan|deftype|defenum|defptype)\s+'
    r'([A-Za-z_]\w*)'
)


def _find_matching_brace(src: str, open_idx: int) -> int:
    """Given index of a '{', return index of its matching '}'.
    Strings & line comments are already stripped by the caller; we still
    defend against nested braces and a stray '\"' just in case."""
    depth = 0
    i = open_idx
    n = len(src)
    while i < n:
        c = src[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _line_of(src: str, idx: int) -> int:
    return src.count("\n", 0, idx) + 1


def scan_file(raw_src: str, filename: str):
    """Return (imports, bodies) for one .act file's *surface* structure."""
    src = _strip_comments_keep_lines(raw_src)

    # --- imports ---
    imports = []
    for m in _RE_IMPORT_STR.finditer(src):
        imports.append(ImportSpec(raw=m.group(0), is_path=True, target=m.group(1)))
    for m in _RE_IMPORT_NS.finditer(src):
        txt = m.group(0)
        # skip the path-import form already captured above
        if 'import "' in txt:
            continue
        imports.append(ImportSpec(raw=txt, is_path=False, target=m.group(1)))
    for m in _RE_IMPORT_MOVE.finditer(src):
        imports.append(ImportSpec(raw=m.group(0), is_path=False, target=m.group(1)))

    # --- type definitions & their language bodies ---
    bodies = []
    for m in _RE_TYPEDEF.finditer(src):
        kw = m.group(1)
        bare = m.group(2)
        # find the body '{' that opens this def's scope.  Scan forward from
        # the match end, skipping port lists (which nest ()).  We track ONLY
        # parens — '<' / '>' appear in templates, bitfields, and comparisons
        # and can't be reliably depth-counted without a full parse; tracking
        # only parens is sufficient because a def's port list is the only
        # parenthesized region before the body '{', and ';' inside it is at
        # paren-depth > 0 so it won't be mistaken for a forward declaration.
        j = m.end()
        depth_paren = 0
        while j < len(src):
            c = src[j]
            if c == "(":
                depth_paren += 1
            elif c == ")":
                depth_paren -= 1
            elif c == "{" and depth_paren == 0:
                break
            elif c == ";" and depth_paren == 0:
                # forward declaration; no body here
                j = -1
                break
            j += 1
        if j == -1 or j >= len(src):
            continue
        body_open = j
        body_close = _find_matching_brace(src, body_open)
        if body_close == -1:
            continue
        inner = src[body_open + 1:body_close]
        base_line = _line_of(src, body_open + 1)
        # within `inner`, find language blocks.  They may be nested inside
        # `methods { ... }` (channels/types) — we descend into those too.
        for lang in ("chp", "chp-txt", "hse", "dataflow", "spec", "Initialize"):
            for lm in re.finditer(r'\b' + re.escape(lang) + r'\b\s*\{', inner):
                ob = lm.end() - 1  # index of '{' within `inner`
                cb = _find_matching_brace(inner, ob)
                if cb == -1:
                    continue
                body_text = inner[ob + 1:cb]
                body_line = base_line + inner.count("\n", 0, ob + 1)
                owner = bare if not bare.startswith("::") else bare
                bodies.append(BodySpan(
                    lang=lang, owner=owner, file=filename,
                    body_start_line=body_line, text=body_text,
                ))
        # also: channel/type `methods { ... }` blocks may contain sub-bodies
        # named send/recv/... each of which is itself a CHP-ish sequence.
        # We treat each `name { ... }` inside methods{} as a body labelled
        # owner.method, lang=chp (the methods sublanguage IS CHP).
        for mm in re.finditer(r'\bmethods\b\s*\{', inner):
            mob = mm.end() - 1
            mcb = _find_matching_brace(inner, mob)
            if mcb == -1:
                continue
            methods_inner = inner[mob + 1:mcb]
            methods_base = base_line + inner.count("\n", 0, mob + 1)
            # each method: `name { body }` or `name = expr ;`.  A method
            # header `name {` only appears at a statement/brace boundary
            # (right after the methods-block '{', a previous method's '}',
            # or a ';'); a bitfield like `self{i}` is mid-expression and must
            # NOT be mistaken for a method body.
            for meth in re.finditer(
                    r'(?:(?<=[{};])|^)\s*([A-Za-z_]\w*)\s*\{',
                    methods_inner):
                mname = meth.group(1)
                if mname in ("self", "selfack"):
                    continue
                mb_ob = meth.end() - 1
                mb_cb = _find_matching_brace(methods_inner, mb_ob)
                if mb_cb == -1:
                    continue
                mtext = methods_inner[mb_ob + 1:mb_cb]
                mline = methods_base + methods_inner.count("\n", 0, mb_ob + 1)
                bodies.append(BodySpan(
                    lang="chp", owner=f"{bare}.{mname}",
                    file=filename, body_start_line=mline, text=mtext,
                ))
    return imports, bodies


# =========================================================================
#  CHP / HSE AST  (mirrors act/lang.h act_chp_lang_t)
# =========================================================================

@dataclass
class Node:
    """A CHP AST node.  type ∈ {semi, comma, skip, assign, send, recv,
    select, loop, doloop, func, macro, semiloop, commaloop, block}."""
    type: str
    label: Optional[str] = None
    # children depending on type:
    items: list = field(default_factory=list)   # semi/comma list
    guard: "Expr" = None
    gc: list = field(default_factory=list)        # list of (guard_expr, stmt) for select/loop
    stmt: "Node" = None                           # loop body for semiloop/commaloop
    loop_id: str = None
    loop_lo: "Expr" = None
    loop_hi: "Expr" = None
    # for assign/send/recv/func:
    lhs_id: str = None       # assignment target / channel / macro target
    rhs: "Expr" = None        # assignment expression / sent value
    recv_var: str = None      # receive variable
    func_name: str = None
    func_args: list = field(default_factory=list)  # list of (is_str, value)
    src_line: int = 0
    raw: str = ""

    def short(self) -> str:
        return node_short(self)


# ---------------------------------------------------------------------------
#  Expression AST  (subset of act expr.m4 that appears in CHP)
# ---------------------------------------------------------------------------
@dataclass
class Expr:
    kind: str        # 'var','int','bool','str','unop','binop','ternary',
                     # 'bitfield','concat','func','probe','self'
    val: str = ""
    op: str = ""
    l: "Expr" = None
    r: "Expr" = None
    args: list = field(default_factory=list)   # for concat / func args
    # for 'var': the full dotted/bracketed identifier as a string
    name: str = ""
    bits_lo: int = 0
    bits_hi: int = 0

    def names(self) -> set:
        """Return the set of *variable/channel identifiers* read by this
        expression.  Bit-slices and dotted fields are flattened to their
        root name for hazard purposes (e.g. `a.b{3..2}` → {'a.b'}).
        """
        return _expr_names(self)


def _expr_names(e: Expr) -> set:
    if e is None:
        return set()
    k = e.kind
    if k == "var":
        return {e.name}
    if k in ("int", "bool", "str", "self"):
        return set()
    if k == "unop":
        return _expr_names(e.l)
    if k == "binop":
        return _expr_names(e.l) | _expr_names(e.r)
    if k == "ternary":
        return (_expr_names(e.l) | _expr_names(e.r.l) | _expr_names(e.r.r)
                if e.r is not None else _expr_names(e.l))
    if k == "bitfield":
        # the LHS is a var we *read*
        return _expr_names(e.l)
    if k == "concat":
        s = set()
        for a in e.args:
            s |= _expr_names(a)
        return s
    if k == "func":
        s = set()
        for a in e.args:
            s |= _expr_names(a)
        return s
    if k == "probe":
        return {e.name}
    return set()


# =========================================================================
#  Parser  (recursive descent over the CHP/HSE grammar, lang.m4)
# =========================================================================

class ParseError(Exception):
    pass


class ChpParser:
    """Recursive-descent parser for the interior of a chp{}/hse{} block.

    Grammar (simplified from act/lang.m4), `,` binds tighter than `;`:

        body_top  ::= par_body ( "||" par_body )*           # nondet at top
        par_body  ::= body
        body      ::= comma_list ( ";" comma_list )*        # SEMI
        comma_list::= body_item ( "," body_item )*          # COMMA (parallel)
        body_item ::= [ ID ":" ] stmt
        stmt      ::= base_stmt | select | loop | semiloop | commaloop
        base_stmt ::= skip | assign | send | recv | log/func | macrocall
                   | "(" body ")"
        select    ::= "[" gc ( "[]" gc )* "]" | "[|" gc ( "[]" gc )* "|]"
        gc        ::= [guard] [ "->" stmt ]   (guard may be "else"/"true")
        loop     ::= "*" select | "*" "[" "]"  (infinite)
        doloop   ::= "*" stmt "<-" guard
        semiloop ::= "(" ";" ID ":" range ":" body ")"
        commaloop::= "(" "," ID ":" range ":" body ")"
    """

    def __init__(self, toks):
        self.toks = toks
        self.i = 0

    # -- token helpers --
    def peek(self, off=0):
        j = self.i + off
        return self.toks[j] if j < len(self.toks) else None

    def eof(self):
        return self.i >= len(self.toks)

    def cur(self):
        return self.toks[self.i] if self.i < len(self.toks) else None

    def at_op(self, *ops):
        t = self.cur()
        return t is not None and t.kind == "OP" and t.text in ops

    def _at_nondet_close(self) -> bool:
        """True at the '|' that closes a nondet selection '[| ... |]', i.e.
        a '|' immediately followed by ']'."""
        return (self.at_op("|") and self.peek(1) is not None
                and self.peek(1).kind == "OP" and self.peek(1).text == "]")

    def _at_value_terminator(self) -> bool:
        """True when the current position cannot start a send-value / recv-var
        expression: a statement/sequence terminator, '->', '[]', the nondet
        close '|]', or EOF."""
        return (self.eof() or self.at_op(";", ",", "}", ")", "]", "||",
                                      "->", "[]", "!")
                or self._at_nondet_close())

    def at_kw(self, *kws):
        t = self.cur()
        return t is not None and t.kind == "ID" and t.text in kws

    def eat_op(self, op):
        if self.at_op(op):
            t = self.cur()
            self.i += 1
            return t
        return None

    def expect_op(self, op):
        if not self.at_op(op):
            t = self.cur()
            raise ParseError(
                f"expected '{op}' but got {t.text if t else 'EOF'}"
                f" at line {t.line if t else '?'}")
        t = self.cur()
        self.i += 1
        return t

    # ---- top ----
    def parse(self) -> Node:
        n = self.parse_body_top()
        return n

    def parse_body_top(self) -> Node:
        # { par_body "||" }*  — "||" top-level nondeterministic composition
        parts = [self.parse_par_body()]
        while self.at_op("||"):
            self.i += 1
            parts.append(self.parse_par_body())
        if len(parts) == 1:
            return parts[0]
        return Node(type="comma", items=parts,
                   src_line=parts[0].src_line)

    # tokens that terminate a chp_body sequence (the body is between one
    # of these and either a ';' or a ',').  '||' is the top-level nondet
    # composition separator; '|' closes a nondet selection.
    _SEQ_TERM = ("}", ")", "]", "[]", "<-", "||", "|")

    def parse_par_body(self) -> Node:
        return self.parse_body()

    def parse_body(self) -> Node:
        # { comma_list ";" }*  → SEMI
        items = [self.parse_comma_list()]
        while self.at_op(";"):
            self.i += 1
            if self.eof() or self.at_op(*self._SEQ_TERM):
                # trailing ; is illegal in ACT, but be lenient
                break
            items.append(self.parse_comma_list())
        if len(items) == 1:
            return items[0]
        return Node(type="semi", items=items, src_line=items[0].src_line)

    def parse_comma_list(self) -> Node:
        # { body_item "," }* → COMMA
        items = [self.parse_body_item()]
        while self.at_op(","):
            self.i += 1
            items.append(self.parse_body_item())
        if len(items) == 1:
            return items[0]
        return Node(type="comma", items=items, src_line=items[0].src_line)

    def parse_body_item(self) -> Node:
        # optional label "ID:"
        label = None
        # A label is "ID :" followed by a statement; but ":" is also used in
        # ternary and ranges.  We only treat "ID :" at statement start as a
        # label if what follows the ':' is a statement keyword/starter.
        if (self.cur() and self.cur().kind == "ID"
                and self.peek(1) and self.peek(1).kind == "OP"
                and self.peek(1).text == ":"
                and self._looks_like_label()):
            label = self.cur().text
            self.i += 2
        n = self.parse_stmt()
        n.label = label
        return n

    def _looks_like_label(self) -> bool:
        # peek past "ID :" — a label is followed by a statement, not an
        # expression continuation.  Statement starters: skip, [, *, (, ID
        # (assign/send/recv/func/macro).  Heuristic: if the token after ':'
        # is an ID that is followed by := ! ? ( -> . then it's a statement.
        nxt = self.peek(2)
        if nxt is None:
            return False
        if nxt.kind == "ID" and nxt.text in ("skip", "true", "false", "else"):
            return True
        if nxt.kind == "OP" and nxt.text in ("[", "*", "("):
            return True
        if nxt.kind == "ID":
            # ID followed by := ! ? . ( macro-ish
            nx2 = self.peek(3)
            if nx2 and nx2.kind == "OP" and nx2.text in (":=", "!", "?", ".", "(", "["):
                return True
        return False

    # ---- statements ----
    def parse_stmt(self) -> Node:
        t = self.cur()
        if t is None:
            raise ParseError("unexpected EOF in statement")
        # skip
        if t.kind == "ID" and t.text == "skip":
            self.i += 1
            return Node(type="skip", src_line=t.line, raw="skip")
        # loop:  "*[" ... "]"   (the '*' and '[' are a paired opener)
        if (t.kind == "OP" and t.text == "*"
                and self.peek(1) and self.peek(1).kind == "OP"
                and self.peek(1).text == "["):
            return self.parse_loop()
        # selection:  "[" ... "]"
        if t.kind == "OP" and t.text == "[":
            return self.parse_select()
        if t.kind == "OP" and t.text == "(":
            # could be "( body )" grouping, or "(; i : N : body)" /
            # "(, i : N : body)" replication, or "(|| i : N : body)"
            return self.parse_paren()
        # log/assert/warn/log_st/log_p/log_nl / external func call
        if t.kind == "ID" and self.peek(1) and self.peek(1).kind == "OP" \
                and self.peek(1).text == "(":
            # function-style call: could be log(...)/assert(...)/warn(...) or
            # a user-defined external function call used as a statement.
            return self.parse_func_call()
        # macro call: id . id ( ... )   (and possibly id.id.id.( ... ))
        if (t.kind == "ID" and self.peek(1) and self.peek(1).kind == "OP"
                and self.peek(1).text == "."):
            # could be a macro call; check that a '(' eventually follows the
            # dotted chain.  Otherwise it's an assignment whose LHS is a
            # dotted struct field.
            return self.parse_dotted_lhs_or_macro()
        # assignment / send / recv : starts with an ID (the LHS / channel)
        if t.kind == "ID":
            return self.parse_assign_send_recv()
        if t.kind == "OP" and t.text == "@":
            # @label used as a statement? rare; treat as skip-ish
            # (won't happen in chp normally)
            raise ParseError(f"@label unexpected at line {t.line}")
        raise ParseError(f"unexpected token {t.text!r} at line {t.line}")

    def _scan_top_level(self, stops):
        """Scan forward from self.i, respecting nesting of ( [ {, until we
        hit one of the `stops` token-texts at top level (depth 0).  Returns
        the index of that token, or None if not found before EOF / a deeper
        close.  Used to disambiguate *[ ... ] loop bodies."""
        depth = 0
        j = self.i
        n = len(self.toks)
        while j < n:
            t = self.toks[j]
            if t.kind == "OP" and t.text in ("(", "[", "{"):
                depth += 1
            elif t.kind == "OP" and t.text in (")", "]", "}"):
                if depth == 0:
                    return None  # closed before finding a stop
                depth -= 1
            elif depth == 0 and t.kind == "OP" and t.text in stops:
                return j
            j += 1
        return None

    def _find_arrow_or_close(self):
        """Scan from self.i for a '->' at ANY nesting depth before the
        matching top-level ']' (or '|]').  Returns True if an '->' exists
        (i.e. this is NOT a bare-wait select).  Used to disambiguate
        '[ guard ]' (bare wait) from '[ guard -> stmt ]' (real select),
        including replicated guarded commands '([]i:N: g -> s)'."""
        depth = 0
        j = self.i
        n = len(self.toks)
        while j < n:
            t = self.toks[j]
            if t.kind == "OP" and t.text in ("(", "[", "{"):
                depth += 1
            elif t.kind == "OP" and t.text in (")", "]", "}"):
                if depth == 0:
                    return False  # hit the closing ']' with no '->' seen
                depth -= 1
            elif t.kind == "OP" and t.text == "->":
                return True
            j += 1
        return False

    def parse_select(self) -> Node:
        # "[" { guarded_cmd "[]" }* "]"   OR   "[" wbool_expr "]"  (bare wait)
        # OR nondet "[|" ... "|]"
        t = self.cur()  # '['
        self.i += 1
        nondet = False
        if self.at_op("|"):
            nondet = True
            self.i += 1
        # bare-wait form:  [ wbool_expr ]   — no '->' before the closing ']'
        is_bare_wait = not self._find_arrow_or_close()
        if is_bare_wait:
            guard = self.parse_expr_trailing()
            if nondet:
                self.expect_op("|")
            self.expect_op("]")
            return Node(type="select", gc=[(guard, None)], src_line=t.line)
        gc = [self.parse_gc(is_first=True)]
        while self.at_op("[]"):
            self.i += 1
            gc.append(self.parse_gc(is_first=False))
        if nondet:
            self.expect_op("|")
        self.expect_op("]")
        return Node(type="select", gc=gc, src_line=t.line)

    def parse_loop(self) -> Node:
        # "*[" chp_body [ "<-" wbool ] "]"   (form 1: chp_body sequence)
        # "*[" { guarded_cmd "[]" }* "]"     (form 2: guarded-command list)
        # The two forms are disambiguated by whether a top-level "->"
        # appears before the matching "]" (or a "<-").
        star = self.cur()  # '*'
        self.i += 1   # consume '*'
        self.expect_op("[")  # consume '[' (the "*[" opener)
        # decide: guarded-command-list vs plain chp_body
        stop = self._scan_top_level({"->", "<-", "]"})
        is_gc_list = (stop is not None
                      and self.toks[stop].text == "->")
        if is_gc_list:
            gc = [self.parse_gc(is_first=True)]
            while self.at_op("[]"):
                self.i += 1
                gc.append(self.parse_gc(is_first=False))
            self.expect_op("]")
            return Node(type="loop", gc=gc, src_line=star.line)
        # plain chp_body form (a ';' -separated sequence)
        body = self.parse_body_top()
        if self.at_op("<-"):
            self.i += 1
            g = self.parse_expr()
            self.expect_op("]")
            return Node(type="doloop", gc=[(g, body)], src_line=star.line)
        self.expect_op("]")
        return Node(type="loop", gc=[(None, body)], src_line=star.line)

    def parse_gc(self, is_first: bool):
        # guarded_cmd = wbool_allow_chan_expr "->" chp_body
        #   (guard may be "else" (NULL guard) or "true")
        #   the chp_body after '->' is a full sequence that stops at '[]'/']'
        #   ALSO:  ([] i : lo [..hi] : guard "->" chp_body ")"  — a replicated
        #   guarded command that unrolls to [g0->S0 [] g1->S1 ...].  We model
        #   it as a single guard->stmt (the loop var is local/pint).
        t = self.cur()
        guard = None
        if self.at_op("]"):
            return (None, None)
        if (self.at_op("(") and self.peek(1) and self.peek(1).kind == "OP"
                and self.peek(1).text == "[]"):
            # replicated guarded command
            self.i += 2  # ( []
            # loop var : lo [..hi] : guard -> stmt )
            if self.cur() and self.cur().kind == "ID":
                self.i += 1  # loop var (local pint)
            self.expect_op(":")
            self.parse_expr()  # lo
            if self.at_op(".."):
                self.i += 1
                self.parse_expr()  # hi
            self.expect_op(":")
            g = self.parse_expr_trailing()
            self.expect_op("->")
            s = self.parse_body_top()
            self.expect_op(")")
            return (g, s)
        if self.at_kw("else"):
            self.i += 1
            guard = None  # else sentinel
        elif self.at_kw("true"):
            self.i += 1
            guard = self.parse_expr_trailing()
        else:
            guard = self.parse_expr_trailing()
        stmt = None
        if self.at_op("->"):
            self.i += 1
            stmt = self.parse_body_top()
        return (guard, stmt)

    def parse_paren(self) -> Node:
        # "( body )" grouping, "(; i : N : body)", "(, i : N : body)",
        # "(|| i : N : body)"
        t = self.cur()  # '('
        self.i += 1
        if self.at_op(";"):
            self.i += 1
            return self._parse_replication("semiloop", t)
        if self.at_op(","):
            self.i += 1
            return self._parse_replication("commaloop", t)
        if self.at_op("||"):
            self.i += 1
            return self._parse_replication("commaloop", t)  # || replication = parallel
        # plain grouping
        body = self.parse_body_top()
        self.expect_op(")")
        return body

    def _parse_replication(self, kind: str, open_tok) -> Node:
        # already consumed "(;" or "(," or "(||"
        # ID ":" lo [".." hi] ":" body ")"
        if self.cur() is None or self.cur().kind != "ID":
            raise ParseError("expected loop variable in replication")
        var = self.cur().text
        self.i += 1
        self.expect_op(":")
        lo = self.parse_expr()
        hi = None
        if self.at_op(".."):
            self.i += 1
            hi = self.parse_expr()
        self.expect_op(":")
        body = self.parse_body_top()
        self.expect_op(")")
        return Node(type=kind, loop_id=var, loop_lo=lo, loop_hi=hi,
                    stmt=body, src_line=open_tok.line)

    # ---- expressions ----
    # A CHP guard can be a bare channel-probe expression; ACT allows a
    # channel *as* a value in a guard.  We treat anything up to "->" or "[]"
    # or "]" as the guard expression.
    def parse_expr_trailing(self) -> Expr:
        return self.parse_expr(stop_at_arrow=True)

    def parse_expr(self, stop_at_arrow: bool = False) -> Expr:
        return self.parse_query(stop_at_arrow)

    # Precedence climbing.  ACT operator precedence (high→low), per the
    # language guide:
    #   ~ !            (unary)
    #   * / %
    #   + -
    #   << >> >>>      (shifts; also < in some contexts)
    #   < > <= >= = !=
    #   &
    #   ^
    #   |
    #   ?              (ternary)
    # We don't need perfect widths — only the *names read*.  But we still
    # parse properly so a stray operator doesn't confuse statement boundaries.

    _PREC = {
        "|": 1, "^": 2, "&": 3,
        "=": 4, "!=": 4, "<": 5, ">": 5, "<=": 5, ">=": 5,
        "<<": 6, ">>": 6, ">>>": 6,
        "+": 7, "-": 7,
        "*": 8, "/": 8, "%": 8,
    }

    def parse_query(self, stop_at_arrow: bool) -> Expr:
        e = self.parse_binop(1, stop_at_arrow)
        # ternary  cond ? a : b   (ACT uses single '&','|','~' but ternary is '?')
        if self.at_op("?"):
            self.i += 1
            a = self.parse_binop(1, stop_at_arrow)
            self.expect_op(":")
            b = self.parse_binop(1, stop_at_arrow)
            return Expr(kind="ternary", op="?", l=e,
                        r=Expr(kind="binop", op=":", l=a, r=b))
        return e

    def _is_expr_op(self, t) -> bool:
        if t is None or t.kind != "OP":
            return False
        return t.text in self._PREC

    def parse_binop(self, min_prec: int, stop_at_arrow: bool) -> Expr:
        left = self.parse_unary(stop_at_arrow)
        while True:
            t = self.cur()
            if t is None:
                break
            if stop_at_arrow and t.kind == "OP" and t.text in ("->", "[]", "]"):
                break
            # The closing '|' of a nondet selection '[| ... |]' is a '|'
            # immediately followed by ']'.  This is NEVER a bitwise-OR operand
            # (you cannot have 'a | ]'), so stop regardless of stop_at_arrow.
            if (t.kind == "OP" and t.text == "|"
                    and self.peek(1) and self.peek(1).kind == "OP"
                    and self.peek(1).text == "]"):
                break
            if not self._is_expr_op(t):
                break
            prec = self._PREC[t.text]
            if prec < min_prec:
                break
            op = t.text
            self.i += 1
            # right-assoc shifts in ACT? ACT shifts are left-assoc; we use
            # standard left-assoc here (only names matter).
            right = self.parse_binop(prec + 1, stop_at_arrow)
            left = Expr(kind="binop", op=op, l=left, r=right)
        return left

    def parse_unary(self, stop_at_arrow: bool) -> Expr:
        t = self.cur()
        if t is None:
            raise ParseError("unexpected EOF in expression")
        if t.kind == "OP" and t.text in ("~", "!", "-"):
            self.i += 1
            sub = self.parse_unary(stop_at_arrow)
            return Expr(kind="unop", op=t.text, l=sub)
        if t.kind == "OP" and t.text == "#":
            # probe prefix: #A  → reads channel A
            self.i += 1
            sub = self.parse_unary(stop_at_arrow)
            if sub.kind == "var":
                return Expr(kind="probe", name=sub.name)
            return Expr(kind="probe", name=str(sub))
        return self.parse_primary(stop_at_arrow)

    def parse_primary(self, stop_at_arrow: bool) -> Expr:
        t = self.cur()
        if t is None:
            raise ParseError("unexpected EOF in primary")
        if t.kind == "NUM":
            self.i += 1
            return Expr(kind="int", val=t.text)
        if t.kind == "STRING":
            self.i += 1
            return Expr(kind="str", val=t.text)
        if t.kind == "ID" and t.text in ("true", "false"):
            self.i += 1
            return Expr(kind="bool", val=t.text)
        if t.kind == "ID" and t.text == "self":
            self.i += 1
            e = Expr(kind="self")
            # self{i} bit-slice / self[i] index can follow
            if self.at_op("{"):
                self.i += 1
                self.parse_expr()
                if self.at_op(".."):
                    self.i += 1
                    self.parse_expr()
                self.expect_op("}")
                e = Expr(kind="bitfield", l=e, bits_lo=0, bits_hi=0)
            return e
        if t.kind == "ID" and t.text == "selfack":
            self.i += 1
            return Expr(kind="self")
        # built-in conversions int(...) bool(...) int(.,w) used as values
        if (t.kind == "ID" and t.text in ("int", "bool")
                and self.peek(1) and self.peek(1).kind == "OP"
                and self.peek(1).text == "("):
            return self.parse_func_expr()
        # bitwidth(x) — builtin returning pint, but can appear in CHP? rare
        if (t.kind == "ID" and t.text == "bitwidth"
                and self.peek(1) and self.peek(1).kind == "OP"
                and self.peek(1).text == "("):
            return self.parse_func_expr()
        # a function call used as a value: e.g. alu(a,b,f3,f7)
        if (t.kind == "ID" and self.peek(1) and self.peek(1).kind == "OP"
                and self.peek(1).text == "("):
            # user-defined function in expression position
            return self.parse_func_expr()
        # parenthesized expression — OR a replicated fold
        #   (& i : lo [..hi] : expr)   (| i : ... : expr)
        #   (^ i : ... : expr)  (+ i : ... : expr)  (* i : ... : expr)
        if t.kind == "OP" and t.text == "(":
            if (self.peek(1) and self.peek(1).kind == "OP"
                    and self.peek(1).text in ("&", "|", "^", "+", "*")):
                return self._parse_repl_expr_fold()
            self.i += 1
            e = self.parse_expr(stop_at_arrow=False)
            self.expect_op(")")
            return e
        # concatenation { e1, e2, ... }  (bits joined, first = MSBs)
        if t.kind == "OP" and t.text == "{":
            self.i += 1
            args = []
            if not self.at_op("}"):
                args.append(self.parse_expr())
                while self.at_op(","):
                    self.i += 1
                    args.append(self.parse_expr())
            self.expect_op("}")
            return Expr(kind="concat", args=args)
        # identifier (possibly dotted, possibly array-indexed, possibly
        # bit-sliced)
        if t.kind == "ID":
            return self.parse_lvalue_expr(stop_at_arrow)
        raise ParseError(f"unexpected token in expression: {t.text!r} @ {t.line}")

    def parse_func_expr(self) -> Expr:
        t = self.cur()
        name = t.text
        self.i += 1  # ID
        self.expect_op("(")
        args = []
        if not self.at_op(")"):
            args.append(self.parse_expr())
            while self.at_op(","):
                self.i += 1
                args.append(self.parse_expr())
        self.expect_op(")")
        return Expr(kind="func", name=name, args=args)

    def _parse_repl_expr_fold(self) -> Expr:
        # (& i : lo [..hi] : expr)  — a replicated AND/OR/XOR/+/− fold.
        # The loop variable is local (a pint); the fold reads whatever the
        # body reads.  We return a "func" node whose args is just the body,
        # so _expr_names picks up the body's variables.
        self.expect_op("(")
        op = self.cur().text  # & | ^ + *
        self.i += 1
        if self.cur() is None or self.cur().kind != "ID":
            raise ParseError("expected loop variable in replicated fold")
        self.i += 1  # loop var
        self.expect_op(":")
        self.parse_expr()  # lo (discarded; runtime value irrelevant for names)
        if self.at_op(".."):
            self.i += 1
            self.parse_expr()  # hi
        self.expect_op(":")
        body = self.parse_expr(stop_at_arrow=False)
        self.expect_op(")")
        return Expr(kind="func", name="fold_" + op, args=[body])

    def _read_dotted_id(self) -> str:
        """Read a possibly-dotted, possibly-indexed identifier and return its
        canonical string form (root name for hazard tracking)."""
        parts = []
        t = self.cur()
        if t is None or t.kind != "ID":
            raise ParseError("expected identifier")
        parts.append(t.text)
        self.i += 1
        while True:
            if self.at_op("."):
                self.i += 1
                if self.cur() is None or self.cur().kind != "ID":
                    raise ParseError("expected field after '.'")
                parts.append(self.cur().text)
                self.i += 1
                continue
            if self.at_op("["):
                # array index — read the inside, but collapse to root name
                # (we don't track per-element deps; the whole array is one
                #  hazard locus, which is the safe over-approximation).
                self.i += 1
                # consume to matching ']'
                depth = 1
                while depth > 0 and not self.eof():
                    if self.at_op("["):
                        depth += 1
                    elif self.at_op("]"):
                        depth -= 1
                    if depth > 0:
                        self.i += 1
                if self.at_op("]"):
                    self.i += 1
                continue
            break
        return ".".join(parts)

    def parse_lvalue_expr(self, stop_at_arrow: bool) -> Expr:
        t = self.cur()
        name = self._read_dotted_id()
        # bit-slice:  id{b..a} or id{b}
        if self.at_op("{"):
            self.i += 1
            lo = self.parse_expr()
            hi = None
            if self.at_op(".."):
                self.i += 1
                hi = self.parse_expr()
            self.expect_op("}")
            # represent as bitfield of the var
            v = Expr(kind="var", name=name)
            return Expr(kind="bitfield", l=v, bits_lo=0, bits_hi=0)
        # concatenation { e1, e2, ... } — but that's only valid as the *start*
        # of a primary, and we already consumed the id.  Skip.
        return Expr(kind="var", name=name)

    # ---- assignment / send / recv ----
    def parse_assign_send_recv(self) -> Node:
        t = self.cur()  # ID
        # read the dotted/channel LHS
        lhs_str = self._read_dotted_id()
        # bit-slice on LHS allowed: x{4..2} := ...
        if self.at_op("{"):
            self.i += 1
            # consume to '}'
            depth = 1
            while depth > 0 and not self.eof():
                if self.at_op("{"):
                    depth += 1
                elif self.at_op("}"):
                    depth -= 1
                if depth > 0:
                    self.i += 1
            if self.at_op("}"):
                self.i += 1
        # now we see one of:  :=  (assign), ! (send), ? (recv), + or - (set)
        if self.at_op(":="):
            self.i += 1
            rhs = self.parse_expr()
            return Node(type="assign", lhs_id=lhs_str, rhs=rhs,
                        src_line=t.line,
                        raw=self._raw_between(t, self.cur()))
        if self.at_op("!"):
            return self._parse_send(lhs_str, t)
        if self.at_op("?"):
            return self._parse_recv(lhs_str, t)
        if self.at_op("+"):
            self.i += 1
            return Node(type="assign", lhs_id=lhs_str,
                        rhs=Expr(kind="bool", val="true"),
                        src_line=t.line, raw=f"{lhs_str}+")
        if self.at_op("-"):
            # could be x- (set false) or the start of an expression? In
            # statement position after an LHS, x- is "set false".
            self.i += 1
            return Node(type="assign", lhs_id=lhs_str,
                        rhs=Expr(kind="bool", val="false"),
                        src_line=t.line, raw=f"{lhs_str}-")
        raise ParseError(
            f"expected :=, !, ?, +, or - after identifier {lhs_str!r} "
            f"at line {t.line}; got {self.cur().text if self.cur() else 'EOF'}")

    def _parse_send(self, lhs_str, t) -> Node:
        # X!e   or   X!   or   X!e?v   (exchange)   or   X!+ / X!-
        self.expect_op("!")
        flavor = 0
        if self.at_op("+"):
            self.i += 1; flavor = 1
        elif self.at_op("-"):
            self.i += 1; flavor = 2
        e = None
        if not self._at_value_terminator():
            # there is an expression (or a '?')
            # X? exchange handled separately; for send, an expr or X!e?v
            e = self.parse_expr()
        var = None
        if self.at_op("?"):
            self.i += 1
            if self.at_op("+"):
                self.i += 1
            elif self.at_op("-"):
                self.i += 1
            # optional bool()/int() conversion
            if self.cur() and self.cur().kind == "ID" \
                    and self.cur().text in ("bool", "int") \
                    and self.peek(1) and self.peek(1).kind == "OP" \
                    and self.peek(1).text == "(":
                self.i += 2  # bool/int (
                var = self._read_dotted_id()
                self.expect_op(")")
            else:
                var = self._read_dotted_id()
        return Node(type="send", lhs_id=lhs_str, rhs=e, recv_var=var,
                    src_line=t.line, raw=self._raw_between(t, self.cur()))

    def _parse_recv(self, lhs_str, t) -> Node:
        # X?v   or   X?   or   X?v!e (exchange)   or   X?+ / X?-
        self.expect_op("?")
        flavor = 0
        if self.at_op("+"):
            self.i += 1; flavor = 1
        elif self.at_op("-"):
            self.i += 1; flavor = 2
        var = None
        # optional conversion bool(v)/int(v)
        if self.cur() and self.cur().kind == "ID" \
                and self.cur().text in ("bool", "int") \
                and self.peek(1) and self.peek(1).kind == "OP" \
                and self.peek(1).text == "(":
            self.i += 2
            var = self._read_dotted_id()
            self.expect_op(")")
        elif not self._at_value_terminator():
            var = self._read_dotted_id()
        e = None
        if self.at_op("!"):
            self.i += 1
            if self.at_op("+"):
                self.i += 1
            elif self.at_op("-"):
                self.i += 1
            e = self.parse_expr()
        return Node(type="recv", lhs_id=lhs_str, recv_var=var, rhs=e,
                    src_line=t.line, raw=self._raw_between(t, self.cur()))

    def parse_func_call(self) -> Node:
        t = self.cur()
        name = t.text
        self.i += 1  # ID
        self.expect_op("(")
        args = []
        if not self.at_op(")"):
            args.append(self._parse_log_arg())
            while self.at_op(","):
                self.i += 1
                args.append(self._parse_log_arg())
        self.expect_op(")")
        return Node(type="func", func_name=name, func_args=args,
                    src_line=t.line, raw=self._raw_between(t, self.cur()))

    def _parse_log_arg(self):
        t = self.cur()
        if t is None:
            raise ParseError("EOF in func args")
        if t.kind == "STRING":
            self.i += 1
            return (True, t.text)
        e = self.parse_expr()
        return (False, e)

    def parse_dotted_lhs_or_macro(self) -> Node:
        # id . id ... — could be a macro call or an assignment to a struct field
        t = self.cur()
        # read the dotted chain (collapsing array subscripts [..] into the
        # root name, since we track hazards per root identifier), stopping if
        # we hit '(' (macro) or ':='/'+'/'-'/'!'/'?'/'{' (assign/send/recv/slice).
        parts = []
        parts.append(self.cur().text)
        self.i += 1
        is_macro = False
        while True:
            if self.at_op("."):
                self.i += 1
                if self.cur() is None or self.cur().kind != "ID":
                    raise ParseError("expected field name after '.'")
                parts.append(self.cur().text)
                self.i += 1
                continue
            if self.at_op("["):
                # array index — consume to matching ']'
                self.i += 1
                depth = 1
                while depth > 0 and not self.eof():
                    if self.at_op("["):
                        depth += 1
                    elif self.at_op("]"):
                        depth -= 1
                    if depth > 0:
                        self.i += 1
                if self.at_op("]"):
                    self.i += 1
                continue
            break
        # bit-slice allowed on LHS
        if self.at_op("{"):
            self.i += 1
            depth = 1
            while depth > 0 and not self.eof():
                if self.at_op("{"):
                    depth += 1
                elif self.at_op("}"):
                    depth -= 1
                if depth > 0:
                    self.i += 1
            if self.at_op("}"):
                self.i += 1
        full = ".".join(parts)
        if self.at_op("("):
            # macro call:  id.field...( args )
            self.expect_op("(")
            args = []
            if not self.at_op(")"):
                args.append(self._parse_log_arg())
                while self.at_op(","):
                    self.i += 1
                    args.append(self._parse_log_arg())
            self.expect_op(")")
            # macro target is the instance (first part)
            return Node(type="macro", lhs_id=parts[0],
                        func_name=parts[-1] if len(parts) > 1 else name_or(full),
                        func_args=args, src_line=t.line,
                        raw=self._raw_between(t, self.cur()))
        if self.at_op(":="):
            self.i += 1
            rhs = self.parse_expr()
            return Node(type="assign", lhs_id=full, rhs=rhs,
                        src_line=t.line, raw=self._raw_between(t, self.cur()))
        if self.at_op("+"):
            self.i += 1
            return Node(type="assign", lhs_id=full,
                        rhs=Expr(kind="bool", val="true"),
                        src_line=t.line, raw=f"{full}+")
        if self.at_op("-"):
            self.i += 1
            return Node(type="assign", lhs_id=full,
                        rhs=Expr(kind="bool", val="false"),
                        src_line=t.line, raw=f"{full}-")
        if self.at_op("!"):
            return self._parse_send(full, t)
        if self.at_op("?"):
            return self._parse_recv(full, t)
        raise ParseError(f"unexpected token after dotted id {full!r} @ {t.line}")

    # raw text between two tokens (for labels)
    def _raw_between(self, a, b) -> str:
        # best-effort: just return a short marker; full raw text isn't needed
        return ""


def name_or(s):
    return s


# =========================================================================
#  Read/write set computation  (mirrors act/lang_chp.cc _compute_rw_sets)
# =========================================================================

@dataclass
class RWSet:
    reads: set = field(default_factory=set)
    writes: set = field(default_factory=set)
    # channels used in a blocking communication (send/recv) — these are
    # sequentializing via the CSP handshake, not just data hazards.
    channels: set = field(default_factory=set)


def _add_id_rw(rw: RWSet, name: Optional[str], is_write: bool):
    if not name:
        return
    # normalize: collapse array subscripts already done; keep root
    if is_write:
        rw.writes.add(name)
    else:
        rw.reads.add(name)


def compute_rw(node: Node) -> RWSet:
    """Compute the read/write set of a CHP AST node, following the ACT
    reference: assign writes id (reads expr); send/recv write the *channel*
    and the var; func/log reads its args; select/loop read guards and
    their bodies; semi/comma union their children."""
    rw = RWSet()
    if node is None:
        return rw
    t = node.type
    if t in ("semi", "comma"):
        for c in node.items:
            r = compute_rw(c)
            rw.reads |= r.reads
            rw.writes |= r.writes
            rw.channels |= r.channels
    elif t == "skip":
        pass
    elif t == "assign":
        _collect_expr_reads(rw, node.rhs)
        _add_id_rw(rw, node.lhs_id, True)
    elif t in ("send", "recv"):
        # the channel is *both* a synchronization locus and (for the
        # handshake) a write on this end.  The var is written (recv) or
        # read (send value).  An exchange does both.
        _add_id_rw(rw, node.lhs_id, True)   # channel participates
        rw.channels.add(node.lhs_id)
        if node.recv_var:
            if t == "recv":
                _add_id_rw(rw, node.recv_var, True)
            else:  # send's ?var is a receive in an exchange
                _add_id_rw(rw, node.recv_var, True)
        if node.rhs is not None:
            _collect_expr_reads(rw, node.rhs)
    elif t in ("select", "loop", "doloop"):
        for (g, s) in node.gc:
            if g is not None:
                _collect_expr_reads(rw, g)
            if s is not None:
                r = compute_rw(s)
                rw.reads |= r.reads
                rw.writes |= r.writes
                rw.channels |= r.channels
    elif t == "func":
        for (is_str, v) in node.func_args:
            if not is_str:
                _collect_expr_reads(rw, v)
    elif t == "macro":
        # a macro inlines a CHP fragment; conservatively, the instance is
        # both read and written (it owns channels/ports).  Args: variables
        # passed by reference may be written.
        _add_id_rw(rw, node.lhs_id, True)
        for (is_str, v) in node.func_args:
            if not is_str:
                _add_id_rw(rw, getattr(v, "name", None), True)
                _collect_expr_reads(rw, v)
    elif t in ("semiloop", "commaloop"):
        if node.stmt is not None:
            r = compute_rw(node.stmt)
            rw.reads |= r.reads
            rw.writes |= r.writes
            rw.channels |= r.channels
    # block / others: ignore
    return rw


def _collect_expr_reads(rw: RWSet, e: Expr):
    if e is None:
        return
    for n in e.names():
        _add_id_rw(rw, n, False)


# =========================================================================
#  DAG construction
# =========================================================================

@dataclass
class DagNode:
    nid: int
    label: str           # short text of the statement / cluster
    line: int
    file: str
    reads: set = field(default_factory=set)
    writes: set = field(default_factory=set)
    channels: set = field(default_factory=set)
    detail: str = ""     # full-ish text


@dataclass
class DagEdge:
    src: int
    dst: int
    kind: str             # RAW / WAR / WAW / CONTROL / CHANNEL / SEQUENCE / SPURIOUS
    via: str = ""         # the variable/channel that forces the edge


@dataclass
class BodyDag:
    owner: str
    lang: str
    file: str
    start_line: int
    nodes: list = field(default_factory=list)   # list[DagNode]
    edges: list = field(default_factory=list)  # list[DagEdge]
    n_semicolons: int = 0
    n_spurious: int = 0
    n_necessary: int = 0


def _esc_label(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def node_short(n: Node) -> str:
    """One-line summary of a CHP statement for labelling a DAG node."""
    if n is None:
        return "<none>"
    t = n.type
    if t == "skip":
        return "skip"
    if t == "assign":
        if n.rhs is not None and n.rhs.kind == "bool":
            return f"{n.lhs_id}{'+' if n.rhs.val=='true' else '-'}"
        return f"{n.lhs_id} := …"
    if t == "send":
        s = f"{n.lhs_id}!"
        if n.rhs is not None:
            s += "…"
        if n.recv_var:
            s += f"?{n.recv_var}"
        return s
    if t == "recv":
        s = f"{n.lhs_id}?"
        if n.recv_var:
            s += n.recv_var
        if n.rhs is not None:
            s += "!…"
        return s
    if t == "func":
        return f"{n.func_name}(…)"
    if t == "macro":
        return f"{n.lhs_id}.{n.func_name}(…)"
    if t == "select":
        return "[ select ]"
    if t == "loop":
        return "*[ loop ]"
    if t == "doloop":
        return "*[…<-…]"
    if t == "semi":
        return "(…;…)"
    if t == "comma":
        return "(…,…)"
    if t == "semiloop":
        return f"(;{n.loop_id}:…)"
    if t == "commaloop":
        return f"(,{n.loop_id}:…)"
    return t


def _root(name: str) -> str:
    """The root identifier of a (possibly dotted) name, for hazard matching.

    ACT's conflict checker resolves names to electrical ``act_connection``
    nodes using full type information, which a surface parser doesn't have.
    Rooting a dotted name (``req_recv.rs1_addr`` → ``req_recv``) is the
    safe over-approximation: it never *misses* a real dependency (writing a
    struct then reading any field is caught), at the cost of occasionally
    marking a `;` as necessary when two disjoint fields of the same struct
    are touched (a human can see this from the edge label / tooltip).
    """
    return name.split(".")[0] if name else name


def _rooted(s: set) -> set:
    return {_root(x) for x in s}


def _hazard_kind(prev: RWSet, cur: RWSet) -> Optional[tuple]:
    """Return (kind, via) if there is a *real* sequentializing dependency
    from `prev` to `cur`, else None (→ SPURIOUS).

    A `;` is necessary iff one of:
      RAW : cur reads  something prev wrote
      WAR : cur writes something prev read
      WAW : cur writes something prev wrote
      CHANNEL: cur uses a channel that prev used on the *other* end
               (same channel sequentially synchronizes) — ACT's conflict
               checker forbids two parallel branches from both touching the
               same channel, so a shared channel forces sequencing.
      CONTROL: prev is a control statement (selection/loop) whose guards
               read variables that cur writes, or vice versa.  We model
               this via the read/write sets already (guards' reads are in
               prev.reads), so it's covered by RAW/WAR/WAW; this tag is
               reserved for the case where prev is a bare wait/loop.

    Matching is done on the *root* identifier (see _root) so that writing a
    struct variable and then reading one of its fields counts as RAW —
    a surface parser cannot resolve struct fields to nodes, so rooting is
    the conservative (never-miss-a-hazard) choice.
    """
    # channel sharing: ACT parallel conflict rule — two comma-branches may
    # not both touch the same channel.  So if prev.channels ∩ cur.channels
    # is non-empty, the `;` is forced (you can't put them in parallel).
    shared_ch = prev.channels & cur.channels
    if shared_ch:
        return ("CHANNEL", ",".join(sorted(shared_ch)))
    raw = _rooted(cur.reads) & _rooted(prev.writes)
    if raw:
        return ("RAW", ",".join(sorted(raw)))
    war = _rooted(cur.writes) & _rooted(prev.reads)
    if war:
        return ("WAR", ",".join(sorted(war)))
    waw = _rooted(cur.writes) & _rooted(prev.writes)
    if waw:
        return ("WAW", ",".join(sorted(waw)))
    return None


def _flatten_to_seq_clusters(node: Node, out: list, scope: str = "",
                             show_parallel: bool = False,
                             first_in_seq: bool = False):
    """Walk the AST and emit a list of "cluster" entries, one per maximal
    run of parallel/comma/leaf statements.  Only ACTUAL `;` operators
    produce a `;` edge; a `;` exists only between siblings of a `semi`
    node (including `;`s nested inside loop/select bodies, which are
    inlined so their edges show up in the same DAG).

    Each entry is a dict with keys:
      node        — the originating AST Node (for line/label)
      children    — for a parallel (comma) cluster, the list of branches
      kind        — 'comma'|'leaf'|'select'|'loop'|'doloop'|'semiloop'|'commaloop'
      scope       — nesting path (e.g. '*[0].sel[0]')
      link_prev   — True iff this cluster follows a `;` from the previous
                    emitted cluster (i.e. there is a real sequential edge).
                    The very first cluster of an inlined branch body is
                    link_prev=False (it is branch *content*, not a `;`).
    """
    if node is None:
        return
    t = node.type
    if t == "semi":
        for ci, c in enumerate(node.items):
            # item 0 inherits the caller's first_in_seq (False if this semi
            # is the start of an inlined branch body); every item after 0
            # is preceded by a `;`, so its first cluster link_prev=True.
            item_first = first_in_seq if ci == 0 else True
            _flatten_to_seq_clusters(c, out, scope, show_parallel,
                                      first_in_seq=item_first)
        return
    if t == "comma":
        kind = "comma-split" if show_parallel else "comma"
        out.append({"node": node, "children": node.items,
                    "is_control": False, "kind": kind,
                    "scope": scope, "link_prev": first_in_seq})
        return
    if t in ("select", "loop", "doloop"):
        out.append({"node": node, "children": [], "is_control": True,
                    "kind": t, "scope": scope,
                    "link_prev": first_in_seq})
        # inline each guarded-command body.  The body's first cluster is NOT
        # preceded by a `;` (it is the branch content), so first_in_seq=False.
        for gi, (g, s) in enumerate(node.gc):
            if s is not None:
                subscope = f"{scope}{t}[{gi}]."
                _flatten_to_seq_clusters(s, out, subscope, show_parallel,
                                          first_in_seq=False)
        return
    if t == "semiloop":
        out.append({"node": node, "children": [], "is_control": True,
                    "kind": "semiloop", "scope": scope,
                    "link_prev": first_in_seq})
        if node.stmt is not None:
            _flatten_to_seq_clusters(node.stmt, out, scope + ";[].",
                                    show_parallel, first_in_seq=False)
        return
    if t == "commaloop":
        out.append({"node": node, "children": [], "is_control": False,
                    "kind": "commaloop", "scope": scope,
                    "link_prev": first_in_seq})
        return
    # leaf
    out.append({"node": node, "children": [], "is_control": False,
                "kind": t, "scope": scope, "link_prev": first_in_seq})


def _cluster_rw(cluster: dict) -> RWSet:
    rw = RWSet()
    node = cluster["node"]
    kind = cluster["kind"]
    if kind in ("comma", "comma-split", "commaloop"):
        # union of all children
        for c in cluster.get("children", []):
            r = compute_rw(c)
            rw.reads |= r.reads
            rw.writes |= r.writes
            rw.channels |= r.channels
        if kind == "commaloop" and node.stmt is not None:
            r = compute_rw(node.stmt)
            rw.reads |= r.reads
            rw.writes |= r.writes
            rw.channels |= r.channels
    elif kind in ("select", "loop", "doloop"):
        for (g, s) in node.gc:
            if g is not None:
                _collect_expr_reads(rw, g)
            if s is not None:
                r = compute_rw(s)
                rw.reads |= r.reads
                rw.writes |= r.writes
                rw.channels |= r.channels
    elif kind == "semiloop":
        if node.stmt is not None:
            r = compute_rw(node.stmt)
            rw.reads |= r.reads
            rw.writes |= r.writes
            rw.channels |= r.channels
    else:
        r = compute_rw(node)
        rw.reads |= r.reads
        rw.writes |= r.writes
        rw.channels |= r.channels
    return rw


def _cluster_label(cluster: dict) -> str:
    node = cluster["node"]
    kind = cluster["kind"]
    scope = cluster.get("scope", "")
    prefix = (scope + " ") if scope else ""
    if kind == "comma":
        inner = ", ".join(node_short(c) for c in cluster["children"])
        return prefix + "{" + inner + "}"
    if kind == "comma-split":
        inner = " | ".join(node_short(c) for c in cluster["children"])
        return prefix + "{" + inner + "}"
    if kind == "commaloop":
        return prefix + f"(,{node.loop_id}: {node_short(node.stmt)})"
    if kind == "semiloop":
        return prefix + f"(;{node.loop_id}: {node_short(node.stmt)})"
    if kind in ("select", "loop", "doloop"):
        return prefix + node_short(node)
    return prefix + node_short(node)


def build_dag(body: BodySpan, show_parallel: bool = False) -> BodyDag:
    """Parse `body.text` into an AST, then build a DAG of the `;` spine."""
    toks = Lexer(body.text, line_offset=body.body_start_line - 1,
                 filename=body.file).tokens()
    try:
        ast = ChpParser(toks).parse()
    except ParseError as e:
        bd = BodyDag(owner=body.owner, lang=body.lang, file=body.file,
                     start_line=body.body_start_line)
        bd.nodes.append(DagNode(nid=0, label="<parse error>", line=body.body_start_line,
                                file=body.file, detail=str(e)))
        return bd

    bd = BodyDag(owner=body.owner, lang=body.lang, file=body.file,
                 start_line=body.body_start_line)

    clusters = []
    _flatten_to_seq_clusters(ast, clusters, "", show_parallel=show_parallel,
                              first_in_seq=False)

    # create a DAG node per cluster
    for idx, cl in enumerate(clusters):
        rw = _cluster_rw(cl)
        label = _cluster_label(cl)
        dn = DagNode(nid=idx, label=label, line=cl["node"].src_line,
                     file=body.file, reads=rw.reads, writes=rw.writes,
                     channels=rw.channels, detail=label)
        bd.nodes.append(dn)

    # edges: a `;` edge exists only where the next cluster has link_prev=True.
    # link_prev is set by the flattener exactly at the `;` boundaries of `semi`
    # nodes (including `;`s nested inside loop/select bodies).
    for i in range(1, len(clusters)):
        if not clusters[i].get("link_prev", False):
            continue
        prev_rw = _cluster_rw(clusters[i - 1])
        cur_rw = _cluster_rw(clusters[i])
        bd.n_semicolons += 1
        h = _hazard_kind(prev_rw, cur_rw)
        if h is None:
            bd.n_spurious += 1
            bd.edges.append(DagEdge(src=i - 1, dst=i, kind="SPURIOUS", via=""))
        else:
            kind, via = h
            bd.n_necessary += 1
            bd.edges.append(DagEdge(src=i - 1, dst=i, kind=kind, via=via))

    return bd


# =========================================================================
#  .dot emission
# =========================================================================

_EDGE_STYLE = {
    "RAW":      ('black',  'solid', 'bold'),
    "WAR":      ('darkred','solid', 'bold'),
    "WAW":      ('purple', 'solid', 'bold'),
    "CHANNEL":  ('blue',   'solid', 'bold'),
    "CONTROL":  ('darkgreen','dashed','bold'),
    "SPURIOUS": ('orange', 'dotted', 'normal'),
}


def _tip_for_node(n: DagNode) -> str:
    parts = [n.label, f"@{os.path.basename(n.file)}:{n.line}"]
    if n.reads or n.writes or n.channels:
        parts.append(f"R={{{', '.join(sorted(n.reads))}}}")
        parts.append(f"W={{{', '.join(sorted(n.writes))}}}")
        parts.append(f"CH={{{', '.join(sorted(n.channels))}}}")
    return "\\n".join(parts)


def emit_dot(dags: list, fp, title: str = "ACT sequential-dependency DAG"):
    lines = []
    lines.append(f"// {title}")
    lines.append("digraph ACT_SEQ_DAG {")
    lines.append("  rankdir=LR;")
    lines.append('  node [shape=box, fontname="Helvetica", fontsize=10];')
    lines.append('  edge [fontname="Helvetica", fontsize=9];')
    lines.append('  labelloc="t";')
    lines.append(f'  label="{_esc_label(title)}";')
    lines.append("")
    for d in dags:
        # one cluster per body
        qowner = _esc_label(
            f"{d.owner}  [{d.lang}]  {os.path.basename(d.file)}:{d.start_line}")
        chash = abs(hash((d.owner, d.file, d.start_line))) % 1000000
        lines.append(f"  subgraph cluster_{chash} {{")
        lines.append(f'    label="{qowner}";')
        lines.append('    style="rounded,filled"; fillcolor="#f7f7f7"; color="#888888";')
        lines.append(f'    tooltip="{_esc_label(d.owner)}";')
        if not d.nodes:
            lines.append('    "empty";')
            lines.append("  }")
            lines.append("")
            continue
        for n in d.nodes:
            lbl = _esc_label(n.label)
            tip = _esc_label(_tip_for_node(n))
            lines.append(
                f'    b{chash}_n{n.nid} [label="{lbl}", tooltip="{tip}"];')
        for e in d.edges:
            color, style, penwidth = _EDGE_STYLE.get(
                e.kind, ('gray', 'solid', 'normal'))
            pw = '2.0' if penwidth == 'bold' else '1.0'
            if e.kind == "SPURIOUS":
                elabel = "SPURIOUS"
                ttext = "SPURIOUS"
            else:
                elabel = f"{e.kind}\\n{e.via}" if e.via else e.kind
                ttext = f"{e.kind}: {e.via}" if e.via else e.kind
            lines.append(
                f'    b{chash}_n{e.src} -> b{chash}_n{e.dst} '
                f'[color="{color}", style={style}, penwidth={pw}, '
                f'label="{_esc_label(elabel)}", '
                f'tooltip="{_esc_label(ttext)}"] ;')
        lines.append("  }")
        lines.append("")
    lines.append("  // legend")
    lines.append("  subgraph cluster_legend {")
    lines.append('    label="Legend"; style="rounded"; color="#444444";')
    legend = [
        ("RAW", "read-after-write"),
        ("WAR", "write-after-read"),
        ("WAW", "write-after-write"),
        ("CHANNEL", "shared channel (CSP sync)"),
        ("SPURIOUS", "no hazard - could be a comma"),
    ]
    for k, desc in legend:
        lines.append(f'    L{k} [label="{k}: {desc}", shape=note];')
    lines.append("  }")
    lines.append("}")
    fp.write("\n".join(lines) + "\n")


# =========================================================================
#  Spec timing-fork extraction  (a+ : b- < c+  ⇒ required seq edge b→c)
# =========================================================================

def parse_spec_timing(body: BodySpan) -> list:
    """Return a list of (src, dst) identifier pairs from `timing a+ : b* < c+`
    directives.  These are *required* sequential orderings the optimizer
    must respect even if the CHP uses a comma."""
    pairs = []
    # very lightweight scan: look for "timing" ... "<" patterns within text
    text = body.text
    for m in re.finditer(r'\btiming\b', text):
        seg = text[m.start(): m.start() + 200]
        # split at first newline or ';' whichever first
        seg = seg.split('\n', 1)[0]
        seg = seg.split(';', 1)[0]
        # pattern: timing [?][edge] : [?][edge] < [margin] [?][edge]
        # we only need the two edges around '<'
        mm = re.search(r':\s*([~]?[A-Za-z_][\w\.\[\]{}]*[+\-*]?)\s*<\s*(?:\[[^\]]*\]\s*)?([~]?[A-Za-z_][\w\.\[\]{}]*[+\-*]?)', seg)
        if mm:
            pairs.append((mm.group(1), mm.group(2)))
    return pairs


# =========================================================================
#  Import resolution & file walking
# =========================================================================

class Design:
    """Holds all visited files and their bodies."""
    def __init__(self, stdlib_roots, include_dirs, follow_stdlib=True,
                 only=None):
        self.stdlib_roots = stdlib_roots
        self.include_dirs = include_dirs
        self.follow_stdlib = follow_stdlib
        self.only = (only.lower() if only else None)
        self.visited = {}      # abs path -> (imports, bodies)
        self.queue = []        # list of paths to process
        self.dags = []         # list[BodyDag]
        self.entry_ancestors = []   # dirs from entry up to FS root

    def _search_path(self, target: str, is_path: bool, importer_dir: str):
        """Resolve an import target to a candidate file path.

        ACT resolves a path import (``import "x.act"``) relative to the
        *compiler working directory*, not the importing file.  We don't know
        the intended cwd, so we search, in order: the importer's own dir; each
        ancestor of the entry file's dir (the plausible project roots); the
        explicit include dirs; then the stdlib roots.
        """
        candidates = []
        if is_path:
            p = target
            candidates.append(os.path.join(importer_dir, p))
            for anc in self.entry_ancestors:
                candidates.append(os.path.join(anc, p))
            for d in self.include_dirs:
                candidates.append(os.path.join(d, p))
            for r in self.stdlib_roots:
                candidates.append(os.path.join(r, p))
        else:
            # `import ns::path;` → look for ns/path/_all_.act then ns/path.act
            rel = target.replace("::", os.sep)
            search_dirs = (list(self.entry_ancestors)
                           + list(self.include_dirs)
                           + list(self.stdlib_roots))
            for d in search_dirs:
                candidates.append(os.path.join(d, rel + ".act"))
                candidates.append(os.path.join(d, rel, "_all_.act"))
        return candidates

    def _should_skip_stdlib(self, target: str, path: str) -> bool:
        if self.follow_stdlib:
            return False
        # skip if path lives under a stdlib root OR target is std::/sim::
        for r in self.stdlib_roots:
            try:
                if os.path.commonpath([os.path.abspath(r), os.path.abspath(path)]) == os.path.abspath(r):
                    return True
            except ValueError:
                pass
        if target.startswith("std") or target.startswith("sim") or target.startswith("::std"):
            return True
        if "/std/" in path.replace("\\", "/") or path.replace("\\", "/").endswith("/std.act"):
            return True
        return False

    def walk(self, entry: str):
        entry = os.path.abspath(entry)
        # compute ancestor dirs of the entry — the plausible ACT "project
        # root"s whose working directory would resolve a path import.
        anc = os.path.dirname(entry)
        seen = set()
        while anc and anc not in seen:
            seen.add(anc)
            self.entry_ancestors.append(anc)
            parent = os.path.dirname(anc)
            if parent == anc:
                break
            anc = parent
        self.queue.append(entry)
        while self.queue:
            path = self.queue.pop(0)
            if path in self.visited:
                continue
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    src = f.read()
            except OSError:
                continue
            imports, bodies = scan_file(src, path)
            self.visited[path] = (imports, bodies)
            importer_dir = os.path.dirname(path)
            for imp in imports:
                for cand in self._search_path(imp.target, imp.is_path, importer_dir):
                    if os.path.exists(cand):
                        if self._should_skip_stdlib(imp.target, cand):
                            continue
                        self.queue.append(os.path.abspath(cand))
                        break
            # build DAGs for this file's bodies
            for b in bodies:
                if self.only and self.only not in b.owner.lower():
                    continue
                if b.lang in ("chp", "chp-txt", "hse"):
                    d = build_dag(b)
                    self.dags.append(d)

    def summary(self):
        n_bodies = len(self.dags)
        n_semi = sum(d.n_semicolons for d in self.dags)
        n_spur = sum(d.n_spurious for d in self.dags)
        n_necc = sum(d.n_necessary for d in self.dags)
        return {
            "files_visited": len(self.visited),
            "bodies": n_bodies,
            "semicolons": n_semi,
            "spurious": n_spur,
            "necessary": n_necc,
            "per_body": [
                {
                    "owner": d.owner, "lang": d.lang,
                    "file": d.file, "line": d.start_line,
                    "semicolons": d.n_semicolons,
                    "spurious": d.n_spurious,
                    "necessary": d.n_necessary,
                } for d in self.dags
            ],
        }


# =========================================================================
#  CLI
# =========================================================================

def _candidate_stdlib_roots():
    roots = []
    # 1. the offline mirror that ships with this workspace (the ACT_GUIDE
    #    reference tree).  Try several relative locations so the tool works
    #    whether invoked from the repo root, the script's own dir, or a subdir.
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (here, os.path.dirname(here), os.getcwd()):
        for cand in (
            os.path.join(base, "act-reference", "stdlib"),
            os.path.join(base, "act-reference"),
            os.path.join(base, "stdlib"),
        ):
            if os.path.isdir(cand):
                a = os.path.abspath(cand)
                if a not in roots:
                    roots.append(a)
    # 2. $ACT_HOME/act
    act_home = os.environ.get("ACT_HOME")
    if act_home:
        roots.append(os.path.join(act_home, "act"))
    # 3. $ACT_PATH
    ap = os.environ.get("ACT_PATH")
    if ap:
        roots.extend([p for p in ap.split(os.pathsep) if p])
    return [r for r in roots if r and os.path.isdir(r)]


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="act_seq_dag.py",
        description="Walk an ACT design and emit a .dot DAG of the `;` "
                    "(sequential) dependencies in every CHP/HSE body.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("entry", help="entry .act file")
    ap.add_argument("-o", "--out", help="output .dot file "
                    "(default: <entry>.seq.dot)")
    ap.add_argument("--no-stdlib", action="store_true",
                    help="don't follow imports into std:: / sim:: namespaces")
    ap.add_argument("--stdlib-root", action="append", default=[],
                    help="add a stdlib root dir (repeatable)")
    ap.add_argument("-I", "--include", action="append", default=[],
                    help="add a directory to the import search path")
    ap.add_argument("--only", help="only emit bodies whose owner name "
                    "contains this substring (case-insensitive)")
    ap.add_argument("--show-parallel", action="store_true",
                    help="also expand `,` branches as separate nodes")
    ap.add_argument("--rank", action="store_true",
                    help="print a per-body summary to stderr")
    ap.add_argument("--json", help="write a machine-readable summary to PATH")
    ap.add_argument("--fail-on-spurious", action="store_true",
                    help="exit non-zero if any spurious `;` is found "
                         "(CI gate)")
    args = ap.parse_args(argv)

    stdlib_roots = args.stdlib_root or _candidate_stdlib_roots()
    include_dirs = list(args.include)
    # the entry's own dir is always an include dir (ACT semantics)
    include_dirs.append(os.path.dirname(os.path.abspath(args.entry)))

    design = Design(
        stdlib_roots=stdlib_roots,
        include_dirs=include_dirs,
        follow_stdlib=not args.no_stdlib,
        only=args.only,
    )
    design.walk(args.entry)

    if not design.dags:
        sys.stderr.write(
            f"warning: no CHP/HSE bodies found under {args.entry}"
            f" (visited {len(design.visited)} files)\n")

    out = args.out or (os.path.splitext(args.entry)[0] + ".seq.dot")
    with open(out, "w", encoding="utf-8") as fp:
        emit_dot(design.dags, fp,
                 title=f"Sequential-dependency DAG for {os.path.basename(args.entry)}")

    s = design.summary()
    if args.rank:
        sys.stderr.write(
            f"\n=== {os.path.basename(args.entry)}: "
            f"{s['files_visited']} files, {s['bodies']} bodies, "
            f"{s['semicolons']} semicolons "
            f"({s['necessary']} necessary, {s['spurious']} spurious) ===\n")
        for b in s["per_body"]:
            tag = "  <-- spurious ;'s" if b["spurious"] else ""
            sys.stderr.write(
                f"  {b['owner']:<30} {b['lang']:<5} {b['semicolons']:>3} semi "
                f"({b['necessary']:>3} nec, {b['spurious']:>3} spur)  "
                f"{os.path.basename(b['file'])}:{b['line']}{tag}\n")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fp:
            json.dump(s, fp, indent=2)

    sys.stderr.write(f"\nwrote {out}\n")
    # exit non-zero if any spurious semicolons were found AND the user asked
    # for a CI gate (--fail-on-spurious); otherwise exit 0 so the dot file is
    # always produced for inspection.
    if args.fail_on_spurious and s["spurious"]:
        sys.stderr.write(
            f"\nNOTE: {s['spurious']} spurious semicolon(s) found — "
            f"see ACT_OPT_GUIDE.md; these `;` could be `,`.\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
