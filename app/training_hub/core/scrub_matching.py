"""Matching of content scrub rules.

This file also runs as a program of its own, see `find_regex_matches`. It must only import the standard library.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from functools import lru_cache

# Uploads wait for this, and the mod gives up after 15 seconds.
REGEX_TIME_LIMIT_SECONDS = 5.0
# Comments, and with (?x) also spaces, may stand before a flag.
_LEADING_REGEX_FLAGS_RE = re.compile(r"(?:(?:\s|#.*\n|\(\?#[^)]*\))*\(\?[aiLmsux]+\))+")


def count_plain_text_matches(value: str, pattern_text: str, match_mode: str) -> int:
    if match_mode == "exact":
        return int(value == pattern_text)
    if match_mode == "starts_with":
        return int(value.startswith(pattern_text))
    if match_mode == "ends_with":
        return int(value.endswith(pattern_text))
    return value.count(pattern_text)


def count_regex_matches(value: str, regex: re.Pattern[str], match_mode: str) -> int:
    if match_mode == "exact":
        return int(regex.fullmatch(value) is not None)
    if match_mode == "starts_with":
        match = regex.match(value)
        return int(match is not None and match.end() > 0)
    if match_mode == "ends_with":
        match = _anchored_at_end(regex).search(value)
        return int(match is not None and match.end() > match.start())
    return sum(1 for _ in regex.finditer(value))


@lru_cache(maxsize=256)
def _anchored_at_end(regex: re.Pattern[str]) -> re.Pattern[str]:
    """Require the match to end with the text. Looking at the last of all matches would miss overlapping ones."""
    # Global flags such as (?i) must stay at the very start of an expression.
    flags_match = _LEADING_REGEX_FLAGS_RE.match(regex.pattern)
    leading_flags = flags_match.group(0) if flags_match is not None else ""
    # The line break ends a trailing comment in a pattern with the (?x) flag.
    line_break = "\n" if regex.flags & re.VERBOSE else ""
    return re.compile(f"{leading_flags}(?:{regex.pattern[len(leading_flags):]}{line_break})\\Z")


def find_regex_matches(rules: list[tuple[str, str]], cases: list[list[str]]) -> list[list[list[int]] | None]:
    """Search the texts of every case for (match mode, pattern) rules.

    Returns the indexes of the matching texts and the match count of every rule for each case, and None for the
    cases that could not be checked in time. Python cannot interrupt a regular expression, and a slow one stops
    all threads. A process of its own can be stopped.
    """
    job = json.dumps({"rules": rules, "cases": cases}).encode("ascii")
    try:
        output = subprocess.run(
            [sys.executable, "-I", "-S", __file__],
            input=job,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            timeout=REGEX_TIME_LIMIT_SECONDS,
            check=False,
        ).stdout
    except subprocess.TimeoutExpired as exception:
        output = exception.stdout or b""

    # A process that was stopped can leave half a line behind.
    lines = output.split(b"\n")[:-1]
    results: list[list[list[int]] | None] = [json.loads(line) for line in lines]
    return results + [None] * (len(cases) - len(results))


def _main() -> None:
    job = json.load(sys.stdin)
    rules = [(match_mode, re.compile(pattern)) for match_mode, pattern in job["rules"]]
    for texts in job["cases"]:
        matching_texts = []
        match_counts = [0] * len(rules)
        for text_index, text in enumerate(texts):
            counts = [count_regex_matches(text, regex, match_mode) for match_mode, regex in rules]
            if any(counts):
                matching_texts.append(text_index)
                match_counts = [total + count for total, count in zip(match_counts, counts)]
        print(json.dumps([matching_texts, match_counts]), flush=True)


if __name__ == "__main__":
    _main()
