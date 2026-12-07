# -*- coding: utf-8 -*-
"""Built-in text diff rendering (stdlib only).

The default compare backend renders a side-by-side diff of two tree files
with difflib.HtmlDiff -- zero dependencies beyond the standard library, so
the public project works everywhere. An external diff service and
diffoscope remain available as configuration; see config.py.

Callers enforce the size/line caps (config.diff_max_bytes /
diff_max_lines) before reaching make_side_by_side(); difflib's cost grows
quadratically in the worst case, so the caps are what keeps rendering
interactive.
"""
import difflib


def make_side_by_side(text1, text2, desc1, desc2):
    """Render two texts as a side-by-side HTML diff table.

    Lines are wrapped at 120 columns (result-tree logs often carry very
    long lines; without wrapping the two-panel table becomes unreadably
    wide). The returned HTML is a <table class="diff"> fragment; diff.css
    styles it. difflib HTML-escapes the line content.
    """
    differ = difflib.HtmlDiff(tabsize=4, wrapcolumn=120)
    return differ.make_table(text1.splitlines(), text2.splitlines(),
                             fromdesc=desc1, todesc=desc2, context=False)
