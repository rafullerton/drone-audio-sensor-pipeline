# Infra — audio archive storage + lifecycle (Terraform)

Storage account, blob container, and the two lifecycle policies that implement
the audio retention cost model. Deploys into an **existing** resource group
(your access is RG-scoped to `BattleLabAFTAC`).

## What it creates
- `azurerm_storage_account` — Standard v2, LRS, TLS1.2, private.
- `azurerm_storage_container` — `audio` (private).
- `azurerm_storage_management_policy` — two rules:
  - **`sim/`** → tier to **Cold** immediately, **delete at ~48h**. Proves the
    cost model without accumulating spend. (Cold's 90-day floor means a small
    early-deletion charge on the few GB of sim data — itself a realistic line
    item to observe.)
  - **`prod/`** → **Hot → Cool (1d) → Archive (30d)**, optional delete. 30 days
    respects Cool's minimum-retention floor, avoiding early-deletion penalties.

## Deploy

```bash
cd infra/terraform
export ARM_ENVIRONMENT=usgovernment
export ARM_SUBSCRIPTION_ID=90801063-ff19-42e4-ac07-e840b1368264   # MCHMR
cp terraform.tfvars.example terraform.tfvars   # set a unique storage_account_name
terraform init
terraform plan      # review
terraform apply
```

> Requires write rights in the target RG. With RG-scoped Contributor this works;
> with read-only access `apply` will fail (same wall the IoT Hub hit).

## Point the archiver at it
```bash
export ARCHIVER_BLOB_ACCOUNT_URL="$(terraform output -raw archiver_account_url)"
# (managed identity) — or build a connection string from the account key.
export ARCHIVER_BLOB_CONTAINER="$(terraform output -raw container_name)"
```

## Observe the cost proof
- Tiers per blob: `az storage blob list --account-name <acct> -c audio --query "[].{n:name,tier:properties.blobTier}" -o table`
- Spend: Portal → Cost Management → filter by the storage account / `sim` vs `prod`.
- After ~2 daily lifecycle passes, `sim/` blobs are gone; `prod/` blobs show Cool/Archive.
