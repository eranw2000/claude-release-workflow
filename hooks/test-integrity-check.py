#!/usr/bin/env python3
"""PostToolUse hook + CLI: catch DEAD, UNREGISTERED, and REAL-PATH-DEFAULT tests.

It checks three shapes of test. Tests appended after a custom
`if __name__ == "__main__"` runner never bind (the guard's SystemExit
halts execution first), and tests missing from a hand-maintained call
list never run. Both read as green from the outside; the suite total is
the only tell.

The third (Check C) is a test that calls a destructive helper without
overriding a parameter whose default resolves to the user's REAL data,
such as a backup directory. It is harmless while a guard in the helper
holds, and destroys real data the moment that guard is broken, for
example by a mutation run. A deterministic check catches this where a
written rule is easy to forget.

Wired twice in ~/.claude/settings.json PostToolUse:
- the `^(Write|Edit|MultiEdit)$` matcher (target = tool_input.file_path);
- a `^Bash$` matcher (anchored, so BashOutput never matches). Shell writes
  (heredocs, `>`/`>>`, tee) are how the dead tests actually got in; targets
  come from hooks/_bash_write_targets.py.

Advisory: emits hookSpecificOutput.additionalContext and exits 0. The
hookEventName field is mandatory or Claude Code silently drops the warning.

Also runs standalone: `test-integrity-check.py --file <path>` prints findings
to stdout and exits 1 when any exist (0 clean). pr-validator and one-shot
audits reuse THIS implementation instead of re-inventing the placement logic
(a grep re-imports the if-__name__-in-a-docstring false positive; AST does not).

Analysis runs on the final on-disk file (PostToolUse fires after the write).
Python 3.9 compatible (the system python3 may be Xcode's 3.9).
"""

import ast
import sys
# Read and write UTF-8 on every OS: the Windows default code page misreads it.
if __name__ == "__main__":
    for _stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
import json
import os
import re
import subprocess
import sys

try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from _bash_write_targets import extract_write_targets, strip_heredocs
except Exception:  # missing sibling module: Bash branch degrades to no-op
    extract_write_targets = None
    strip_heredocs = None

# A shell APPEND, read outside heredoc bodies. Appending is how tests get ADDED by shell.
_APPEND_RE = re.compile(r">>|\btee\s+(?:-a\b|--append\b)")

APPEND_NOTE = (
    "TEST-INTEGRITY CHECK on {path}: tests were APPENDED with shell redirection. Add "
    "tests with Edit/Write: this hook's Bash branch is the backstop, not the license.")

UNPARSEABLE = "UNPARSEABLE"
_SKIP_DIRS = {".venv", "venv", "node_modules", "site-packages", ".git"}


def eligible(path):
    base = os.path.basename(path)
    if base == "conftest.py" or not base.endswith(".py"):
        return False
    if _SKIP_DIRS.intersection(path.split(os.sep)):
        return False
    # `tests.py` is DJANGO'S DEFAULT NAME, one per app. It matches neither the
    # `test_` prefix nor the `_test` suffix, so it is listed by name.
    # `browser_*.py` under tests/ is a common name for a browser check.
    if base.startswith("browser_") and "tests" in path.split(os.sep):
        return True
    # A page check kept beside a project is `browser_checks/check_*.py` (see OWN ROAD below).
    if base.startswith("check_") and "browser_checks" in path.split(os.sep):
        return True
    return (base.startswith("test_") or base[:-3].endswith("_test")
            or base in ("tests.py", "test.py"))


def _is_main_guard(test):
    """AST match for `__name__ == "__main__"` (either operand order)."""
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    operands = [test.left] + list(test.comparators)
    names = [o.id for o in operands if isinstance(o, ast.Name)]
    consts = [o.value for o in operands if isinstance(o, ast.Constant)]
    return "__name__" in names and "__main__" in consts


def _calls_framework_main(guard):
    """True if the guard body calls pytest.main / unittest.main: those
    re-collect the file themselves, so definition placement cannot kill a
    test and the file needs no checks."""
    for node in ast.walk(guard):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "main" and isinstance(node.func.value, ast.Name):
                if node.func.value.id in ("pytest", "unittest"):
                    return True
    return False


