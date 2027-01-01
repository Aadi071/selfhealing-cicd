# Self-Healing CI/CD Platform

A CI/CD **platform** — not a pipeline for one app.
It deploys apps to Kubernetes, smoke-tests them, and **rolls back automatically when
production error rate breaches a threshold** — rollback triggered by a live signal
*after* the pipeline has already gone green.

**Stack:** Kubernetes (kind locally) · GitHub Actions · GHCR · Prometheus + Grafana ·
a custom rollback controller.

**Status:** the whole loop runs on a local cluster. The public k3s box and the
first two real apps on the platform are still to come (P5 and P6 below).

---

## Run it yourself

### Zero install — in your browser

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/aadi071/selfhealing-cicd)

Click the badge → wait for the Codespace to build → in the terminal run
`./quickstart.sh`. The whole platform comes up in a free browser VM (Docker, kind,
and kubectl are preinstalled). No account beyond GitHub, nothing on your machine.

### On your PC — one command

You need only **Docker**, **[kind](https://kind.sigs.k8s.io/)**, and **kubectl**.
The script builds everything and stands up the whole platform (monitoring + the
canary + the self-healing controller) on a local cluster.

```bash
# macOS / Linux
./quickstart.sh
```
```powershell
# Windows
.\quickstart.ps1
```

Then watch a green deploy heal itself:

```bash
./scripts/measure-mttr.sh        # Windows: .\scripts\measure-mttr.ps1
```

It ships a new version, waits until it is green, sends it traffic, breaks it, and
times how long users see errors. To follow the controller's side of it:
`kubectl -n selfhealing logs deploy/healer -f`.

A version that is broken from the start is stopped while most users are still on the old
one:

```bash
./scripts/test-canary.sh         # Windows: .\scripts\test-canary.ps1
```

Tear it all down with `./teardown.sh` (or `.\teardown.ps1`). Nothing persists
outside the kind cluster.

---

## Repo layout

| Path | What lives here |
|------|-----------------|
| `canary/` | Deliberately breakable test app (`/health`, `/metrics`, fault switch). The rig the platform is built and proven against. |
| `k8s/base/` | The manifest **contract**: Deployment, Service, Ingress, probes, `maxUnavailable: 0`. The shape every app conforms to. |
| `k8s/observability/` | Standalone Prometheus + Grafana (resource-limited), dashboard, deploy annotations. |
| `.github/workflows/` | Reusable deploy pipeline: build → GHCR → apply → rollout status. |
| `controller/` | ★ Self-healing controller — watches every app through Prometheus, rolls back on breach. |
| `scripts/` | Smoke test, canary test, and the MTTR stopwatch: green → broken → rolled back → healthy. |
| `docs/` | Setup guides for the local demo and the public box. |

---

## Build order (see the tracker task list)

- [x] **P0** — canary + manifest contract + local kind cluster & GitHub repo
- [x] **P1** — build pipeline: multi-arch image to GHCR
- [x] **P2** — smoke tests + pipeline rollback (written; runs in CI once P5 gives it a cluster)
- [x] **P3** — Prometheus + Grafana
- [x] **P4** — ★ self-healing controller + MTTR measurement
- [ ] **P5** — move onto a public k3s box
- [ ] **P6** — onboard two real apps as tenants
- [ ] **P7** — demo video

## The one number that matters

**Users see errors for 34 seconds on average** (5 runs, 29 to 40s) when a release
goes bad after it was already green. Nobody touches anything.

Measured on 2027-01-01 on a local kind cluster, from the first failed request to the
last one, with every pod of the new release broken at once. The healer checks every
5s and wants 3 bad checks in a row before it acts. Measure it yourself with
`./scripts/measure-mttr.sh 5`.

## Contributing

Ideas and fixes are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
