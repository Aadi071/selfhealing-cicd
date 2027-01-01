#!/usr/bin/env python3
"""
Self-healing controller — the differentiator of this project.

The pipeline (P2) rolls back a deploy that FAILS ITS SMOKE TEST — a deploy-time
safety net. This controller is different: it watches the LIVE production error
rate from Prometheus and rolls back a deploy that already went green and then
started failing under real traffic. Rollback is triggered by a production signal,
not by pipeline state.

Loop:
  1. Query Prometheus for the 5xx ratio of the release that is deployed now (and
     its request rate, to ignore idle). Pods of older releases don't count.
  2. If the ratio stays above the threshold for N consecutive checks, the deploy
     is judged bad.
  3. `kubectl rollout undo` -> revert to the newest revision that was not itself
     rolled back, wait for it to become healthy, and report MTTR (time from first
     breach to healthy again). If there is no such revision, or kubectl fails,
     say so and report `rollback_failed` instead.
     A release older than --max-age is left alone: it worked for that long, so
     the cause is probably elsewhere. That is reported as `rollback_skipped`.
  4. Cool down so the now-healthy previous version isn't immediately re-judged.

One healer can watch many apps (--apps). Each app gets its own thread with its own
loop, because a rollback blocks for minutes and must not leave the others unwatched.

Pure stdlib + kubectl. Runs locally against a port-forwarded Prometheus during
the dev loop, or in-cluster (see k8s/controller/) in prod.
"""
import argparse
import copy
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone


OUTPUT = threading.Lock()
# Set when the healer has to stop. A rollback that already started is finished first.
STOP = threading.Event()


def emit(line: str) -> None:
    with OUTPUT:  # two apps must not write into the same line
        print(line, flush=True)


def log(msg: str) -> None:
    """Each app's thread is named after the app, so every line says whose it is."""
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    thread = threading.current_thread()
    app = "" if thread is threading.main_thread() else f"{thread.name}: "
    emit(f"[{ts}] {app}{msg}")


REVISION = "deployment.kubernetes.io/revision"
# Put on a ReplicaSet we rolled away from, so a later rollback never returns to
# it. It lives in the cluster, so it survives a restart of this controller.
ROLLED_BACK = "selfhealing-cicd/rolled-back-at"


class NoSignal(Exception):
    """The current release can't be judged right now, so don't act."""


class PromError(NoSignal):
    """Prometheus could not answer. Different from "it answered: no data"."""


def prom_query(prom_url: str, expr: str):
    """Return the scalar value of an instant query, or None if no data."""
    url = prom_url.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            data = json.load(r)
    except Exception as e:
        raise PromError(e) from e
    if data.get("status") != "success":
        raise PromError(data.get("error", "query was not successful"))
    result = data["data"]["result"]
    if not result:
        return None
    try:
        return float(result[0]["value"][1])
    except (KeyError, IndexError, ValueError):
        return None


def run(cmd: list) -> int:
    log("  $ " + " ".join(cmd))
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True) as p:
        for line in p.stdout:
            log("    " + line.rstrip())
    return p.returncode


def kubectl_json(namespace: str, *args) -> dict:
    out = subprocess.run(["kubectl", "-n", namespace, "get", *args, "-o", "json"],
                         check=True, capture_output=True, text=True, timeout=30)
    return json.loads(out.stdout)


def pick_revision(deployment: dict, replicasets: list):
    """Return (current ReplicaSet name, revision to go back to). Either is None
    if there isn't one. Skips ReplicaSets an earlier rollback moved away from:
    a plain `rollout undo` would go straight back to them."""
    uid = deployment["metadata"]["uid"]
    current_rev = int(deployment["metadata"]["annotations"][REVISION])
    current, best = None, None
    for rs in replicasets:
        meta = rs["metadata"]
        notes = meta.get("annotations", {})
        if REVISION not in notes or not any(
                o.get("uid") == uid for o in meta.get("ownerReferences", [])):
            continue
        rev = int(notes[REVISION])
        if rev == current_rev:
            current = meta["name"]
        elif rev < current_rev and ROLLED_BACK not in notes:
            best = max(best or 0, rev)
    return current, best