def _has_globals_scan(tree):
    """True on a real autodiscovery SCAN: globals().items() / .values().
    The mere presence of globals() is NOT enough: `globals()[name]()` over a
    string list is a hand-list runner and must still get Check B."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("items", "values", "keys"):
                inner = node.func.value
                if (isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Name)
                        and inner.func.id == "globals"):
                    return True
    return False


_DESTRUCTIVE = {
    "rmtree", "remove", "unlink", "rmdir", "removedirs", "truncate", "replace",
}
_WRITE_MODES = ("w", "a", "x")
_AMBIGUOUS_METHODS = {"replace", "remove"}


def _real_path_expr(node, consts, depth=0):
    """True if this expression resolves to a REAL filesystem path (not a temp one).

    Recognizes expanduser(...), absolute/'~' string literals, os.path.join rooted
    at one of those, and module-level constants assigned from any of the above.
    """
    if depth > 6 or node is None:
        return False
    if isinstance(node, ast.Call):
        name = node.func.attr if isinstance(node.func, ast.Attribute) else (
            node.func.id if isinstance(node.func, ast.Name) else "")
        if name == "expanduser":
            return True
        if name in ("join", "abspath", "realpath", "normpath") and node.args:
            return _real_path_expr(node.args[0], consts, depth + 1)
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.startswith("/") or node.value.startswith("~")
    if isinstance(node, ast.Name) and node.id in consts:
        return _real_path_expr(consts[node.id], consts, depth + 1)
    return False


def _is_write_call(n):
    """True if this call deletes, or opens something for writing. `replace` and
    `remove` count only as os./shutil. calls or imported bare names: as a method they
    are far more often str.replace or list.remove.

    """
    name = n.func.attr if isinstance(n.func, ast.Attribute) else (
        n.func.id if isinstance(n.func, ast.Name) else "")
    if name in _AMBIGUOUS_METHODS and isinstance(n.func, ast.Attribute):
        base = n.func.value
        if not (isinstance(base, ast.Name) and base.id in ("os", "shutil")):
            return False
    if name in _DESTRUCTIVE:
        return True
    if name == "open":
        mode = None
        if len(n.args) > 1 and isinstance(n.args[1], ast.Constant):
            mode = n.args[1].value
        for kw in n.keywords:
            if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                mode = kw.value.value
        if isinstance(mode, str) and mode[:1] in _WRITE_MODES:
            return True
    return False


def _names(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _spread(taint, targets, src):
    """Give every name bound by `targets` the parameters `src` depends on."""
    came = set()
    for nm in _names(src):
        came |= taint.get(nm, set())
    changed = False
    for t in targets:
        for nm in _names(t):
            if not came <= taint.setdefault(nm, set()):
                taint[nm] |= came
                changed = True
    return changed


def _write_params(fn, fns, memo, stack=()):
    """The parameters of `fn` whose VALUE reaches a write: a delete or a write-mode open
    in `fn` itself, through any name built from the parameter (assignment, `+=`, an
    annotated assignment, a for loop, a with target, an attribute set on an object), or
    through a same-module function it is passed to. A read-only parameter is not
    flagged, however much else the function writes.

    """
    if fn.name in memo:
        return memo[fn.name]
    if fn.name in stack:
        return set()
    params = [a.arg for a in fn.args.args + fn.args.kwonlyargs]
    taint = {p: {p} for p in params}
    changed = True
    while changed:
        changed = False
        for n in ast.walk(fn):
            if isinstance(n, ast.Assign):
                changed |= _spread(taint, n.targets, n.value)
            elif isinstance(n, (ast.AugAssign, ast.AnnAssign)) and n.value is not None:
                changed |= _spread(taint, [n.target], n.value)
            elif isinstance(n, (ast.For, ast.AsyncFor)):
                changed |= _spread(taint, [n.target], n.iter)
            elif isinstance(n, (ast.With, ast.AsyncWith)):
                for item in n.items:
                    if item.optional_vars is not None:
                        changed |= _spread(taint, [item.optional_vars], item.context_expr)
    reached = set()
    for n in ast.walk(fn):
        if not isinstance(n, ast.Call):
            continue

        def deps(expr):
            out = set()
            for nm in _names(expr):
                out |= taint.get(nm, set())
            return out

        involved = set()
        for x in list(n.args) + [k.value for k in n.keywords]:
            involved |= deps(x)
        if isinstance(n.func, ast.Attribute):
            involved |= deps(n.func.value)  # target.unlink(), fh.truncate()
        if not involved:
            continue
        if _is_write_call(n):
            reached |= involved
            continue
        callee = fns.get(n.func.id) if isinstance(n.func, ast.Name) else None
        if callee is None:
            continue
        inner = _write_params(callee, fns, memo, stack + (fn.name,))
        cparams = [a.arg for a in callee.args.args]
        for i, x in enumerate(n.args):
            if i < len(cparams) and cparams[i] in inner:
                reached |= deps(x)
        for k in n.keywords:
            if k.arg in inner:
                reached |= deps(k.value)
    memo[fn.name] = reached
    return reached


def _risky_params(mod_tree):
    """{func_name: [(index, param_name)]} for parameters whose DEFAULT points at a
    real path and whose value reaches a write (_write_params)."""
    consts = {}
    for node in mod_tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            consts[node.targets[0].id] = node.value
    fns = {n.name: n for n in mod_tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    memo = {}
    out = {}
    for node in fns.values():
        written = _write_params(node, fns, memo)
        if not written:
            continue
        params = [a.arg for a in node.args.args]
        defaults = node.args.defaults
        risky = []
        # defaults align to the TAIL of the positional parameter list
        offset = len(params) - len(defaults)
        for i, d in enumerate(defaults):
            if _real_path_expr(d, consts) and params[offset + i] in written:
                risky.append((offset + i, params[offset + i]))
        for a, d in zip(node.args.kwonlyargs, node.args.kw_defaults):
            if _real_path_expr(d, consts) and a.arg in written:
                risky.append((None, a.arg))
        if risky:
            out[node.name] = risky
    return out


def _check_real_path_defaults(path, tree):
    """Check C: a TEST that calls a destructive function without overriding a
    parameter whose default points at the user's real filesystem.

    Example: a test calls archive_and_remove() without passing
    archive_dir, whose default is the real backup dir. Harmless while the
    guard holds (the test only exercises a REFUSAL path); if the guard is
    ever broken, the test overwrites the real backup with its own tar.
    """
    directory = os.path.dirname(os.path.abspath(path))
    modules, direct = {}, {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            sib = os.path.join(directory, node.module.split(".")[-1] + ".py")
            if os.path.isfile(sib):
                for a in node.names:
                    direct[a.asname or a.name] = (sib, a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                sib = os.path.join(directory, a.name.split(".")[-1] + ".py")
                if os.path.isfile(sib):
                    modules[a.asname or a.name] = sib

    cache = {}

    def risky_for(sib):
        if sib not in cache:
            try:
                with open(sib, encoding="utf-8", errors="replace") as f:
                    cache[sib] = _risky_params(ast.parse(f.read()))
            except (OSError, SyntaxError):
                cache[sib] = {}
        return cache[sib]

    findings = []
    seen = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in direct:
            sib, real = direct[node.func.id]
        elif isinstance(node.func, ast.Attribute) and \
                isinstance(node.func.value, ast.Name) and \
                node.func.value.id in modules:
            sib, real = modules[node.func.value.id], node.func.attr
        else:
            continue
        risky = risky_for(sib).get(real)
        if not risky:
            continue
        # a **kwargs splat could supply anything; stay quiet rather than cry wolf
        if any(kw.arg is None for kw in node.keywords):
            continue
        given = {kw.arg for kw in node.keywords}
        for idx, pname in risky:
            if pname in given:
                continue
            if idx is not None and len(node.args) > idx:
                continue
            key = (real, pname, node.lineno)
            if key in seen:
                continue
            seen.add(key)
            findings.append(
                "REAL-PATH DEFAULT reached from a test: line %d calls %s() "
                "without passing %r, whose default in %s points at a real "
                "filesystem path, and %s deletes or overwrites. Pass an explicit "
                "throwaway path (tempfile.TemporaryDirectory). This is safe-looking "
                "when the call sits on a branch you expect to be REFUSED: a mutation "
                "run that disables the guard makes it write for real (2026-07-31, "
                "cost a 43MB backup)."
                % (node.lineno, real, pname, os.path.basename(sib), real)
            )
    return findings


# Check D: a test's prose claims its fixture is the REAL extreme, and no command ever
# checked. Measured 2026-08-20 on a real project (a code-reviewer finding):
# a read-time guard's fixture docstring said the sizes were "every field's observed
# maximum across all stored findings" and that "no real finding is this large". Five of
# the six fields were BELOW the real maximum and three real findings assembled a larger
# email than the fixture's 572 words, the largest at 617. So the guard was undersized in
# exactly the direction that matters, it was green, and the sentence beside it read as
# measured to everyone who opened the file, including the next session.
#
# A mutation harness cannot see this: it tests code against tests and tests no prose.
# The rule it belongs to already exists ("name the command that would falsify this
# sentence, and run it") and its worked example was a hand-written script nothing
# invokes. A rule that only exists as prose gets read once.
#
# The PAIR is what keeps this quiet. A superlative alone is ordinary test vocabulary
# ("asserts max_retries is 3") and a reality word alone is just context. Only a sentence
# claiming a superlative ABOUT REAL DATA is asserting a measurement.
_SUPERLATIVE_RE = re.compile(
    r"\b(maxim(?:um|a)|minim(?:um|a)|max|min|largest|biggest|longest|widest|greatest"
    r"|smallest|shortest|worst[- ]case|upper bound|lower bound)\b",
    re.IGNORECASE)
_REALITY_RE = re.compile(
    r"\b(real|actual|production|prod|live|corpus|stored|observed|on disk"
    r"|in the database|in the db)\b", re.IGNORECASE)
# A negative universal is the same claim worn inside out: "No single real finding is
# this large". It needs its own pair rule, and the first version of this one got BOTH
# halves wrong against the real file, which is why the replay had to be run rather than
# reasoned about. It required `no` immediately before the reality word, so the actual
# sentence ("no SINGLE real finding") did not match; and it asked for nothing else, so
# an ordinary repo convention ("no live network, mock at the seams") DID. It fired on
# the one sentence that was not a claim and stayed silent on the one that was.
_NO_REAL_RE = re.compile(
    r"\bno\b[^.]{0,24}?\b(?:real|actual|stored|production|live)\b"
    r"|\bnothing\b[^.]{0,24}?\b(?:real|in production|in the corpus|in the database)\b",
    re.IGNORECASE)
# ...and the size half, without which "no live network" is a finding.
_EXTREME_RE = re.compile(
    r"\b(?:this|as)\s+(?:large|big|long|wide|heavy|slow)\b"
    r"|\b(?:larger|bigger|longer|wider|heavier|slower|greater|exceeds?|over)\b",
    re.IGNORECASE)
# Sentences are split AFTER the block is joined into one line, never on the newline
# itself. A real sentence is often hard-wrapped, as in "No single real finding
# is this / large, so the fixture is already pessimistic", and a
# newline-splitting version would see "this" and "large" as different
# sentences, so the pair rule would never fire. Splitting on a period
# followed by whitespace also leaves `0.70` and `3.1` intact, which matters because
# these docstrings are full of measurements.
_SENTENCE_SPLIT = re.compile(r"\.\s+")
_COMMENT_RE = re.compile(r"^\s*#+\s?(.*)$")
# The way OUT of this finding, and the reason it is not just nagging. A claim that has
# been checked stays checked, so a span naming the command that would falsify it is
# exempt. That is the rule's actual instruction ("name the command that would falsify
# this sentence, and run it") turned into something the file itself records, which the
# next reader can re-run. Without an exemption the check fires hardest on the files
# that already did the work, and a warning that cannot be satisfied gets filtered out.
_FALSIFIER_RE = re.compile(
    r"\bfalsifier:|\bfalsified by\b|\bverified by (?:running|the command)\b"
    r"|\bmeasured by\b|\bre-?measure with\b", re.IGNORECASE)


def _corpus_claims(src, tree):
    """Yield (lineno, sentence) for prose asserting a fixture is the real extreme."""
    seen = set()
    for lineno, text in _prose_spans(src, tree):
        if _FALSIFIER_RE.search(text):
            continue
        # Split the RAW span. Normalizing whitespace here first would work too, and
        # that is the problem: with both in place the split pattern stops mattering,
        # a mutation putting `\n` back into it survives, and the test named for the
        # wrapped sentence passes either way. One defence, pinned by one test.
        for sentence in _SENTENCE_SPLIT.split(text):
            s = " ".join(sentence.split())
            if not s:
                continue
            paired = _SUPERLATIVE_RE.search(s) and _REALITY_RE.search(s)
            negative = _NO_REAL_RE.search(s) and (_EXTREME_RE.search(s)
                                                  or _SUPERLATIVE_RE.search(s))
            if paired or negative:
                key = (lineno, s[:120])
                if key not in seen:
                    seen.add(key)
                    yield key


# Check D2: test prose claims how ANOTHER test runs: a docstring saying "earlier
# tests start real threads that deadlock" is false when those tests run inline on
# the test thread. Same rule as Check D, a
# runtime claim nobody ran, aimed at a different test. The ORDER is what keeps it quiet:
# the other test is named FIRST and the runtime word follows, so "every read runs on a
# thread (the half-done case is `XTests`)" is about this test and stays silent.
_RUNTIME_CLAIM_RE = re.compile(
    r"(?:\b[A-Z][A-Za-z0-9]*Tests\b|(?i:\b(?:earlier|other|later|previous|preceding)"
    r" tests?\b|\btests elsewhere\b))"
    r".*?\b(?:hang|hangs|hung|hanging|deadlock\w*|threads?"
    r"|runs? (?:first|before|after|last))\b")


def _runtime_claims(src, tree):
    """Yield (lineno, sentence) for prose saying how another test runs."""
    seen = set()
    for lineno, text in _prose_spans(src, tree):
        if _FALSIFIER_RE.search(text):
            continue
        for sentence in _SENTENCE_SPLIT.split(text):
            s = " ".join(sentence.split())
            if s and _RUNTIME_CLAIM_RE.search(s):
                key = (lineno, s[:160])
                if key not in seen:
                    seen.add(key)
                    yield key


def _prose_spans(src, tree):
    """(lineno, text) for every docstring and every block of `#` comment lines.

    Docstrings come from the AST, so a string merely assigned to a variable is not
    mistaken for prose. Comments are read from the source, because a `#` line has no
    AST node at all and is exactly where a fixture's justification gets written.
    """
    spans = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef,
                                 ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", None)
        if not body or not isinstance(body[0], ast.Expr):
            continue
        val = body[0].value
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            spans.append((getattr(val, "lineno", 1), val.value))
    # Consecutive comment lines are ONE span, for the same reason: a justification
    # written above a fixture wraps across several `#` lines, and reading them one at
    # a time splits the claim in half.
    block, start = [], None
    for i, line in enumerate(src.splitlines(), 1):
        m = _COMMENT_RE.match(line)
        if m:
            if start is None:
                start = i
            block.append(m.group(1))
            continue
        if block:
            spans.append((start, " ".join(block)))
            block, start = [], None
    if block:
        spans.append((start, " ".join(block)))
    return spans


def _expected_side_has_len(node):
    """True when this side is ARITHMETIC containing a len() call.

    A bare `len(x)` is not arithmetic and is not flagged: `assert len(rows) == 6`
    is a count being pinned, which is exactly right. What this hunts is a len()
    buried in a computed expected value, `9144 * 3 * len(job["results"])`.
    """
    if not isinstance(node, ast.BinOp):
        return False
    return any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "len"
        for n in ast.walk(node)
    )


def _is_bare_len(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
    )


def _check_corpus_scaled_expectations(tree):
    """Check E. An expected value that SCALES WITH THE CORPUS is a rate, not a bound.

    Measured 2026-09-07 on a real project. A wait budget was counted per PERSON where it
    should have been per BATCH, and the test guarding it read:

        assert sum(clock.slept) == 9144 * 3 * len(job["results"])

    The row count is IN the expected value, so the assertion AGREES with the defect
    and would go red if the defect were fixed. It survived a review round and a
    mutation run: the bound CONSTANT was mutated and correctly killed, which made the
    coverage look real, while nothing mutated where the counter lived. Its 2-row
    fixture is what made 45.7 hours read as bounded; at 6 rows the right and wrong
    rules give visibly different numbers.

    Deliberately narrow, because a static check CANNOT see whether a fixture separates
    two candidate rules. That was designed and REFUTED by measurement in 2026-08
    (in a fixture whose two candidate orderings AGREE). This asks
    the one question that IS statically visible: does the expected side scale with the
    input. Measured before shipping: 3 hits across 1,433 real test files.
    """
    findings = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assert):
            continue
        test = node.test
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1):
            continue
        for side in (test.left, test.comparators[0]):
            other = test.comparators[0] if side is test.left else test.left
            # Two collections compared to each other is an ordinary size relation.
            if _expected_side_has_len(side) and not _is_bare_len(other):
                findings.append(
                    "EXPECTED VALUE SCALES WITH THE CORPUS at line %d. The expected "
                    "side of this assertion is arithmetic containing len(...), so it "
                    "grows with the input. If the thing under test is a BOUND, a "
                    "LIMIT, a BUDGET or a CAP, this asserts a RATE instead and will "
                    "agree with an off-by-scope defect rather than catching it "
                    "(2026-09-07, a real project: a per-batch wait budget implemented "
                    "per-person, guarded by a test that multiplied by the row count "
                    "and passed). If it really is a rate, say so in the test name or "
                    "docstring and move on. If it is a bound, the row count must not "
                    "appear, and the fixture needs more rows than the bound so the "
                    "right and wrong rules give different numbers."
                    % node.lineno
                )
                break
    return findings


def _check_corpus_claims(tree, src):
    claims = list(_corpus_claims(src, tree))
    if not claims:
        return []
    shown = "; ".join("line %d: %r" % (ln, s) for ln, s in claims[:3])
    more = "" if len(claims) <= 3 else " (+%d more)" % (len(claims) - 3)
    return [
        "UNVERIFIED CORPUS CLAIM in test prose: " + shown + more
        + ". This sentence asserts a MEASUREMENT against real data, and a docstring "
        "cannot fail. Run the command that would falsify it, which here means "
        "computing the real extreme from the corpus and comparing it against the "
        "fixture, then either keep the sentence because it held or narrow it to what "
        "this file actually pins. A fixture wrongly believed to be the worst case "
        "makes the guard UNDERSIZED and green in the one direction that matters "
        "(2026-08-20, measured on a real project)."
    ]


def _check_runtime_claims(tree, src):
    claims = list(_runtime_claims(src, tree))
    if not claims:
        return []
    shown = "; ".join("line %d: %r" % (ln, s) for ln, s in claims[:3])
    more = "" if len(claims) <= 3 else " (+%d more)" % (len(claims) - 3)
    return [
        "UNVERIFIED RUNTIME CLAIM about another test: " + shown + more
        + ". This sentence says how ANOTHER test runs (its thread, a hang, a "
        "deadlock, its order), and a docstring cannot fail. Run the command that "
        "would falsify it before keeping it: read that test's set-up for what it "
        "patches (an inline stand-in runs on the calling thread), or run the module "
        "and watch. Then write the command into the sentence ('verified by "
        "running ...') or narrow it to what you checked "
        "first."
    ]


# Check E: a test that READS its input from one background job's scratch folder
# (`~/.claude/jobs/<8 hex>/`). That folder is deleted with the job, so the test later
# crashes or silently loses the case, and a crash takes every other case in the file
# with it. Only a READ is flagged: a path handed to the code under test as data, or a
# folder the test writes into itself, is fine.
_SCRATCH_PATH = re.compile(r"/\.claude/jobs/[0-9a-f]{8}/")
_SCRATCH_READERS = {"open", "Path", "PurePath", "listdir", "scandir", "walk", "glob",
                    "iglob", "copy", "copy2", "copyfile", "copytree", "load", "loads",
                    "read_text", "read_bytes"}


def _call_name(func):
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _is_sys_path_add(func):
    return (isinstance(func, ast.Attribute) and func.attr in ("insert", "append")
            and isinstance(func.value, ast.Attribute) and func.value.attr == "path"
            and isinstance(func.value.value, ast.Name) and func.value.value.id == "sys")


def _check_scratch_reads(tree):
    def scratch_in(node, tainted):
        for sub in ast.walk(node):
            if (isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                    and _SCRATCH_PATH.search(sub.value)):
                return sub.value
            if isinstance(sub, ast.Name) and sub.id in tainted:
                return tainted[sub.id]
        return None

    # A name bound to a scratch path, or to an expression built from one
    # (os.path.join(BASE, "x")), is tainted. Iterate to a fixed point so the order
    # of assignments does not matter.
    tainted = {}
    assigns = [n for n in ast.walk(tree) if isinstance(n, ast.Assign)]
    changed = True
    while changed:
        changed = False
        for node in assigns:
            hit = scratch_in(node.value, tainted)
            if not hit:
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id not in tainted:
                    tainted[target.id] = hit
                    changed = True

    findings, seen = [], set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not (_call_name(node.func) in _SCRATCH_READERS or _is_sys_path_add(node.func)):
            continue
        hit = None
        for arg in list(node.args) + [k.value for k in node.keywords]:
            hit = scratch_in(arg, tainted)
            if hit:
                break
        if hit and (node.lineno, hit) not in seen:
            seen.add((node.lineno, hit))
            findings.append(
                "SCRATCH-PATH READ at line %d: the test reads %r, inside one background "
                "job's scratch folder. That folder is deleted with the job, so this test "
                "will later crash or lose the case, and a crash stops every other case in "
                "the file. Commit the input beside the test (a fixtures folder) and read "
                "it from there." % (node.lineno, hit))
    return findings


# Check G: a Django test that only checks what a page does NOT show, for text that no
# test in the file ever shows present. assertNotContains requires a 200, but it passes on
# any 200 page that never renders the subject (another mode, another state), so it cannot
# tell "fixed" from "not there". A presence check proves the page can show it: in the same
# test, or a contrast twin in the same file that asserts the same text present.
_ABSENCE_ONLY = {"assertNotContains"}
_PRESENCE = {"assertContains", "assertInHTML", "assertTemplateUsed", "assertRedirects"}


_CHECK_CALLS = frozenset({"check", "ok", "expect", "assertTrue"})


def _literal_check(node):
    """True or False when `node` is a check whose verdict is that literal, else None.

    Covers `assert True`, `assertTrue(True)`, and a house `check(cond, label)` or
    `check(label, cond)`, so the first two arguments are read."""
    if isinstance(node, ast.Assert):
        test = node.test
        return test.value if isinstance(test, ast.Constant) and isinstance(test.value, bool) else None
    # A statement only: `assertFalse(self.ok("edited", True))` calls a helper named ok, and
    # the answer it returns is what gets checked.
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
        call = node.value
        if _call_name(call.func) in _CHECK_CALLS:
            for arg in call.args[:2]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, bool):
                    return arg.value
    return None


def _check_always_true(tree):
    """A check that says True by itself reports success whatever the code did.

    Allowed only as one arm of a branch: an If or Try that also holds a literal False, as
    in `try: f(); check(False, ...)` then `except SystemExit: check(True, ...)`. There the
    branch taken is the assertion, and it can fail."""
    allowed = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.Try)):
            verdicts = [(n, _literal_check(n)) for n in ast.walk(node)]
            if any(v is False for _, v in verdicts):
                allowed.update(id(n) for n, v in verdicts if v is True)
    return ["ALWAYS-TRUE CHECK at line %d: this check says True by itself, so all it can prove "
            "is that the lines before it did not raise. If its words claim more than that, "
            "assert the thing itself (read the saved value back, compare the answer's status), "
            "with values that differ from run to run if the fixture keeps old data."
            % n.lineno
            for n in ast.walk(tree)
            if _literal_check(n) is True and id(n) not in allowed]


def _truthy_const(node):
    """True when `node` is a constant that is true by itself (True, 1, "x")."""
    return isinstance(node, ast.Constant) and bool(node.value) and not isinstance(node.value, type(None))


def _conditional_true(expr):
    """True when `expr` is `X if Y else <truthy constant>` or `<truthy constant> if Y else X` and the
    other arm is not a constant: then one branch checks nothing. `True if Y else False` is `assert Y`."""
    if not isinstance(expr, ast.IfExp):
        return False
    arms = (expr.body, expr.orelse)
    return any(_truthy_const(a) for a in arms) and not all(isinstance(a, ast.Constant) for a in arms)


def _check_conditional_true(tree):
    """`assert X if Y else True` passes whenever Y is false, so in a fixture where Y never holds the
    test can never fail. Read: an assert statement, or a check call statement (house `check`/`ok`/
    `expect`, `assertTrue`) whose first argument is that shape."""
    out = []
    for n in ast.walk(tree):
        expr = None
        if isinstance(n, ast.Assert):
            expr = n.test
        elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and _call_name(n.value.func) in _CHECK_CALLS:
            expr = n.value.args[0] if n.value.args else None
        if expr is not None and _conditional_true(expr):
            out.append("CONDITIONAL-TRUE CHECK at line %d: one arm of this check is a constant True, so "
                       "whenever its condition is false it checks nothing, and a fixture where the "
                       "condition never holds makes the test unable to fail. Assert the condition "
                       "itself, or split it into two tests with fixtures for each side." % n.lineno)
    return out


# UNBOUNDED WAIT: a test about a database lock that sets no limit of its own
# HANGS instead of failing when what it guards breaks.
_LOCK_TAKEN_RE = re.compile(
    r"pg_advisory_(?:xact_)?lock\s*\(|\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\bLOCK\s+TABLE\b", re.I)
_WAIT_BOUND_RE = re.compile(
    r"lock_timeout|statement_timeout|idle_in_transaction_session_timeout|\bNOWAIT\b"
    r"|SKIP\s+LOCKED|pg_try_advisory", re.I)


def _check_unbounded_wait(tree):
    """A test function that takes a blocking database lock in SQL it runs, with no limit in
    that same function: no lock/statement timeout in its SQL, no NOWAIT or try-lock, and no
    bounded thread wait (`join_workers`, `.join(n)`, `.wait(n)`). A limit kept in a helper
    does not count, because the test must still fail if the helper loses it."""
    out = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test")):
            continue
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
        sql = [n.value for c in calls if _call_name(c.func) == "execute" for a in c.args[:1]
               for n in ast.walk(a) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        if not any(_LOCK_TAKEN_RE.search(s) for s in sql):
            continue
        if any(_WAIT_BOUND_RE.search(s) for s in sql):
            continue
        if any(k.arg in ("nowait", "skip_locked") for c in calls for k in c.keywords):
            continue
        if any(_call_name(c.func) == "join_workers"
               or (_call_name(c.func) in ("wait", "join") and (c.args or c.keywords)) for c in calls):
            continue
        out.append("UNBOUNDED WAIT at line %d: %s takes a database lock and sets no limit of its "
                   "own, so if what it guards breaks (a try-lock made blocking, a timeout lost in a "
                   "helper) the test HANGS instead of failing. Put the limit in this test: SET LOCAL "
                   "lock_timeout on the connection that waits (or statement_timeout / "
                   "idle_in_transaction_session_timeout on a raw one), and assert the exact error "
                   "(SQLSTATE 55P03 for a lock timeout), not any OperationalError." % (fn.lineno, fn.name))
    return out


def _text_arg(call):
    """The literal text an assertContains/assertNotContains looks for, or None."""
    arg = call.args[1] if len(call.args) > 1 else next(
        (k.value for k in call.keywords if k.arg == "text"), None)
    return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None


def _needle_arg(call):
    """The literal text an assertIn(text, page) looks for, or None (a variable needle proves nothing)."""
    arg = call.args[0] if call.args else None
    return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None


def _check_absence_only(tree):
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    shown = {_text_arg(c) for c in calls if _call_name(c.func) == "assertContains"}
    # assertIn('<text>', page) on the decoded page shows the text present too
    # (assertIn('id="busy"', page) then assertNotContains is not absence-only).
    shown |= {_needle_arg(c) for c in calls if _call_name(c.func) == "assertIn"}
    findings = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test")):
            continue
        mine = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
        if _PRESENCE.intersection(_call_name(c.func) for c in mine):
            continue
        # Shown when a sibling shows it present, alone or INSIDE a longer text: a page showing
        # "skipped 2 files" also shows "skipped". One way only: the absent text inside a shown
        # one, never a shown text inside the absent one.
        never = [t for t in (_text_arg(c) for c in mine if _call_name(c.func) in _ABSENCE_ONLY)
                 if t is not None and not any(s and t in s for s in shown)]
        if never:
            findings.append(
                "ABSENCE-ONLY at line %d: %s checks only that %r is NOT on the page, and no "
                "test in this file shows a page that has it. A page that never renders it "
                "(another mode, another state) passes. Add an assertContains for something "
                "that must be there, such as the field's label, or a contrast test where it "
                "appears." % (fn.lineno, fn.name, never[0]))
    return findings


# The page-text variable names an ordering check reads, and what a bare name looks like.
# Few ordering assertions over a page string use a bare-name needle, so the
# check is quiet.
_PAGE_VARS = frozenset({"body", "html", "text", "page", "content", "markup", "rendered"})
_BARE_NAME = re.compile(r"^[A-Za-z_][\w-]*$")
_ORDERING = frozenset({"assertLess", "assertGreater", "assertLessEqual", "assertGreaterEqual"})


def _page_index_needles(node):
    """Literal needles of `<page>.index('...')` calls inside one assertion argument."""
    out = []
    for sub in ast.walk(node):
        if not (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                and sub.func.attr in ("index", "find") and sub.args
                and isinstance(sub.args[0], ast.Constant) and isinstance(sub.args[0].value, str)):
            continue
        owner = sub.func.value
        on_page = (isinstance(owner, ast.Name) and owner.id in _PAGE_VARS) or (
            isinstance(owner, ast.Call) and _call_name(owner.func) == "decode")
        if on_page:
            out.append(sub.args[0].value)
    return out


def _check_bare_name_order(tree):
    """An ORDER asserted on a page by finding a bare name.

    A bare name can sit in a style rule, a script or an attribute anywhere above
    the element, so the order measured may be the stylesheet's; a needle with
    markup syntax (`<h2 class="title`) cannot.
    """
    findings = []
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and _call_name(call.func) in _ORDERING):
            continue
        bare = [n for a in call.args for n in _page_index_needles(a) if _BARE_NAME.match(n)]
        if bare:
            findings.append(
                "BARE-NAME ORDER at line %d: this orders the page by finding %r, a bare name "
                "that a <style> rule, a script or an attribute higher up the page can also "
                "hold, so the order measured may be the stylesheet's, not the element's. "
                "Search for markup instead, such as '<h2 class=\"%s'." % (call.lineno, bare[0], bare[0]))
    return findings


# A test NAME that claims what the page shows, and the reads that would show it.
# It fires only when every assertion reads the request and none reads the page.
_RENDER_NAME = re.compile(r"(drawn|draws|rendered|renders|render_|shown|shows|displayed|appears)")
_PAGE_ATTRS = frozenset({"content", "context", "text", "json", "rendered_content"})
_PAGE_CALLS = frozenset({"assertContains", "assertNotContains", "assertTemplateUsed",
                         "assertInHTML", "assertRedirects", "assertTemplateNotUsed"})


def _reads_request(node):
    """`response.wsgi_request.X` or `request.X`: a fact about the request, not the page."""
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Attribute):
            continue
        chain, n = [], sub
        while isinstance(n, ast.Attribute):
            chain.append(n.attr)
            n = n.value
        if "wsgi_request" in chain or (isinstance(n, ast.Name) and n.id == "request"):
            return True
    return False


def _reads_page(fn):
    for sub in ast.walk(fn):
        if isinstance(sub, ast.Attribute) and sub.attr in _PAGE_ATTRS:
            return True
        if isinstance(sub, ast.Call):
            name = _call_name(sub.func) or ""
            if name in _PAGE_CALLS or "render" in name:
                return True
    return False


def _check_render_name_request_only(tree):
    """A test whose name says what the page shows, asserting only the request.

    A test named "is drawn in <language>" that asserts only a locale attribute of
    the request stays green when the translation is never activated, because
    that attribute is set on its own line.
    A request attribute is set apart from what draws the page, so it cannot see the page.
    """
    findings = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                and fn.name.startswith("test") and _RENDER_NAME.search(fn.name)):
            continue
        asserts = [c for c in ast.walk(fn) if isinstance(c, ast.Call)
                   and (_call_name(c.func) or "").startswith("assert")]
        if not asserts or _reads_page(fn):
            continue
        if any(_reads_request(c) for c in asserts):
            findings.append(
                "RENDER-NAME, REQUEST-ONLY at line %d: %s says what the page shows, but its "
                "assertions read only the request (wsgi_request / request attributes), never "
                "the page. A request attribute is set apart from what draws the page, so a "
                "page drawn wrong passes. Assert on the rendered page (response.content, "
                "assertContains, the context), or record what is active at render time."
                % (fn.lineno, fn.name))
    return findings


# A test that proves what a page SHOWS by reading the stylesheet's TEXT.
# A rule's text in the file does not say it wins the cascade: an !important or a later,
# more specific selector elsewhere can still hide or move the element.
_LAYOUT_RULE = re.compile(r"\b(display|visibility|position|opacity)\s*:|\[hidden\]|:has\(|\[open\]")
_BROWSER_READS = ("getComputedStyle", "inner_text", "innerText", "is_visible", "to_be_visible",
                  "bounding_box", "evaluate(")


def _check_stylesheet_text(tree, src):
    """A show/hide/position claim asserted on a stylesheet's TEXT, in a test that never asks a browser."""
    findings = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test")):
            continue
        body = ast.get_source_segment(src, fn) or ""
        reads_css = any(isinstance(c, ast.Constant) and isinstance(c.value, str) and ".css" in c.value
                        for c in ast.walk(fn))
        if not reads_css or any(r in body for r in _BROWSER_READS):
            continue
        for node in ast.walk(fn):
            if not isinstance(node, ast.Assert):
                continue
            for c in ast.walk(node.test):
                if (isinstance(c, ast.Compare) and any(isinstance(o, (ast.In, ast.NotIn)) for o in c.ops)
                        and isinstance(c.left, ast.Constant) and isinstance(c.left.value, str)
                        and _LAYOUT_RULE.search(c.left.value)):
                    findings.append(
                        "STYLESHEET TEXT at line %d (%s): this asserts the stylesheet holds %r, which proves "
                        "the text is there, not what the browser shows. Another rule can still win (an "
                        "!important, a later or more specific selector). For a show, hide or position "
                        "claim, also read the page in a browser (Playwright: inner_text, "
                        "getComputedStyle)." % (c.lineno, fn.name, c.left.value[:60]))
                    break
    return findings


