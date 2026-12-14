"""Emulates the Arduino IDE sketch preprocessing step (testing only).

The Arduino IDE (arduino-cli) adds a declaration ("prototype") for every
function of a .ino sketch and inserts all of them just above the FIRST
function definition. A type used in a function signature must therefore be
defined above the first function, or the real build fails with
"'X' does not name a type". Plain C++ compilation does not show this, so the
host simulation compiles the preprocessed output of this script.

Usage: python arduino_preprocess.py input.ino output.cpp
"""

from __future__ import annotations

import re
import sys

_KEYWORDS = {"if", "for", "while", "switch", "return", "sizeof", "struct", "enum",
             "class", "union", "typedef", "namespace"}


def _mask(src: str) -> str:
    """Blank out comments, strings, chars and raw strings (keep newlines/positions)."""
    out = list(src)
    i, n = 0, len(src)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        if src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif src.startswith('R"', i):
            m = re.match(r'R"([^(\s]*)\(', src[i:])
            end = src.find(")" + m.group(1) + '"', i)
            blank(i, end + len(m.group(1)) + 2)
            i = end + len(m.group(1)) + 2
        elif src[i] in "\"'":
            q, j = src[i], i + 1
            while j < n and src[j] != q:
                j += 2 if src[j] == "\\" else 1
            blank(i, j + 1)
            i = j + 1
        else:
            i += 1
    return "".join(out)


def find_functions(src: str) -> list[tuple[int, str]]:
    """(offset of the definition start, prototype text) for top-level functions."""
    masked = _mask(src)
    funcs = []
    depth = 0
    stmt_start = 0
    i = 0
    while i < len(masked):
        c = masked[i]
        if c == "#" and depth == 0 and (i == 0 or masked[i - 1] == "\n"):
            j = masked.find("\n", i)
            i = len(masked) if j < 0 else j
            stmt_start = i
            continue
        if c == "{":
            if depth == 0:
                header = masked[stmt_start:i].strip()
                m = re.match(r"^([\w:<>\s\*&,]+?)\s*\b(\w+)\s*\((.*)\)\s*(const)?$", header,
                             re.DOTALL)
                if m and m.group(2) not in _KEYWORDS and "=" not in header \
                        and not re.match(r"^(struct|enum|class|union|typedef)\b", header):
                    proto = " ".join(masked[stmt_start:i].split())  # comments removed
                    lead = len(masked[stmt_start:i]) - len(masked[stmt_start:i].lstrip())
                    funcs.append((stmt_start + lead, proto + ";"))
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                stmt_start = i + 1
        elif c == ";" and depth == 0:
            stmt_start = i + 1
        i += 1
    return funcs


def preprocess(src: str) -> str:
    funcs = find_functions(src)
    if not funcs:
        return "#include <Arduino.h>\n" + src
    first = funcs[0][0]
    line = src.count("\n", 0, first) + 1
    protos = "\n".join(p for _, p in funcs)
    return ("#include <Arduino.h>\n" + src[:first] + protos + f"\n#line {line}\n" + src[first:])


if __name__ == "__main__":
    text = open(sys.argv[1], encoding="utf-8").read()
    open(sys.argv[2], "w", encoding="utf-8").write(preprocess(text))
