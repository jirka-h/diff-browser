# Upstream bug report draft: diffoscope linediff() crash

Status: **not yet filed** — the salsa.debian.org account created for filing
is pending administrator approval (2026-12-09). File at
https://salsa.debian.org/reproducible-builds/diffoscope/-/issues
once approved. Until upstream carries a fix, this repository's image build
patches the crash (see the Containerfile, commits ca9ebb4 → ccdc26d).

## Title

```
linediff() crashes with "ValueError: not enough values to unpack" when the
character-level diff yields empty tuples (identical lines)
```

## Description

### Summary

`diffoscope.diff.linediff()` crashes with `ValueError: not enough values to
unpack (expected 2, got 0)` when the character-level Wagner-Fischer diff
produces a degenerate result, killing the entire comparison with exit 2.

Affected: 297 (Debian package, trixie) and 341 (PyPI), both verified.

### Minimal reproducer

```python
from diffoscope.diff import linediff
linediff("abc", "abc", "<", ">")
# ValueError: not enough values to unpack (expected 2, got 0)
```

### Real-world traceback

Comparing two .tar.xz archives (kernel test results, ~3.2k members each)
containing diff blocks with identical lines:

```
  File "diffoscope/diff.py", line 715, in items
    yield from self.empty_buffer()
  File "diffoscope/diff.py", line 602, in empty_buffer
    yield from self.match_lines(l0, l1)
  File "diffoscope/diff.py", line 588, in match_lines
    yield from self.yield_line(line, line)
  File "diffoscope/diff.py", line 625, in yield_line
    s1, s2 = linediff(s1, s2, self.diffon, self.diffoff)
  File "diffoscope/diff.py", line 432, in linediff
    l1, l2 = zip(*linediff_simplify(linediff_wagnerfischer(s, t)))
ValueError: not enough values to unpack (expected 2, got 0)
```

### Analysis

For identical lines (reached via `match_lines` → `yield_line(line, line)`),
`linediff` strips the common prefix and suffix, leaving `s == t == ""`, and
`linediff_simplify(linediff_wagnerfischer("", ""))` returns a degenerate
operation list. The failing shape is not only the empty list: it can be a
**non-empty list of empty tuples**, in which case `zip(*ops)` yields zero
elements and the two-name unpack raises. Note that an `if ops:` guard is
therefore *not* sufficient to fix this.

### Proposed fix

```diff
--- a/diffoscope/diff.py
+++ b/diffoscope/diff.py
@@ -429,7 +429,10 @@ def linediff(s, t, diffon, diffoff):
-    l1, l2 = zip(*linediff_simplify(linediff_wagnerfischer(s, t)))
+    try:
+        l1, l2 = zip(*linediff_simplify(linediff_wagnerfischer(s, t)))
+    except ValueError:
+        l1, l2 = (), ()
```

Identical lines then render without character-level highlights, which is the
correct result; the downstream `"".join(to_string(*x) for x in l1)` handles
the empty sequence fine. We carry this patch in production and it resolves
the crash on the affected data.

Happy to provide the full input files if useful, though the one-line
reproducer above triggers it deterministically.