# A user's name looked for in the WHOLE page, which the site header prints for the signed-in user.
# A test that looks for the signed-in user's name anywhere in a page passes on the header alone.
_USERISH = re.compile(r"^(admin|user|lawyer|staff|owner|member|author|uploader|creator|"
                      r"display_name|username|get_full_name|get_username|first_name|full_name)$")
_IN_ASSERTS = {"assertIn", "assertContains"}


def _mentions_user(node):
    for n in ast.walk(node):
        name = n.attr if isinstance(n, ast.Attribute) else n.id if isinstance(n, ast.Name) else None
        if name and _USERISH.match(name):
            return True
    return False


def _is_whole_page(node, page_names):
    """The haystack is a response's whole body: `.content` (decoded or not), or a name assigned from one.
    A call that narrows it (a slice, a helper over the body) is not."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "decode":
        node = node.func.value
    if isinstance(node, ast.Attribute) and node.attr in ("content", "text"):
        return True
    return isinstance(node, ast.Name) and node.id in page_names


def _check_whole_page_user(tree):
    """A user's name asserted present in the whole response body, where the site header already prints it."""
    findings = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test")):
            continue
        # A download (a CSV, a JSON body, a streamed file) has no site header around it.
        body_src = ast.unparse(fn).lower()
        if any(w in body_src for w in ("csv", ".json(", "streaming_content", "xlsx", "attachment")):
            continue
        page_names = set()
        for a in ast.walk(fn):
            if isinstance(a, ast.Assign) and _is_whole_page(a.value, set()):
                page_names.update(t.id for t in a.targets if isinstance(t, ast.Name))
        for c in ast.walk(fn):
            needle = hay = None
            if isinstance(c, ast.Call) and (_call_name(c.func) or "") in _IN_ASSERTS and len(c.args) >= 2:
                needle, hay = (c.args[1], c.args[0]) if _call_name(c.func) == "assertContains" else c.args[:2]
                if _call_name(c.func) == "assertContains":
                    hay = ast.Attribute(value=hay, attr="content")   # assertContains reads the whole body
            elif isinstance(c, ast.Compare) and len(c.ops) == 1 and isinstance(c.ops[0], ast.In):
                needle, hay = c.left, c.comparators[0]
            if needle is None or not _mentions_user(needle) or not _is_whole_page(hay, page_names):
                continue
            findings.append(
                "WHOLE-PAGE USER NAME at line %d (%s): this looks for a user's name in the whole page, and "
                "the site header prints the signed-in user on every page, so it passes with the field it "
                "means blanked. Look inside the element the claim is about (cut the page at its id, or "
                "parse it) and keep a case where the name is NOT the signed-in user."
                % (c.lineno, fn.name))
    return findings


