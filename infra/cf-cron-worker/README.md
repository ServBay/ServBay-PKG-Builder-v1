# ServBay Daily Package Update Cloudflare Worker Dispatcher

Triggers daily package update workflows in `ServBay/ServBay-PKG-Builder-v1` via GitHub `workflow_dispatch` REST API using Cloudflare Cron Triggers, bypassing GitHub Actions `on: schedule` organization throttling.

## Schedule (UTC)

| Cron (UTC) | Beijing Time | Target Workflow | Scope |
| --- | --- | --- | --- |
| `0 18 * * *` | `02:00` | `check-updates.yml` (`runtime_version=all, continue_build=true, upload_dry_run=false`) | macOS/Windows v1 + macOS v2 (`refresh-v2`) |
| `30 19 * * *` | `03:30` | `check-updates-v2-linux-win-arm64.yml` (`scope=all, dry_run=false, max_dispatches=30`) | Linux v2 dual-arch + Windows x64/ARM64 v2 |

## Deploy & Rotate Secret

```bash
cd infra/cf-cron-worker
npx wrangler deploy
# Recommended: Fine-grained PAT scoped strictly to ServBay/ServBay-PKG-Builder-v1 (Actions: Read and write)
npx wrangler secret put GITHUB_TOKEN
```

No public HTTP endpoint is exposed (`workers_dev = false`).
