import unittest
from datetime import datetime, timezone

from ..release_age import ReleaseAgePolicy

NOW = datetime(2026, 1, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()


def release(date, version="1.0.0"):
    return {"version": version, "date": date}


def policy(hours):
    return ReleaseAgePolicy(hours, clock=lambda: NOW)


class ReleaseAgePolicyTests(unittest.TestCase):
    def test_disabled_policy_accepts_any_release(self):
        self.assertTrue(policy(0).is_mature(release("2026-01-10 11:59:59")))
        self.assertTrue(policy(0).is_mature({"version": "1.0.0"}))

    def test_release_must_reach_minimum_age(self):
        self.assertTrue(policy(24).is_mature(release("2026-01-09 12:00:00")))
        self.assertFalse(policy(24).is_mature(release("2026-01-09 12:00:01")))

    def test_other_date_formats(self):
        self.assertTrue(policy(24).is_mature(release("2026-01-09")))
        self.assertTrue(policy(24).is_mature(release("2026-01-09T12:00:00Z")))
        self.assertFalse(policy(24).is_mature(release("2026-01-09T12:00:00-02:00")))

    def test_unknown_age_is_held_back(self):
        self.assertFalse(policy(1).is_mature({"version": "1.0.0"}))
        self.assertFalse(policy(1).is_mature(release(None)))
        self.assertFalse(policy(1).is_mature(release("yesterday")))

    def test_newest_mature(self):
        releases = [release("2026-01-10 11:00:00", "3.0.0"), release("2026-01-01 00:00:00", "2.0.0")]
        self.assertEqual("2.0.0", policy(24).newest_mature(releases)["version"])
        self.assertIsNone(policy(24 * 365).newest_mature(releases))

    def test_restrict_copies_without_changing_source(self):
        info = {"name": "a", "releases": [release("2026-01-10 11:00:00", "2.0.0"), release("2026-01-01")]}
        restricted = policy(24).restrict(info)
        self.assertEqual(["1.0.0"], [r["version"] for r in restricted["releases"]])
        self.assertEqual(2, len(info["releases"]))
        self.assertIsNone(policy(24 * 365).restrict(info))
        self.assertIs(info, policy(0).restrict(info))

    def test_from_settings(self):
        self.assertEqual(0, ReleaseAgePolicy.from_settings({}).min_age_hours)
        self.assertEqual(48, ReleaseAgePolicy.from_settings({"auto_upgrade_min_age": "48"}).min_age_hours)
        self.assertEqual(0, ReleaseAgePolicy.from_settings({"auto_upgrade_min_age": -1}).min_age_hours)
        self.assertEqual(0, ReleaseAgePolicy.from_settings({"auto_upgrade_min_age": "2d"}).min_age_hours)