# Check H: a test that runs something, reads only what did NOT happen, and never looks at
# another result the same run handed back. If the run never started, nothing happened either,
# so the test passes: "refused" and "never ran" look the same to it. A result that is itself
# the answer (`ok, why = allowed(u)`, then `assert not ok`) is a real check and stays quiet,
# unless a name left unread is an exit code (_EXIT_NAME): a crashed run prints nothing, so
# `code, out = run()` then only `assertFalse(out)` is the fault again. Only those names count,
# so `out, err = run()` with only `assertFalse(out)` stays quiet like `ok, err`.
_NEGATIVE_ASSERTS = frozenset({"assertFalse", "assertNotIn", "assertIsNone", "assertNotEqual",
                               "assertNotRegex", "assertNotContains"})
_EXIT_NAME = re.compile(r"(?:rc|ret|code|status|returncode|retcode|exitcode|exit_code|exit_status|"
                        r"return_code|status_code)\d*\Z")


def _negative_test(expr):
    """True for `not x`, `a not in b`, `a != b`, `x is None`."""
    if isinstance(expr, ast.UnaryOp):
        return isinstance(expr.op, ast.Not)
    if not isinstance(expr, ast.Compare):
        return False
    return all(isinstance(op, (ast.NotIn, ast.NotEq))
               or (isinstance(op, ast.Is) and isinstance(right, ast.Constant) and right.value is None)
               for op, right in zip(expr.ops, expr.comparators))


