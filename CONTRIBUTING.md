# Contributing

Thank you for helping. Small pull requests are the easiest to review. Issues marked
[good first issue](https://github.com/Aadi071/selfhealing-cicd/labels/good%20first%20issue)
are a good place to start. Leave a comment on the one you take, so two people don't
do the same work.

## Set up

You need Docker, [kind](https://kind.sigs.k8s.io/) and kubectl. Ports 80 and 443
have to be free.

```sh
./quickstart.sh                # Windows: .\quickstart.ps1
./scripts/measure-mttr.sh      # Windows: .\scripts\measure-mttr.ps1
./teardown.sh                  # Windows: .\teardown.ps1
```

The second command breaks a release and times the rollback. If it ends with an
`MTTR over 1 run(s)` line, your setup works.

## Test a change

Controller tests need only Python, no cluster:

```sh
python -m unittest discover -s controller
```

To try a changed controller on the cluster:

```sh
docker build -t healer:dev controller
kind load docker-image healer:dev --name selfheal
kubectl -n selfhealing rollout restart deploy/healer
```

A bug fix needs a test that fails without it. If you change a script that has both a
`.sh` and a `.ps1` version, change both, and say in the pull request which one you
could run.

## The rules of the controller

- **Never claim a recovery that did not happen.** A failed rollback is reported as
  failed, with the reason.
- **No signal means no action.** If Prometheus is down or the app has no traffic, do
  nothing.
- **Smallest permissions that work.** A new Kubernetes permission needs a reason in
  `k8s/controller/rbac.yaml`.
- **Python standard library only**, so the image stays small.

[controller/README.md](controller/README.md) explains how it decides.
