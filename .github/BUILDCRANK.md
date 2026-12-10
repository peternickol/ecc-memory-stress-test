# CI compute and recovery

Trusted pushes to `master` use the repository's dedicated `buildcrank-ecc-checks-01`
runner on BuildCrank. Heavy commands share the host's `buildcrank-job` lock and
reuse its local tool and package caches. The workflow retains its existing
checks and result gates; moving compute does not remove test suites.

The complete local suite and GitHub-hosted recovery were verified before enabling
`BUILDCRANK_ENABLED=true`. Hosted recovery was exercised while the entire
BuildCrank server was unavailable to workflows. Recovery uses the same
repository-owned commands and does not require BuildCrank to be online.

- [Complete local acceptance](https://github.com/peternickol/ecc-memory-stress-test/actions/runs/48459506801)
- [Independent hosted recovery](https://github.com/peternickol/ecc-memory-stress-test/actions/runs/48463085144)

To select independent hosted recovery:

```sh
gh workflow run verify.yml --repo peternickol/ecc-memory-stress-test --ref master -f compute=hosted
```

Manual dispatch defaults to local compute. There is no automatic failover; a
queued local run does not prevent a separate hosted recovery dispatch. Set
`BUILDCRANK_ENABLED=false` to restore automatic hosted routing where automatic
triggers are configured. Untrusted pull requests and uncommissioned refs stay hosted.
Owner-authored same-repository PRs into the commissioned branch use BuildCrank
when enabled; both original and rerun actors must be `peternickol`.
Do not approve an external fork workflow that redirects untrusted code locally.

Full builds run on the configured changes or explicit dispatch, not a recurring
full-build schedule. Any separate dependency audit checks locked dependencies
without rebuilding the application. CI does not update or reboot BuildCrank.