def _answers(node, made):
    """True when the check's whole subject is one returned name being False or None: the run
    said no. `node` is an assert statement or an assertFalse/assertIsNone call."""
    if isinstance(node, ast.Assert):
        test = node.test
        what = test.operand if isinstance(test, ast.UnaryOp) else (
            test.left if isinstance(test, ast.Compare) and isinstance(test.ops[0], ast.Is) else None)
    else:
        what = node.args[0] if node.args and _call_name(node.func) in ("assertFalse", "assertIsNone") else None
    return isinstance(what, ast.Name) and what.id in made


def _check_unread_result(tree):
    findings = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test")):
            continue
        checks = []                                    # (line, negative, node)
        for n in ast.walk(fn):
            if isinstance(n, ast.Assert):
                checks.append((n.lineno, _negative_test(n.test), n))
            elif isinstance(n, ast.Call) and (_call_name(n.func) or "").startswith("assert"):
                checks.append((n.lineno, _call_name(n.func) in _NEGATIVE_ASSERTS, n))
        first = min((line for line, negative, _ in checks if negative), default=None)
        if first is None:
            continue
        runs = [n for n in ast.walk(fn) if isinstance(n, ast.Assign) and n.lineno < first
                and isinstance(n.value, (ast.Call, ast.Await))]
        if not runs:
            continue
        run = max(runs, key=lambda n: n.lineno)
        after = [(negative, node) for line, negative, node in checks if line > run.lineno]
        made = [n.id for n in ast.walk(run.targets[0])
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]
        read = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        unread = [m for m in made if m not in read and not m.startswith("_")]
        exit_unread = any(_EXIT_NAME.match(m) for m in unread)
        if not all(negative and (exit_unread or not _answers(node, made)) for negative, node in after):
            continue
        used = {n.id for _, node in after for n in ast.walk(node) if isinstance(n, ast.Name)}
        if unread and used.intersection(made):
            findings.append(
                "UNREAD RESULT at line %d: %s runs something at line %d, then checks only what did "
                "NOT happen, and never reads %s from that run. A run that crashed or never started "
                "passes too. Assert first that it ran (its exit code, its request count, the "
                "refusal's own words), or name the value with a leading _ if it cannot tell."
                % (fn.lineno, fn.name, run.lineno, ", ".join(repr(u) for u in unread)))
    return findings


