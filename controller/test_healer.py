"""Run with: python -m unittest discover -s controller"""
import contextlib
import io
import json
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import healer

GOOD, BAD = 0.0, 0.9


def rs(name, revision, rolled_back=False, owner="uid-1", age=60):
    created = datetime.now(timezone.utc) - timedelta(seconds=age)
    notes = {healer.REVISION: str(revision)}
    if rolled_back:
        notes[healer.ROLLED_BACK] = "2026-01-01T00:00:00Z"
    return {"kind": "ReplicaSet",
            "metadata": {"name": name, "annotations": notes,
                         "creationTimestamp": f"{created:%Y-%m-%dT%H:%M:%SZ}",
                         "labels": {"pod-template-hash": f"hash-{name}"},
                         "ownerReferences": [{"uid": owner}]}}


def deployment(revision, wait=0):
    return {"kind": "Deployment", "spec": {"minReadySeconds": wait},
            "metadata": {"name": "app", "uid": "uid-1",
                         "annotations": {healer.REVISION: str(revision)}}}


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


class CurrentRelease(unittest.TestCase):
    def test_is_the_hash_of_the_newest_revision(self):
        release, created = healer.current_release(deployment(2), [rs("a", 1), rs("b", 2, age=0)])
        self.assertEqual(release, "hash-b")
        self.assertLess(datetime.now(timezone.utc) - created, timedelta(seconds=30))

    def test_no_replicaset_yet(self):
        self.assertEqual(healer.current_release(deployment(2), [rs("a", 1)]), (None, None))


class Loop(unittest.TestCase):
    """Drives tick() with a fake clock, a fake Prometheus and a fake kubectl."""

    def setUp(self):
        self.now = 1000.0
        self.rps, self.ratio = 5.0, GOOD
        self.sets = [rs("good", 1), rs("bad", 2)]
        self.wait = 0              # minReadySeconds of the Deployment
        self.current = 2           # revision the Deployment points at
        self.failing_release = "bad"  # whose pods self.ratio describes; others are fine
        self.failing = ()          # kubectl verbs that exit non-zero
        self.heals = True          # does a rollback bring the error ratio down?
        self.commands = []
        self.healer = healer.Healer(types.SimpleNamespace(
            namespace="ns", deployment="app", window="30s", prom_url="http://prom",
            threshold=0.2, breaches=3, interval=5, cooldown=60, max_age=3600, min_rps=0.2, dry_run=False))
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
        if "5.." not in expr:
            return self.rps
        # Without a release in the query, Prometheus would mix in the failing pods.
        mine = f'pod_template_hash="hash-{self.failing_release}"' in expr
        return self.ratio if mine or "pod_template_hash" not in expr else GOOD

    def get(self, _ns, _what):
        return {"items": [deployment(self.current, self.wait), *self.sets]}

    def run_cmd(self, cmd):
        verb = cmd[4] if cmd[3] == "rollout" else cmd[3]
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

    def steps(self):
        return [json.loads(c[-1])["spec"]["minReadySeconds"] if c[3] == "patch"
                else c[4] if c[3] == "rollout" else c[3] for c in self.commands]

    def test_canary_wait_is_off_during_the_rollback_only(self):
        self.wait, self.ratio = 45, BAD
        self.ticks(3)
        self.assertEqual(self.steps(), ["undo", 0, "annotate", "status", 45])

    def test_canary_wait_comes_back_after_a_failed_rollback(self):
        self.wait, self.failing = 45, ("status",)
        self.assert_failed("did not become healthy")
        self.assertEqual(self.steps()[-1], 45)

    def test_a_failed_undo_leaves_the_canary_wait_alone(self):
        self.wait, self.failing = 45, ("undo",)
        self.assert_failed("undo failed")
        self.assertEqual(self.steps(), ["undo"])

    def test_a_failed_patch_does_not_stop_the_rollback(self):
        self.wait, self.failing, self.ratio = 45, ("patch",), BAD
        [event] = self.ticks(3)
        self.assertEqual(event["event"], "rollback_complete")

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
        # Readable for the three checks, then gone when it is time to roll back.
        answers = [self.get("ns", "deploy,rs")] * 3 + [OSError("no kubectl")]
        with mock.patch("healer.kubectl_json", side_effect=answers):
            self.assert_failed("no kubectl")

    def ship(self, name):
        self.current += 1
        self.sets.append(rs(name, self.current))

    def test_a_fix_is_not_blamed_for_the_old_pods(self):
        self.ratio = BAD
        self.ticks(2)
        self.ship("fix")
        self.assertEqual(self.ticks(6), [])
        self.assertEqual(self.commands, [])

    def test_a_new_release_starts_its_own_count(self):
        self.ratio = BAD
        self.ticks(2)
        self.ship("worse")
        self.failing_release = "worse"
        self.assertEqual(self.ticks(2), [])
        [event] = self.ticks(1)
        self.assertEqual(event["detection_seconds"], 10.0)

    def test_an_old_release_is_reported_once_and_left_alone(self):
        self.sets = [rs("good", 1), rs("bad", 2, age=7200)]
        self.ratio = BAD
        [event] = self.ticks(30)
        self.assertEqual((event["event"], self.commands), ("rollback_skipped", []))
        self.assertIn("120 minutes old", event["reason"])
        self.ratio = GOOD
        self.ticks(1)
        self.ratio = BAD
        self.assertEqual(len(self.ticks(3)), 1)  # a new incident is reported again

    def test_a_new_release_after_a_skip_is_still_rolled_back(self):
        self.sets = [rs("good", 1), rs("bad", 2, age=7200)]
        self.ratio = BAD
        self.ticks(3)
        self.ship("worse")
        self.failing_release = "worse"
        [event] = self.ticks(3)
        self.assertEqual(event["event"], "rollback_complete")

    def test_zero_means_no_age_limit(self):
        self.healer.a.max_age = 0
        self.sets = [rs("good", 1), rs("bad", 2, age=7200)]
        self.ratio = BAD
        [event] = self.ticks(3)
        self.assertEqual(event["event"], "rollback_complete")

    def test_unknown_release_means_no_action(self):
        self.ratio = BAD
        with mock.patch("healer.kubectl_json", side_effect=OSError("api down")):
            self.assertEqual(self.ticks(5), [])
        self.assertEqual(self.commands, [])
        self.assertIn("api down", self.output)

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

    def test_a_slow_check_does_not_delay_the_next_one(self):
        def slow_tick():
            self.now += 2
        self.healer.tick = slow_tick
        with mock.patch("healer.time.sleep", side_effect=KeyboardInterrupt) as sleep, \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            self.healer.run_forever()
        sleep.assert_called_once_with(3)

    def test_missing_deployment_means_no_action(self):
        self.ratio = BAD
        self.healer.a.deployment = "typo"
        self.assertEqual(self.ticks(5), [])
        self.assertIn("no Deployment typo", self.output)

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
