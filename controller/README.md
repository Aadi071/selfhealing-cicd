# controller — the self-healing rollback watchdog

This is the differentiator of the whole project.

The pipeline (P2) rolls back a deploy that **fails its smoke test** — a
deploy-time safety net. This controller is different in kind: it watches the
**live production error rate** and rolls back a deploy that already passed smoke,
went green, and *then* started failing under real traffic. The rollback trigger
is a production signal, not pipeline state.

That distinction is the interview story. Most CI/CD portfolio projects stop at
"pipeline rolls back on a failed test." Very few close the loop from production
telemetry back to an automatic rollback.

## How it decides

Every few seconds it asks Prometheus for the 5xx ratio of the release that is
deployed now, and ignores it when there's no real traffic. Errors from pods of older
releases don't count, and a new release starts with a clean count. If the ratio stays
above the threshold for N **consecutive** checks (debounce, so one blip doesn't
trigger it), it runs `kubectl rollout undo`, waits for the replacement to become
healthy, reports MTTR, then checks that live traffic agrees (`signal_confirmed`).

It goes back to the newest revision that was not itself rolled back. Each
ReplicaSet it moves away from gets a `selfhealing-cicd/rolled-back-at` annotation,
because a plain `rollout undo` right after a rollback returns to the bad release.

It only rolls back a release that first shipped within the last hour (`--max-age`). An
older one worked for that long, so the cause is probably elsewhere, such as a broken
dependency. The healer then logs `NOT ROLLING BACK` once and changes nothing. Going back
to an old version does not make it new again, so an outage can't push the app back past
the first version that is older than that. If you shipped several versions within the
hour, a long outage can still go back through them one after another.

A new version gets its pods one at a time, 45s apart (`minReadySeconds` in
`k8s/base/deployment.yaml`). The healer judges it from the first pod on, so it can stop a
bad version while most users are still on the old one. Right after the undo it sets that
wait to 0, so that going back is fast, and restores it when the rollback ends.

If there is no such revision, or `kubectl` fails, or the pods never get healthy, it
logs `ROLLBACK FAILED` with the reason and reports no MTTR.

```
       deploy goes green ──► runtime degradation ──► error ratio breaches
                                                            │
                                   N consecutive breaches ──┘
                                                            ▼
                                              kubectl rollout undo
                                                            ▼
                                    wait for healthy signal ──► report MTTR
```

Key config (flags or env): `--threshold` (default 20%), `--window` (30s),
`--breaches` (3 consecutive), `--interval` (5s), `--cooldown` (60s after a
rollback), `--max-age` (3600s, 0 = no limit), `--min-rps` (ignore idle).

## Run it in the dev loop (local, now)

With the canary + observability up and Prometheus port-forwarded on :9090:

```powershell
python controller\healer.py --prom-url http://localhost:9090 --threshold 0.2
```

Then prove it heals a green deploy that goes bad, and time it:

```powershell
.\scripts\measure-mttr.ps1 -Iterations 5
```

(That script reads the in-cluster healer, which the quickstart installs.)

## Tests

```sh
python -m unittest discover -s controller
```

## In-cluster (prod, P5)

`k8s/controller/` runs one healer for all apps, in its own `selfhealing` namespace. It
can only touch a namespace that grants it access — there it can undo a rollout, and
nothing else (least privilege, and a nice security talking point). The quickstart
builds the image locally; CI does not build it yet.

### Add an app

The app needs the pod labels and Prometheus annotations of `k8s/base/`, and has to
count its requests in `http_requests_total` with a `status` label.

1. Copy `k8s/controller/apps/canary.yaml`, change its namespace, and list the new file
   in `k8s/controller/kustomization.yaml`.
2. Add `namespace/deployment` to `APPS` in `k8s/controller/deployment.yaml`, separated
   by a comma.
3. Apply `k8s/controller/` the way your cluster does it (locally: `./quickstart.sh`).

Each app gets its own loop, breach count and cooldown, so a slow rollback of one does
not hold up another. Every log line starts with the app it is about. To watch a single
app from your own machine, `--namespace` and `--deployment` still work.

## Design notes / honest limits

- One healer watches every app, so while it is down no app is protected.
- If something that several apps share breaks, such as a database, every one of them
  that shipped within `--max-age` is rolled back, which won't help.
- All apps share the same settings, such as the error threshold.
- Changing `APPS` restarts the healer. A rollback that already started is finished
  first (for at most 150s); breach counts and cooldowns start again.
- `rollout undo` reverts to the previous ReplicaSet, so there must be a prior
  good revision. If a *first* deploy is bad, the pipeline smoke test (P2) is the
  net that catches it — the two layers are complementary by design.
- It tells releases apart by the `pod-template-hash` label, which Kubernetes puts on
  every pod. Prometheus has to copy it to the metrics as `pod_template_hash`
  (`labelmap` in `k8s/observability/files/prometheus.yml`). Without it the healer sees
  no traffic and does nothing.
- Canary stages stop only when the healer sees errors. If the healer or Prometheus is
  down, or the app has almost no traffic, a bad version still reaches everyone.
- For a minute after a rollback (`COOLDOWN`) the healer judges nothing. A second bad
  version shipped in that minute gets further: about 2 in 3 requests in our test.
- If the healer crashes or loses its node during a rollback, the canary wait
  can stay at 0 until the next `kubectl apply`.
- Age is only a hint. A bug that takes longer than `--max-age` to show, such as a slow
  memory leak, is reported but not rolled back. A dependency that breaks right after a
  deploy still causes a rollback, which won't help.
- The controller reacts to symptoms (error rate), not root cause. That's correct
  for a safety mechanism: restore service first, diagnose after.