# Check I: a TABLE of refusal cases (a loop calling subTest) that pins only the exception CLASS.
# Every case is then satisfied by whichever refusal of that class fires first, so a case meant for
# one check passes on another.
_BUILTIN_RAISES = {"Exception", "BaseException", "ValueError", "TypeError", "KeyError",
                   "IndexError", "RuntimeError", "OSError", "AttributeError", "AssertionError",
                   "LookupError", "NotImplementedError", "ZeroDivisionError", "UnicodeError",
                   "UnicodeDecodeError", "FileNotFoundError", "PermissionError", "SystemExit"}


def _check_refusal_table(tree):
    findings = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test")):
            continue
        for loop in (n for n in ast.walk(fn) if isinstance(n, (ast.For, ast.AsyncFor))):
            if not any(isinstance(c, ast.Call) and _call_name(c.func) == "subTest"
                       for c in ast.walk(loop)):
                continue
            for w in (n for n in ast.walk(loop) if isinstance(n, (ast.With, ast.AsyncWith))):
                for item in w.items:
                    c = item.context_expr
                    if not (isinstance(c, ast.Call) and _call_name(c.func) == "assertRaises"
                            and c.args and item.optional_vars is None):
                        continue
                    exc = _call_name(c.args[0])
                    if exc and exc not in _BUILTIN_RAISES:
                        findings.append(
                            "REFUSAL TABLE at line %d: %s loops over cases and asserts only that "
                            "%s is raised. Every case passes on whichever refusal of that class "
                            "fires first, so a case meant for one check is satisfied by another "
                            "(an earlier guard, a setup mistake). Assert each case's own reason "
                            "(assertRaisesRegex, or `as cm` and read the message), and give each "
                            "case its own hand break." % (w.lineno, fn.name, exc))
    return findings


# OWN ROAD: a test that reaches the product by its own road instead of the page's, so it is green
# while the page is broken. Two shapes, each with an exact tell.
#
# OWN REQUEST: the test builds its own request to an endpoint, while a helper in the same class
# sends that endpoint a field more. SCRIPT BY HAND: a browser check puts one of the app's own
# scripts on a page that is already ready, so the page's real load order is never run.
#
# "own-road: <reason>" on a line of the test (or beside the call) says it is on purpose; a test
# whose name holds the missing field is about that field and is quiet.
_WRITE_VERBS = {"post", "put", "patch", "delete"}
_OWN_ROAD_SAID = re.compile(r"own-road:\s*\S")
_APP_SCRIPT = re.compile(
    r"createElement\(\s*\\?['\"]script\\?['\"]\s*\)[^\n]{0,200}?\.src\s*=\s*\\?['\"`]([^'\"`\\\n]*static/[^'\"`\\\n]*)"
    r"|add_script_tag\(\s*(?:url|path)\s*=[^)\n]*?([^'\")\s]*static/[^'\")\s]*)")


def _request(call):
    """(url name, verb, literal keys or None when the body cannot be read) of one test request
    whose address is `reverse("name", ...)`, else None."""
    if not (isinstance(call.func, ast.Attribute) and call.func.attr in _WRITE_VERBS and call.args):
        return None
    url = call.args[0]
    if not (isinstance(url, ast.Call) and _call_name(url.func) == "reverse" and url.args
            and isinstance(url.args[0], ast.Constant)):
        return None
    body = call.args[1] if len(call.args) > 1 else next(
        (k.value for k in call.keywords if k.arg in ("data", "json")), None)
    if isinstance(body, ast.Call) and _call_name(body.func) == "dumps" and body.args:
        body = body.args[0]
    if isinstance(body, ast.Dict):
        keys = {k.value for k in body.keys if isinstance(k, ast.Constant)}
    elif isinstance(body, ast.Call):
        keys = set()  # a helper's answer: it names no field here
    else:
        return None
    return url.args[0].value, call.func.attr, keys