def current_release(deployment: dict, replicasets: list):
    """Return (pod-template-hash, creation time) of the release the Deployment
    points at now, or (None, None). Kubernetes puts the hash on every pod, and
    Prometheus copies pod labels. The time is when this version first shipped:
    going back to an old version does not make it new again."""
    name, _ = pick_revision(deployment, replicasets)
    for rs in replicasets:
        if rs["metadata"]["name"] == name:
            meta = rs["metadata"]
            created = datetime.strptime(meta["creationTimestamp"], "%Y-%m-%dT%H:%M:%SZ")
            return (meta.get("labels", {}).get("pod-template-hash"),
                    created.replace(tzinfo=timezone.utc))
    return None, None


class Healer:
    def __init__(self, a):
        self.a = a
        self.release = None  # the release the breaches below belong to
        self.shipped_at = None
        self.breaches = 0
        self.first_breach_at = None
        self.cooldown_until = 0.0

    def rollback(self):
        a = self.a
        detect_at = time.monotonic()
        detection_s = detect_at - self.first_breach_at
        log(f"BREACH SUSTAINED ({self.breaches} checks). Rolling back "
            f"{a.namespace}/{a.deployment}. (detection took {detection_s:.1f}s)")
        failure = self._undo()
        mttr = time.monotonic() - self.first_breach_at
        event = {
            "event": "rollback_failed" if failure else "rollback_complete",
            "namespace": a.namespace, "deployment": a.deployment,
            "detection_seconds": round(detection_s, 1),
        }
        if a.dry_run:
            event["event"] = "rollback_dry_run"
        elif failure:
            event["reason"] = failure
            log(f"ROLLBACK FAILED: {failure}. The app is still broken and needs a person.")
        else:
            event["mttr_seconds"] = round(mttr, 1)
            event["signal_confirmed"] = self._confirm_recovered()
            log(f"RECOVERED. MTTR (first breach -> healthy pods) = {mttr:.1f}s")
        emit(json.dumps(event))
        self._reset()
        self.cooldown_until = time.monotonic() + a.cooldown

    def _age(self):
        return (datetime.now(timezone.utc) - self.shipped_at).total_seconds()

    def skip(self):
        a = self.a
        reason = (f"this release is {self._age() / 60:.0f} minutes old "
                  f"(limit {a.max_age / 60:.0f}), so it is probably not the cause")
        log(f"NOT ROLLING BACK: {reason}. The app is failing and needs a person.")
        emit(json.dumps({"event": "rollback_skipped", "namespace": a.namespace,
                         "deployment": a.deployment, "reason": reason}))

    def _undo(self):
        """Roll back and wait for healthy pods. Returns None, or why it failed."""
        a = self.a
        try:
            deployment, replicasets = self._rollout()
            bad, revision = pick_revision(deployment, replicasets)
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
            return f"could not read the rollout history: {getattr(e, 'stderr', None) or e}".strip()
        if revision is None:
            return "no earlier good revision to go back to"
        undo = ["kubectl", "-n", a.namespace, "rollout", "undo",
                f"deploy/{a.deployment}", f"--to-revision={revision}"]
        if a.dry_run:
            log("  [dry-run] would run: " + " ".join(undo))
            return None
        if run(undo) != 0:
            return "kubectl rollout undo failed"
        # A canary wait is for new versions. Going back to a good one must not wait.
        # Only after the undo: before it, this would speed up the bad release.
        wait = deployment.get("spec", {}).get("minReadySeconds", 0)
        if not wait:
            return self._finish_undo(bad, revision)
        self._set_wait(0)
        try:
            return self._finish_undo(bad, revision)
        finally:
            self._set_wait(wait)

    def _set_wait(self, seconds):
        patch = json.dumps({"spec": {"minReadySeconds": seconds}})
        if run(["kubectl", "-n", self.a.namespace, "patch", f"deploy/{self.a.deployment}",
                "--type=merge", "-p", patch]) != 0:
            log(f"WARN could not set minReadySeconds to {seconds}")

    def _finish_undo(self, bad, revision):
        a = self.a
        if bad and run(["kubectl", "-n", a.namespace, "annotate", f"rs/{bad}", "--overwrite",
                        f"{ROLLED_BACK}={datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"]) != 0:
            log(f"WARN could not mark rs/{bad} as rolled back; a later rollback may return to it")
        # rollout status BLOCKS until the reverted (good) pods are Ready — so
        # this returning is the moment service is restored. That makes MTTR
        # deterministic and independent of whether external load is still up.
        if run(["kubectl", "-n", a.namespace, "rollout", "status",
                f"deploy/{a.deployment}", "--timeout=120s"]) != 0:
            return f"revision {revision} did not become healthy in time"
        return None

    def _rollout(self):
        """Return (Deployment, ReplicaSets). One call, because this runs every check
        and starting kubectl takes about half a second."""
        items = kubectl_json(self.a.namespace, "deploy,rs")["items"]
        for item in items:
            if item["kind"] == "Deployment" and item["metadata"]["name"] == self.a.deployment:
                return item, [i for i in items if i["kind"] == "ReplicaSet"]
        raise ValueError(f"there is no Deployment {self.a.deployment}")

    def _reset(self):
        self.breaches = 0
        self.first_breach_at = None

    def _signal(self):
        """Return (release, request rate, 5xx ratio) of the current release only.
        A 5xx query with no data while there is traffic means nothing is failing,
        so it counts as 0."""
        a = self.a
        try:
            release, self.shipped_at = current_release(*self._rollout())
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
            raise NoSignal("could not read the current release: "
                           f"{getattr(e, 'stderr', None) or e}".strip()) from e
        if not release:
            raise NoSignal("the Deployment has no current ReplicaSet yet")
        app = f'namespace="{a.namespace}",pod_template_hash="{release}"'
        errors = f'sum(rate(http_requests_total{{{app},status=~"5.."}}[{a.window}]))'
        total = f'sum(rate(http_requests_total{{{app}}}[{a.window}]))'
        rps = prom_query(a.prom_url, total) or 0.0
        ratio = prom_query(a.prom_url, f"{errors} / clamp_min({total}, 0.001)") or 0.0
        return release, rps, ratio

    def _confirm_recovered(self, timeout=60):
        """Did live traffic go back under the threshold? Does not affect MTTR.
        Without traffic, or without Prometheus, there is nothing to confirm with."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                _, rps, ratio = self._signal()
                if rps >= self.a.min_rps and ratio <= self.a.threshold:
                    return True
            except NoSignal:
                pass
            if STOP.wait(self.a.interval):
                break
        log("note: pods are healthy, but live traffic did not confirm the recovery")
        return False

    def tick(self):
        a = self.a
        if time.monotonic() < self.cooldown_until:
            return
        try:
            release, req_rate, ratio = self._signal()
        except PromError as e:
            log(f"WARN prometheus query failed: {e}")
            self._reset()  # no signal — don't act on it
            return
        except NoSignal as e:
            log(f"WARN {e}")
            self._reset()
            return
        if release != self.release:
            if self.breaches:
                log("a different release is live now — starting its count from zero")
            self._reset()
            self.release = release
        if req_rate < a.min_rps:
            # No meaningful traffic — a ratio computed on noise is not a signal.
            self._reset()
            return
        if ratio > a.threshold:
            if self.breaches >= a.breaches:
                return  # skipped and reported; wait for it to recover or be replaced
            if self.breaches == 0:
                self.first_breach_at = time.monotonic()
            self.breaches += 1
            log(f"error ratio {ratio:.1%} > {a.threshold:.0%} "
                f"(breach {self.breaches}/{a.breaches}, rps={req_rate:.1f})")
            if self.breaches >= a.breaches:
                if a.max_age and self._age() > a.max_age:
                    self.skip()
                else:
                    self.rollback()
        else:
            if self.breaches:
                log(f"error ratio {ratio:.1%} back under threshold — resetting")
            self._reset()

    def run_forever(self):
        a = self.a
        log(f"self-healer watching {a.namespace}/{a.deployment} via {a.prom_url}")
        log(f"threshold={a.threshold:.0%} window={a.window} "
            f"need {a.breaches} consecutive breaches, interval={a.interval}s"
            + (" [DRY-RUN]" if a.dry_run else ""))
        while not STOP.is_set():
            started = time.monotonic()
            try:
                self.tick()
            except Exception as e:
                log(f"ERROR in loop: {e}")
            # The check itself takes time; without this it would slow detection.
            STOP.wait(max(0.0, a.interval - (time.monotonic() - started)))


def env(k, d):
    return os.environ.get(k, d)


def parse_apps(text: str) -> list:
    """"ns/deployment,ns/deployment" -> [(ns, deployment), ...]"""
    apps = []
    for item in re.split(r"[,\s]+", text.strip(", \t\r\n")):
        namespace, slash, deployment = item.partition("/")
        if not (namespace and slash and deployment) or "/" in deployment:
            raise ValueError(f"'{item}' is not namespace/deployment")
        if (namespace, deployment) in apps:
            raise ValueError(f"{item} is listed twice, and both would roll it back")
        apps.append((namespace, deployment))
    return apps


def watch(a, apps: list) -> int:
    """Run one loop per app until we are told to stop."""
    threads = []
    for namespace, deployment in apps:
        mine = copy.copy(a)
        mine.namespace, mine.deployment = namespace, deployment
        threads.append(threading.Thread(target=Healer(mine).run_forever, daemon=True,
                                        name=f"{namespace}/{deployment}"))
    try:
        for t in threads:
            t.start()
        while all(t.is_alive() for t in threads):
            time.sleep(1)
        log("ERROR: an app is no longer watched, so stop and let Kubernetes restart us")
        code = 1
    except (KeyboardInterrupt, SystemExit):
        log("stopping; a rollback that already started is finished first")
        code = 0
    STOP.set()
    for t in threads:
        t.join()
    return code


def main(argv=None):
    p = argparse.ArgumentParser(description="Self-healing rollback controller")
    p.add_argument("--prom-url", default=env("PROM_URL", "http://localhost:9090"))
    p.add_argument("--apps", default=env("APPS", ""),
                   help="apps to watch, as namespace/deployment,namespace/deployment "
                        "(replaces --namespace and --deployment)")
    p.add_argument("--namespace", default=env("NAMESPACE", "canary"))
    p.add_argument("--deployment", default=env("DEPLOYMENT", "canary-app"))
    p.add_argument("--threshold", type=float, default=float(env("THRESHOLD", "0.20")),
                   help="5xx ratio that counts as a breach (0..1)")
    p.add_argument("--window", default=env("WINDOW", "30s"), help="rate() window")
    p.add_argument("--interval", type=float, default=float(env("INTERVAL", "5")),
                   help="seconds between checks")
    p.add_argument("--breaches", type=int, default=int(env("BREACHES", "3")),
                   help="consecutive breaching checks before rollback")
    p.add_argument("--cooldown", type=float, default=float(env("COOLDOWN", "60")),
                   help="seconds to wait after a rollback before judging again")
    p.add_argument("--max-age", type=float, default=float(env("MAX_AGE", "3600")),
                   help="only roll back releases that first shipped at most this many "
                        "seconds ago (0 = no limit)")
    p.add_argument("--min-rps", type=float, default=float(env("MIN_RPS", "0.2")),
                   help="ignore error ratio below this request rate (idle app)")
    p.add_argument("--dry-run", action="store_true", default=env("DRY_RUN", "") == "true")
    a = p.parse_args(argv)
    try:
        apps = parse_apps(a.apps) if a.apps.strip() else [(a.namespace, a.deployment)]
    except ValueError as e:
        p.error(f"--apps: {e}")
    # As PID 1 in a container, SIGTERM is ignored unless handled.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    return watch(a, apps)


if __name__ == "__main__":
    sys.exit(main())
