# -*- coding: utf-8 -*-
"""Regression tests for the reminder plugin's missing-slot handling."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plugins.Reminder import Plugin


class FakeNLU(object):
    def __init__(self, times=None, original_times=None, contents=None):
        self.times = times if times is not None else []
        self.original_times = original_times if original_times is not None else []
        self.contents = contents if contents is not None else []

    def getSlotWords(self, parsed, intent, name):
        if name == "user_remind_time":
            return self.times
        if name == "user_wild_content":
            return self.contents
        return []

    def getSlotOriginalWords(self, parsed, intent, name):
        return self.original_times


class FakeCon(object):
    def __init__(self, nlu):
        self.nlu = nlu
        self.said = []

    def say(self, text, cache=False, plugin=None, onCompleted=None):
        self.said.append(text)


def test_add_reminder_without_time_slot_reports_missing_time():
    """SET_REMIND matched but no time slot -> friendly message, not IndexError."""
    con = FakeCon(FakeNLU())
    plugin = Plugin(con)
    plugin.add_reminder({})
    assert con.said == ["添加提醒失败。请说明需要我提醒的时间"]


def test_add_reminder_without_content_slot_reports_missing_content():
    """SET_REMIND matched with a time slot but no content slot -> friendly message."""
    nlu = FakeNLU(
        times=["2024-01-01|10:00:00"],
        original_times=['2024年1月1日10点'],
        contents=[],
    )
    con = FakeCon(nlu)
    plugin = Plugin(con)
    plugin.add_reminder({})
    assert con.said == ["添加提醒失败。请说明需要我提醒做什么"]
