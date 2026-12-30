"""Run with: python -m unittest discover -s controller"""
import contextlib
import io
import json
import types
import unittest
from unittest import mock

import healer

GOOD, BAD = 0.0, 0.9


def rs(name, revision, rolled_back=False, owner="uid-1"):
    notes = {healer.REVISION: str(revision)}
    if rolled_back:
        notes[healer.ROLLED_BACK] = "2026-01-01T00:00:00Z"
    return {"metadata": {"name": name, "annotations": notes,
                         "ownerReferences": [{"uid": owner}]}}


def deployment(revision):
    return {"metadata": {"uid": "uid-1", "annotations": {healer.REVISION: str(revision)}}}


class PickRevision(unittest.TestCase):
    def test_takes_the_newest_earlier_revision(self):
        self.assertEqual(healer.pick_revision(deployment(10), [rs("a", 2), rs("b", 9), rs("c", 10)]),
                         ("c", 9))

    def test_first_deploy_has_nothing_to_go_back_to(self):
        self.assertEqual(healer.pick_revision(deployment(1), [rs("a", 1)]), ("a", None))

    def test_skips_a_revision_that_was_rolled_back(self):
        sets = [rs("oldest", 1), rs("bad", 2, rolled_back=True), rs("good", 3)]
        self.assertEqual(healer.pick_revision(deployment(3), sets), ("good", 1))

    def test_ignores_replicasets_of_other_deployments(self):
        self.assertEqual(healer.pick_revision(deployment(3), [rs("x", 2, owner="uid-2"), rs("a", 3)]),
                         ("a", None))


class Loop(unittest.TestCase):
    """Drives tick() with a fake clock, a fake Prometheus and a fake kubectl."""

    def setUp(self):
        self.now = 1000.0
        self.rps, self.ratio = 5.0, GOOD
        self.sets = [rs("good", 1), rs("bad", 2)]
        self.failing = ()          # kubectl verbs that exit non-zero
        self.heals = True          # does a rollback bring the error ratio down?
        self.commands = []
        self.healer = healer.Healer(types.SimpleNamespace(
            namespace="ns", deployment="app", window="30s", prom_url="http://prom",
            threshold=0.2, breaches=3, interval=5, cooldown=60, min_rps=0.2, dry_run=False))
        for target, fake in {
            "healer.prom_query": self.query, "healer.run": self.run_cmd,
            "healer.kubectl_json": self.get, "healer.time.monotonic": lambda: self.now,
            "healer.time.sleep": self.sleep,
        }.items():
            patch = mock.patch(target, fake)
            patch.start()
            self.addCleanup(patch.stop)

    def sleep(self, seconds):
        self.now += seconds

    def query(self, _url, expr):
        if isinstance(self.ratio, Exception):
            raise self.ratio
        return self.ratio if "5.." in expr else self.rps

    def get(self, _ns, what):
        return deployment(2) if what.startswith("deploy/") else {"items": self.sets}

    def run_cmd(self, cmd):
        verb = "annotate" if "annotate" in cmd else cmd[4]
        self.commands.append(cmd)
        if verb in self.failing:
            return 1
        if verb == "undo" and self.heals:
            self.ratio = GOOD
        return 0

    def ticks(self, n):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for _ in range(n):
                self.healer.tick()
                self.now += 5
        self.output = out.getvalue()
        return [json.loads(x) for x in self.output.splitlines() if x.startswith("{")]

    def test_rolls_back_after_three_breaches_and_marks_the_bad_one(self):
        self.ratio = BAD
        self.assertEqual(self.ticks(2), [])
        [event] = self.ticks(1)
        self.assertEqual((event["event"], event["mttr_seconds"], event["signal_confirmed"]),
                         ("rollback_complete", 10.0, True))
        self.assertIn("--to-revision=1", self.commands[0])
        self.assertIn("rs/bad", self.commands[1])

    def assert_failed(self, reason):
        self.ratio = BAD
        [event] = self.ticks(3)
        self.assertEqual(event["event"], "rollback_failed")
        self.assertIn(reason, event["reason"])
        self.assertNotIn("mttr_seconds", event)
        self.assertNotIn("RECOVERED", self.output)

    def test_no_earlier_revision_is_a_failure(self):
        self.sets = [rs("bad", 2)]
        self.assert_failed("no earlier good revision")
        self.assertEqual(self.commands, [])

    def test_failed_undo_is_a_failure(self):
        self.failing = ("undo",)
        self.assert_failed("undo failed")

    def test_pods_that_never_get_healthy_are_a_failure(self):
        self.failing = ("status",)
        self.assert_failed("did not become healthy")

    def test_unreadable_history_is_a_failure(self):
        with mock.patch("healer.kubectl_json", side_effect=OSError("no kubectl")):
            self.assert_failed("no kubectl")

    def test_still_failing_after_rollback_is_not_confirmed(self):
        self.heals = False
        self.ratio = BAD
        [event] = self.ticks(3)
        self.assertFalse(event["signal_confirmed"])

    def test_dry_run_changes_nothing(self):
        self.healer.a.dry_run = True
        self.ratio = BAD
        [event] = self.ticks(3)
        self.assertEqual((event["event"], self.commands), ("rollback_dry_run", []))

    def test_cooldown_blocks_a_second_rollback(self):
        self.ratio = BAD
        self.ticks(3)
        self.ratio = BAD
        self.assertEqual(self.ticks(11), [])

    def assert_resets_breaches(self, attr, value):
        self.ratio = BAD
        self.ticks(2)
        before = getattr(self, attr)
        setattr(self, attr, value)
        self.ticks(1)
        setattr(self, attr, before)
        self.assertEqual(self.ticks(2), [])

    def test_no_5xx_at_all_resets(self):
        self.assert_resets_breaches("ratio", None)  # Prometheus returns no series

    def test_idle_app_resets(self):
        self.assert_resets_breaches("rps", None)

    def test_prometheus_outage_resets(self):
        self.assert_resets_breaches("ratio", healer.PromError("down"))


if __name__ == "__main__":
    unittest.main()