def _check_own_request(tree, src):
    findings, lines = [], src.splitlines()
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        helpers, tests = {}, []
        for fn in (n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
                sent = _request(call)
                if sent is None:
                    continue
                if fn.name.startswith("test"):
                    tests.append((fn, call, sent))
                elif sent[2]:
                    helpers[sent[:2]] = (fn.name, sent[2])
        for fn, call, (url, verb, keys) in tests:
            helper, usual = helpers.get((url, verb), ("", set()))
            missing = sorted(k for k in usual - keys if str(k) not in fn.name)
            text = "\n".join(lines[fn.lineno - 1:getattr(fn, "end_lineno", call.lineno)])
            if missing and not _OWN_ROAD_SAID.search(text):
                findings.append(
                    "OWN REQUEST at line %d: %s builds its own %s to %s without %s, which this "
                    "class's %s sends. The page may send it too, and then the real save is not the "
                    "one tested. Send it through %s, or read what the page sends; when it is left "
                    "out on purpose, say so with a comment `own-road: <why>`."
                    % (call.lineno, fn.name, verb.upper(), url, ", ".join(map(str, missing)),
                       helper, helper))
    return findings


def _check_script_by_hand(src):
    findings = []
    for number, line in enumerate(src.splitlines(), 1):
        found = _APP_SCRIPT.search(line)
        if found and not _OWN_ROAD_SAID.search(line):
            findings.append(
                "SCRIPT BY HAND at line %d: this check loads the app's own %s onto a page that is "
                "already ready. On the real page that script runs while the page is still loading, "
                "so an order fault is invisible here. Open a page that carries the script itself "
                "(switch the feature on for the local site), or serve the page with it through a "
                "route; when neither is possible, say so with `own-road: <why>` on this line."
                % (number, (found.group(1) or found.group(2)).rsplit("/", 1)[-1]))
    return findings


def analyze(path):
    """Return (status, findings) for one on-disk test file."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            src = f.read()
    except OSError:
        return ("ok", [])
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return (UNPARSEABLE, ["line %s: %s" % (e.lineno, e.msg)])

    # Checks C, D and E run on EVERY eligible test file, including pytest-style ones
    # that the runner-guard checks below deliberately skip.
    findings = list(_check_real_path_defaults(path, tree))
    findings.extend(_check_scratch_reads(tree))
    findings.extend(_check_corpus_claims(tree, src))
    findings.extend(_check_runtime_claims(tree, src))
    findings.extend(_check_corpus_scaled_expectations(tree))
    findings.extend(_check_absence_only(tree))
    findings.extend(_check_bare_name_order(tree))
    findings.extend(_check_render_name_request_only(tree))
    findings.extend(_check_always_true(tree))
    findings.extend(_check_conditional_true(tree))
    findings.extend(_check_unbounded_wait(tree))
    findings.extend(_check_stylesheet_text(tree, src))
    findings.extend(_check_whole_page_user(tree))
    findings.extend(_check_unread_result(tree))
    findings.extend(_check_refusal_table(tree))
    findings.extend(_check_own_request(tree, src))
    findings.extend(_check_script_by_hand(src))

    guard_idx = None
    guard = None
    for i, node in enumerate(tree.body):
        if isinstance(node, ast.If) and _is_main_guard(node.test):
            guard_idx, guard = i, node
            break
    if guard_idx is None:
        return ("ok", findings)  # pytest-style file; autodiscovery handles it
    if _calls_framework_main(guard):
        return ("ok", findings)

    # Check A: tests defined AFTER the custom runner guard are dead code.
    dead = [
        (n.name, n.lineno)
        for n in tree.body[guard_idx + 1:]
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name.startswith("test_")
    ]
    # CLASSES too, not just module-level functions. unittest and Django put
    # every test inside a TestCase subclass, so in those codebases the dead
    # shape that actually occurs is a dead CLASS, and scanning only for
    # FunctionDef meant this check could not fire on the layout it most needed
    # to cover. Proved with a two-way control: a module-level function after
    # the guard was caught, an identical class after the guard was not.
    #
    # Only classes that CONTAIN a test method count, so a helper or a fixture
    # class defined after the guard is not flagged.
    dead += [
        (n.name, n.lineno)
        for n in tree.body[guard_idx + 1:]
        if isinstance(n, ast.ClassDef)
        and any(
            isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef))
            and b.name.startswith("test_")
            for b in n.body
        )
    ]
    if dead:
        names = ", ".join("%s (line %d)" % (n, ln) for n, ln in dead)
        findings.append(
            "DEAD tests defined AFTER the __main__ runner guard: " + names
            + ". The guard's exit halts execution before these defs bind, so "
            "auto-discovery can never see them. Move them ABOVE the runner "
            "guard, then confirm the printed suite total INCREASED by the "
            "number added."
        )
    dead_names = {n for n, _ in dead}

    # Check B (best effort): unregistered test in a hand-list runner.
    if not _has_globals_scan(tree):
        tests = [
            n.name for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name.startswith("test_")
        ]
        counts = {
            name: len(re.findall(r"\b" + re.escape(name) + r"\b", src))
            for name in tests
        }
        invoked_by_name = (
            any(c >= 2 for c in counts.values()) or "globals()[" in src
        )
        if invoked_by_name:
            unreg = [
                name for name, c in counts.items()
                if c == 1 and name not in dead_names
            ]
            if unreg:
                findings.append(
                    "UNREGISTERED tests in a hand-list runner file: "
                    + ", ".join(sorted(unreg))
                    + ". Each is defined but its name appears nowhere else in "
                    "the file, so the runner never calls it. Register it in "
                    "the hand-maintained list and confirm the printed suite "
                    "total INCREASED."
                )

    return ("ok", findings)


FIXTURE_STATE_DIR = os.environ.get("FIXTURE_EDIT_STATE_DIR") or os.path.expanduser(
    "~/.claude/hooks/.fixture-edit-seen")
FIXTURE_NOTE = (
    "FIXTURE EDIT in {path} (inside {name}): a fixture is a witness, not an obstacle. "
    "If a NEW check made tests fail, run the OLD fixture against the NEW code once and "
    "read the failure list: does production ever produce the shape the fixture had? "
    "If yes, the check is wrong, not the fixture. And would this fixture have to change "
    "when the product reaches a state it is designed to reach (a flag, a status, a "
    "rollout stage, a shipped config file)? Then it asserts today's release, not the "
    "contract. (Shown once per file per session.)")


def fixture_edit_function(path, old, new):
    """The helper a modifying Edit landed in, or None.

    Located in the saved file, never in old_string: an Edit can change lines
    inside a helper without touching its `def` line, so a text match on the
    edit alone would miss it. `main` is excluded
    because board-style test files keep every check inside it."""
    if not [l for l in old.splitlines() if l.strip() and l not in new.splitlines()]:
        return None
    try:
        src = open(path, encoding="utf-8").read()
        tree = ast.parse(src)
    except Exception:
        return None
    at = src.find(new) if new else -1
    if at < 0:
        return None
    line = src[:at].count("\n") + 1
    enclosing = [n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.lineno <= line <= (n.end_lineno or n.lineno)]
    if not enclosing:
        return None
    outer = max(enclosing, key=lambda n: (n.end_lineno or n.lineno) - n.lineno)
    if outer.name.startswith("test_") or outer.name == "main":
        return None
    return outer.name


def _once_scope(payload):
    """The key a "once per session" warning is remembered under: the session, plus the agent
    when a subagent is the caller. A subagent's hooks carry the parent's session_id with
    `agent_id` set (Claude Code hooks docs).
    So the key adds the agent, and a helper's warning is kept apart from the main
    thread's.
    """
    session = str(payload.get("session_id") or "")
    agent = payload.get("agent_id")
    return session + "@" + str(agent) if session and agent else session


def _first_fixture_note(session_id, path):
    """True the first time this session edits a fixture in `path`."""
    safe = "".join(c for c in str(session_id or "unknown") if c.isalnum() or c in "-_")
    state = os.path.join(FIXTURE_STATE_DIR, (safe or "unknown") + ".json")
    try:
        seen = json.load(open(state, encoding="utf-8"))
    except Exception:
        seen = []
    if path in seen:
        return False
    try:
        os.makedirs(FIXTURE_STATE_DIR, exist_ok=True)
        with open(state, "w", encoding="utf-8", newline="") as fh:
            json.dump(seen + [path], fh)
    except Exception:
        pass
    return True


# Check G: a test's stand-in (a method of a Fake/Stub class, or a mock.patch target)
# copies a function this same change just ADDED to real code, so the new code itself may
# never run under test.
# The stand-in encodes the author's belief about the new code, so the test passes
# on that belief. This fires the first time a test file holds such a stand-in in a
# session, when one test through the real code is cheapest to add.
_FAKE_CLASS_RE = re.compile(r"^(?:Fake|Stub)")
_ADDED_DEF_RE = re.compile(r"^\+\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")
_REMOVED_DEF_RE = re.compile(r"^-\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")
_ANY_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", re.M)
FAKE_MIRROR_NOTE = (
    "FAKE MIRRORS NEW CODE in {path}: {items}. A stand-in for code this change just wrote "
    "tests your belief about that code, not the code. Make sure at least one test runs the "
    "REAL new function with only the transport faked (the HTTP session, the clock, the "
    "filesystem), never a fake of a layer in between, or a guard in that layer stays unseen. "
    "(Shown once per stand-in per session.)")


def _is_test_path(rel):
    parts = rel.split("/")
    return "tests" in parts[:-1] or "test" in parts[:-1] or eligible(rel) \
        or parts[-1] == "conftest.py"


def _git(repo, *args):
    try:
        r = subprocess.run(["git", "-C", repo] + list(args), capture_output=True,
                           text=True, timeout=5, encoding="utf-8", errors="replace")
    except Exception:
        return None
    return r.stdout if r.returncode == 0 else None


def _diff_base(repo):
    """Where this change starts: the merge base with the remote's default branch, else HEAD."""
    for ref in ("origin/HEAD", "origin/main", "origin/master"):
        base = (_git(repo, "merge-base", "HEAD", ref) or "").strip()
        if base:
            return base
    return "HEAD"


def added_real_defs(repo, base=None, head=None):
    """{name: path} of each function a non-test .py file gained since `base`, up to `head`
    (or the working tree, untracked files included, when head is None). A def whose line
    only changed (removed and re-added in the same file) is not new."""
    base = base or _diff_base(repo)
    out = _git(repo, "diff", "--unified=0", "--no-color", "--no-ext-diff", base,
               *([head] if head else []), "--", "*.py") or ""
    added, removed, path = {}, set(), None
    for line in out.splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            if line.startswith("+++ "):
                p = line[4:]
                path = p[2:] if p.startswith("b/") and not _is_test_path(p[2:]) else None
            continue
        if path is None:
            continue
        m = _ADDED_DEF_RE.match(line)
        if m:
            added.setdefault(m.group(1), path)
            continue
        m = _REMOVED_DEF_RE.match(line)
        if m:
            removed.add((m.group(1), path))
    if head is None:
        for rel in (_git(repo, "ls-files", "--others", "--exclude-standard", "--", "*.py") or "").split():
            if _is_test_path(rel):
                continue
            try:
                src = open(os.path.join(repo, rel), encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for name in _ANY_DEF_RE.findall(src):
                added.setdefault(name, rel)
    return {n: p for n, p in added.items()
            if not n.startswith("__") and (n, p) not in removed}


def _patch_target(call):
    """The attribute a mock.patch / patch.object call replaces, or None."""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    args = call.args
    if name == "object" and isinstance(func, ast.Attribute) and len(args) >= 2:
        inner = func.value
        if (getattr(inner, "attr", None) or getattr(inner, "id", None)) == "patch":
            arg = args[1]
            return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None
    if name == "patch" and args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
        return args[0].value.rsplit(".", 1)[-1]
    return None


def fake_mirror_findings(src, added):
    """One line per stand-in in `src` that copies a name in `added` ({name: real path})."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and _FAKE_CLASS_RE.match(node.name):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in added:
                    found.append("%s.%s stands in for %s, new in %s"
                                 % (node.name, item.name, item.name, added[item.name]))
        elif isinstance(node, ast.Call):
            target = _patch_target(node)
            if target and target in added:
                found.append("a mock.patch of %s (line %d) stands in for %s, new in %s"
                             % (target, node.lineno, target, added[target]))
    return list(dict.fromkeys(found))


def fake_mirror_note(path, scope):
    repo = (_git(os.path.dirname(os.path.abspath(path)), "rev-parse", "--show-toplevel") or "").strip()
    if not repo:
        return None
    try:
        src = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return None
    if "Fake" not in src and "Stub" not in src and "patch" not in src:
        return None
    findings = fake_mirror_findings(src, added_real_defs(repo))
    state = os.environ.get("FAKE_MIRROR_STATE_DIR") or os.path.expanduser(
        "~/.claude/hooks/.fake-mirror-seen")
    fresh = [f for f in findings if _first_seen(state, scope, path + "::" + f)]
    if not fresh:
        return None
    return FAKE_MIRROR_NOTE.format(path=path, items="; ".join(fresh))


# Check F: a script that hands out PASS/FAIL verdicts, wherever it lives (a tools/
# script is not a test file, so Checks A to E never see it).
# A check that cannot fail reads exactly like one that passed. This fires the
# first time a PASS/FAIL script is written in a session, which is the moment a
# control is cheapest to add.
VERDICT_STATE_DIR = os.environ.get("VERDICT_STATE_DIR") or os.path.expanduser(
    "~/.claude/hooks/.verdict-script-seen")
_VERDICT_TOKENS = (re.compile(r"""["']PASS["']"""), re.compile(r"""["']FAIL["']"""))
VERDICT_NOTE = (
    "VERIFICATION SCRIPT {path} hands out PASS/FAIL ({n} verdict line(s): {lines}). "
    "Before trusting any PASS it prints, give EACH check a control that MUST FAIL and run "
    "it once: the old code (run from its own folder, or `python -m` loads the new one), a "
    "mutation of the guarded code, or an injected bad sample. Ask per check: could this "
    "PASS if the behaviour were broken? (timing that never races, a file read before it "
    "can exist, a kill that takes the case it should test with it). "
    "(Shown once per file per session.)")


def verdict_lines(src):
    """Line numbers carrying a quoted PASS or FAIL token, or [] when the file lacks either."""
    if not all(t.search(src) for t in _VERDICT_TOKENS):
        return []
    return [i for i, line in enumerate(src.splitlines(), 1)
            if any(t.search(line) for t in _VERDICT_TOKENS)]


def _first_seen(state_dir, session_id, path):
    """True the first time this session meets `path` in `state_dir`."""
    safe = "".join(c for c in str(session_id or "unknown") if c.isalnum() or c in "-_")
    state = os.path.join(state_dir, (safe or "unknown") + ".json")
    try:
        seen = json.load(open(state, encoding="utf-8"))
    except Exception:
        seen = []
    if path in seen:
        return False
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(state, "w", encoding="utf-8", newline="") as fh:
            json.dump(seen + [path], fh)
    except Exception:
        pass
    return True


def verdict_note(path, session_id):
    if not path.endswith(".py") or _SKIP_DIRS.intersection(path.split(os.sep)):
        return None
    try:
        src = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return None
    lines = verdict_lines(src)
    if not lines or not _first_seen(VERDICT_STATE_DIR, session_id, path):
        return None
    shown = ", ".join(str(n) for n in lines[:6]) + (" ..." if len(lines) > 6 else "")
    return VERDICT_NOTE.format(path=path, n=len(lines), lines=shown)


def _emit(messages):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": " | ".join(messages),
        }
    }))


