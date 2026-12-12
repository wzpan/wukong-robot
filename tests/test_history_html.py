# -*- coding: utf-8 -*-
"""Regression tests for chat history URL rendering."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from robot import utils


def test_multiple_image_urls_are_rendered_separately():
    text = "看这个 https://img.example.com/a.png 和 https://img.example.com/b.jpg"
    expected = (
        '看这个 <a data-fancybox="images" href="https://img.example.com/a.png">'
        '<img src=https://img.example.com/a.png class="img fancybox"></img></a> 和 '
        '<a data-fancybox="images" href="https://img.example.com/b.jpg">'
        '<img src=https://img.example.com/b.jpg class="img fancybox"></img></a>'
    )
    assert utils.formatHistoryText(text) == expected


def test_image_url_with_adjacent_punctuation_is_not_swallowed():
    text = "图: https://img.example.com/a.png, 谢谢"
    out = utils.formatHistoryText(text)
    assert 'href="https://img.example.com/a.png"' in out
    assert "图: " in out and ", 谢谢" in out


def test_plain_url_at_start_is_still_linkified():
    text = "https://example.com/page?x=1"
    expected = (
        '<a href=https://example.com/page?x=1 target="_blank">'
        'https://example.com/page?x=1</a>'
    )
    assert utils.formatHistoryText(text) == expected
