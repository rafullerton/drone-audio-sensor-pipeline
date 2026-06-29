# Out-of-band resources (created via `az`, NOT yet in Terraform state)

Resources that exist in the live Gov environment but were created with the `az`
CLI instead of `terraform apply`, so Terraform's state does not yet know about
them. Each must be `terraform import`ed once the real/shared state is available,
or `terraform apply` will try to **re-create** them (and collide).

This is the same pattern already noted for the gov receiver's blob backend in
`infra/terraform/gov_receiver.tf`.

---

## device_registry_sync — Cosmos `devices` container + scheduled Job (2026-06-29)

**Why out-of-band:** the pipeline Terraform uses a **local backend** and the only
populated state lives on the original deployer's machine (not committed — state is
gitignored). Running `terraform apply` from a fresh checkout would apply against
an **empty** state and try to re-create the entire live pipeline. To ship the
device-registry job without that risk, the two new (purely additive) resources
were created directly with `az`, mirroring the live `drone-audio-shaw-backfill`
job's wiring (environment `drone-audio-env`, identity `drone-audio-ingest-id`,
admin-cred ACR pull).

**Created:**

| Resource | Name |
|---|---|
| ACR image | `droneaudioacrmchmr.azurecr.us/device-registry-sync:v1` |
| Cosmos SQL container | `devices` (db `drone`, acct `drone-audio-detections-mchmr-tx`, pk `/device_id`, no TTL) |
| Container App Job | `drone-device-registry-sync` (env `drone-audio-env`, Schedule `*/10 * * * *`) |
| Job secrets | `redis-url`; ACR password secret `droneaudioacrmchmrazurecrus-droneaudioacrmchmr` (auto-created by `az`) |

Terraform config for these already exists on this branch:
`infra/terraform/cosmos.tf` (`azurerm_cosmosdb_sql_container.devices`) and
`infra/terraform/device_registry_sync.tf` (`azurerm_container_app_job.device_registry_sync`).

**Verified:** test execution `Succeeded`; the `devices` container populated with
the live heartbeat fleet (sim origins correctly skipped, lat/lon from the
heartbeat).

### Reconcile into Terraform (run with the REAL state, not an empty checkout)

> ⚠️ These imports only produce a sane result when the rest of the pipeline is
> already in the same state file (the config references `…env`, `…ingest`,
> `…detections` by Terraform address). Run them after the shared/real state is in
> place — ideally **after** migrating to a remote backend. Then **review the
> plan**; expect minor in-place diffs to reconcile (e.g. ACR auth wired as
> admin-cred here vs. the `grant_acr_pull` path in config). Do **not** blind-apply.

```bash
terraform import azurerm_cosmosdb_sql_container.devices \
  "/subscriptions/90801063-ff19-42e4-ac07-e840b1368264/resourceGroups/BattleLabAFTAC/providers/Microsoft.DocumentDB/databaseAccounts/drone-audio-detections-mchmr-tx/sqlDatabases/drone/containers/devices"

terraform import azurerm_container_app_job.device_registry_sync \
  "/subscriptions/90801063-ff19-42e4-ac07-e840b1368264/resourceGroups/BattleLabAFTAC/providers/Microsoft.App/jobs/drone-device-registry-sync"
```

(The ACR image is not a Terraform-managed resource — it's a build artifact —
so it needs no import.)

### Related follow-up

The root cause is **local Terraform state**. Migrating `infra/terraform` to a
remote backend (azurerm storage blob) so state is shared + locked would prevent
this class of problem and is the proper fix.