def run_cli(path):
    if not os.path.isfile(path):
        print("no such file: " + path)
        return 1
    status, findings = analyze(path)
    if status == UNPARSEABLE:
        print("UNPARSEABLE %s: %s" % (path, "; ".join(findings)))
        return 1
    for f in findings:
        print("%s: %s" % (path, f))
    return 1 if findings else 0


def run_hook():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    tool = data.get("tool_name") or ""
    tool_input = data.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return

    via_bash = False
    appended = False
    if tool in ("Write", "Edit", "MultiEdit"):
        paths = [tool_input.get("file_path") or ""]
    elif tool == "Bash":
        command = tool_input.get("command") or ""
        # Fast bail before any regex work.
        if (">" not in command and "tee" not in command) or extract_write_targets is None:
            return
        paths = extract_write_targets(command, data.get("cwd"))
        via_bash = True
        appended = bool(_APPEND_RE.search(
            strip_heredocs(command)[0] if strip_heredocs else command))
    else:
        return

    messages = []
    for path in paths:
        if path and os.path.isfile(path):
            note = verdict_note(path, _once_scope(data))
            if note:
                messages.append(note)
        if not path or not eligible(path) or not os.path.isfile(path):
            continue
        status, findings = analyze(path)
        if status == UNPARSEABLE:
            # Mid-edit syntax states are normal on the Edit branch; a shell
            # write that breaks a test file is near-certainly a heredoc
            # mis-quote and gets flagged.
            if via_bash:
                messages.append(
                    "TEST-INTEGRITY CHECK on " + path + ": a shell write left "
                    "this test file UNPARSEABLE (" + "; ".join(findings) + "). "
                    "Add tests with Edit/Write, not shell redirection."
                )
        elif findings:
            messages.append(
                "TEST-INTEGRITY CHECK on " + path + ": " + " ".join(findings)
                + (" (This file was written via shell redirection; prefer "
                   "Edit/Write for test files.)" if via_bash else "")
            )
        elif via_bash and appended:
            # Warn on a clean append too.
            messages.append(APPEND_NOTE.format(path=path))
        if status != UNPARSEABLE:
            note = fake_mirror_note(path, _once_scope(data))
            if note:
                messages.append(note)
        if tool == "Edit":
            name = fixture_edit_function(path, tool_input.get("old_string") or "",
                                         tool_input.get("new_string") or "")
            if name and _first_fixture_note(_once_scope(data), path):
                messages.append(FIXTURE_NOTE.format(path=path, name=name))
    if messages:
        _emit(messages)


def main():
    if "--file" in sys.argv:
        idx = sys.argv.index("--file")
        if idx + 1 >= len(sys.argv):
            print("usage: test-integrity-check.py --file <path>")
            sys.exit(2)
        sys.exit(run_cli(sys.argv[idx + 1]))
    try:
        run_hook()
    except Exception:
        pass  # advisory hook: never break the tool call
    sys.exit(0)


if __name__ == "__main__":
    main()
