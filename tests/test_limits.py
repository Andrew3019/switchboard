"""What `sb web` keeps of the two tools' usage reports."""

import json
import unittest

from switchboard import limits


class Reports(unittest.TestCase):
    def test_only_names_percentages_and_times_are_kept(self):
        claude = json.dumps({"type": "assistant", "account": "a-1", "usage_report": {"rate_limits": {
            "org": "o-1", "limits": [
                {"kind": "session", "percent": 65, "resets_at": "2026-12-17T12:00:00+00:00",
                 "scope": None},
                {"kind": "weekly_scoped", "percent": 0, "resets_at": "2026-12-20T10:00:00+00:00",
                 "scope": {"model": {"display_name": "Big"}}}]}}})
        self.assertEqual(limits.claude_limits(f"not json\n{claude}\n"), [
            {"name": "5 hours", "percent": 65, "window": 18000, "resets_at": 1797508800},
            {"name": "Week, Big", "percent": 0, "window": 604800, "resets_at": 1797760800}])
        codex = {"accountId": "a-2", "rateLimits": {
            "primary": {"usedPercent": 8, "windowDurationMins": 300, "resetsAt": 1797508800},
            "secondary": {"usedPercent": 31.4, "windowDurationMins": 10080,
                          "resetsAt": 1797760800}}}
        self.assertEqual(limits.codex_limits(codex), [
            {"name": "5 hours", "percent": 8, "window": 18000, "resets_at": 1797508800},
            {"name": "Week", "percent": 31, "window": 604800, "resets_at": 1797760800}])
        self.assertEqual(limits.claude_limits('{"type": "result"}'), [])
