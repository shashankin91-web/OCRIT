"""Cleaning the OCR model's reply: loop cut (C), joining strips (D), reasoning removal (E)."""
from __future__ import annotations

from doc_ocr.ocr.engines import collapse_loops, merge_strips
from doc_ocr.reasoning import ThinkingStatus, strip_reasoning

HEAD = "| Date | Narration | Amount |\n|---|---|---|"
CHARGE = "| 01-11 | SMS charges | 0.00 |"


# ---------------------------------------------------------------------- C. loop cut


def test_repeated_table_rows_are_kept():
    text = "\n".join([HEAD, CHARGE, CHARGE, CHARGE, CHARGE, "| 02-11 | Salary | 50,000.00 |",
                      "| 03-11 | Rent | 15,000.00 |"])
    out, looped = collapse_loops(text, truncated=False)
    assert out == text and not looped
    out, looped = collapse_loops(text, truncated=True)  # rows after the repeats: not a loop either
    assert "Salary" in out and "Rent" in out and not looped


def test_real_loop_at_token_limit_is_cut():
    text = "\n".join([HEAD, "| 02-11 | Salary | 50,000.00 |"] + [CHARGE] * 30 + ["| 01-11 | SMS ch"])
    out, looped = collapse_loops(text, truncated=True)
    assert looped and out.count("SMS charges") == 1 and "Salary" in out


def test_long_loop_cut_even_without_limit():
    out, looped = collapse_loops("\n".join(["Title"] + ["Thank you"] * 25), truncated=False)
    assert looped and out == "Title\nThank you"


def test_short_repeat_at_limit_but_not_at_end_kept():
    text = "\n".join(["a b"] * 5 + ["other line", "last"])
    assert collapse_loops(text, truncated=True) == (text, False)


# ---------------------------------------------------------------------- D. joining strips


def test_overlap_dropped_once():
    top = "\n".join([HEAD, "| 1 | A | 10 |", "| 2 | B | 20 |", "| 3 | C | 30 |"])
    bottom = "\n".join(["| 2 | B | 20 |", "| 3 | C | 30 |", "| 4 | D | 40 |"])
    out = merge_strips([top, bottom])
    assert out.count("| 2 | B | 20 |") == 1 and out.count("| 3 | C | 30 |") == 1 and "| 4 | D | 40 |" in out


def test_real_repeated_row_after_overlap_kept():
    top = "\n".join([HEAD, "| 1 | A | 10 |", CHARGE])
    bottom = "\n".join([CHARGE, CHARGE, CHARGE, "| 9 | Z | 90 |"])  # overlap = 1 row, then 2 more real rows
    out = merge_strips([top, bottom])
    assert out.count(CHARGE) == 3 and out.endswith("| 9 | Z | 90 |")


def test_rows_matching_earlier_lines_not_dropped_without_overlap():
    top = "\n".join([HEAD, CHARGE, "| 1 | A | 10 |"])
    bottom = "\n".join([CHARGE, "| 2 | B | 20 |"])  # CHARGE is in the top strip but not at its end
    out = merge_strips([top, bottom])
    assert out.count(CHARGE) == 2


def test_repeated_header_and_cut_lines():
    # strip edge cuts row 4 at the bottom of the top strip and row 2 at the top of the bottom strip
    top = "\n".join([HEAD, "| 1 | A | 10 |", "| 2 | B | 20 |", "| 3 | C | 30 |", "| 4 | D |"])
    bottom = "\n".join([HEAD, "B | 20 |", "| 3 | C | 30 |", "| 4 | D | 40 |", "| 5 | E | 50 |"])
    out = merge_strips([top, bottom]).splitlines()
    assert out == HEAD.splitlines() + ["| 1 | A | 10 |", "| 2 | B | 20 |", "| 3 | C | 30 |",
                                       "| 4 | D | 40 |", "| 5 | E | 50 |"]


def test_no_overlap_found_keeps_everything():
    assert merge_strips(["line one\nline two", "line three"]) == "line one\nline two\nline three"


# ---------------------------------------------------------------------- E. reasoning


def test_strip_reasoning_variants():
    assert strip_reasoning("<think>let me see</think>\n# Title") == ("# Title", True)
    assert strip_reasoning("I should read the table first.\n</think>\n\n| a | b |") == ("| a | b |", True)
    assert strip_reasoning("<think>still thinking when tokens ran o") == ("", True)
    assert strip_reasoning("| a | b |") == ("| a | b |", False)


def test_thinking_status():
    s = ThinkingStatus("OCR")
    assert s.as_dict()["thinking"] == "unknown"
    s.accepted()
    assert s.as_dict()["thinking"] == "off"
    s.saw_reasoning()
    assert s.as_dict() == {"thinking": "on", "thinking_off_flag": "accepted", "replies_with_reasoning": 1}
    r = ThinkingStatus("QA")
    r.rejected("unknown field chat_template_kwargs")
    assert r.as_dict()["thinking_off_flag"] == "rejected" and r.as_dict()["thinking"] == "unknown"
