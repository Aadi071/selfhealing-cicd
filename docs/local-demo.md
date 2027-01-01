# Local self-healing demo (kind)

Goal: watch a green deploy go bad in "production", get rolled back automatically,
and read a **measured MTTR**.

```powershell
.\quickstart.ps1                            # cluster, monitoring, canary, healer
.\scripts\measure-mttr.ps1                 # one run
.\scripts\measure-mttr.ps1 -Iterations 5   # five runs + average
```

On macOS / Linux: `./quickstart.sh` and `./scripts/measure-mttr.sh 5`.

## What you should see

- The script ships a new version, waits until it is green, and sends it traffic.
- It breaks every pod at runtime (`/fault/on`).
- The healer's log (`kubectl -n selfhealing logs deploy/healer -f`) shows
  `breach 1/3 -> 2/3 -> 3/3`, `BREACH SUSTAINED`, the rollback, then `RECOVERED`.
- The script prints how long users saw errors.
- Optional: Grafana (`kubectl -n monitoring port-forward svc/grafana 3000:3000`,
  browse localhost:3000 -> "Canary Health & Deploys") shows the spike and recovery.

Between runs the script waits out the healer's 60s cooldown, so five runs take
about ten minutes.

## If it doesn't heal

- **"The app was not healthy before the fault":** the ingress isn't answering on
  port 80. Check `kubectl -n ingress-nginx get pods`, and that nothing else uses it.
- **`rollback_failed`, "no earlier good revision":** the healer has nothing to go
  back to. This is right for a first deploy that is broken.
- **The healer logs `prometheus query failed`:** Prometheus is still starting.
  Check `kubectl -n monitoring get pods`.

## Working on the controller itself

Run it from source against a port-forwarded Prometheus. Stop the in-cluster one
first, so the two don't both roll back:

```powershell
kubectl -n selfhealing scale deploy/healer --replicas=0
kubectl -n monitoring port-forward svc/prometheus 9090:9090   # its own terminal
python controller\healer.py --prom-url http://localhost:9090
```

## Tear down

`.\teardown.ps1` or `./teardown.sh` deletes the whole cluster.
