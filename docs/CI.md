# CI

Two workflows under [.github/workflows](../.github/workflows):

- **python-check** — byte-compiles every Python service on push/PR (fast break
  detector). No secrets needed.
- **build-images** — builds + pushes `ingest`, `detector`, `validator`,
  `tak_publisher` images to ACR with `az acr build` (builds inside ACR; no
  Docker on the runner). Auth is passwordless via OIDC. Optional manual deploy
  rolls the Container Apps to the new images.

## One-time setup for build-images

Auth uses an app registration with a **federated credential** (no stored
secret) that has **AcrPush** on the registry. In Azure Government:

```bash
# 1. App registration + service principal
appId=$(az ad app create --display-name drone-audio-ci --query appId -o tsv)
az ad sp create --id "$appId"

# 2. Federated credential for this repo's main branch
az ad app federated-credential create --id "$appId" --parameters '{
  "name": "gh-main",
  "issuer": "https://token.actions.githubusercontent.com",
  "subject": "repo:<OWNER>/<REPO>:ref:refs/heads/main",
  "audiences": ["api://AzureADTokenExchange"]
}'

# 3. Grant AcrPush on the registry
acrId=$(az acr show -n <ACR_NAME> --query id -o tsv)
spId=$(az ad sp show --id "$appId" --query id -o tsv)
az role assignment create --assignee-object-id "$spId" \
  --assignee-principal-type ServicePrincipal \
  --role AcrPush --scope "$acrId"
```

Then add repo secrets (Settings → Secrets and variables → Actions):

| Secret | Value |
|---|---|
| `AZURE_CLIENT_ID` | the `appId` above |
| `AZURE_TENANT_ID` | `85df99c2-1b7c-4beb-91f4-e883087a4a07` (Gov) |
| `AZURE_SUBSCRIPTION_ID` | `90801063-ff19-42e4-ac07-e840b1368264` (MCHMR) |
| `ACR_NAME` | the registry name (e.g. `droneaudioacr`) |

> If you can't create app registrations / role assignments (RG-scoped access),
> use ACR admin credentials instead: store `ACR_USERNAME` / `ACR_PASSWORD` from
> `az acr credential show` and swap the `azure/login` step for an
> `az acr login`-with-password step. Less ideal (stored secret) but unblocked.

## Deploy

`build-images` tags each image with the commit SHA and `latest`. To roll the
running apps, dispatch the workflow with **deploy = true**, or run
`terraform apply -var="<svc>_image=<acr>.azurecr.us/<svc>:<sha>"`.

For the **detector/validator deploy step to do anything to a real fleet**, the
images must be the real-model variants (TF + Angels Envy head; the staged GANON
`ganon_v4_pkg`) and the apps set `DETECTOR_PRIMARY_MODE=real` /
`VALIDATOR_BACKEND=ganon-v4`. The default images run in mock mode. Feeders,
admin, and the other services are **not** in the CI matrix — build them manually
with `az acr build`.

## Android APK signing

The Bonded and Gauger APKs are **not** container images and are not part of the
`build-images` matrix. They are built and signed with
`scripts/run_gradle_with_keyvault_signing.sh` (via `phone/tools/build_apks.sh` /
`gauger/tools/build_apks.sh`), which pulls the signer from Azure Government Key
Vault. This runs **locally or in CI** — Azure-hosted compilation is not required.
Full procedure: **[ANDROID_APK_SIGNING.md](ANDROID_APK_SIGNING.md)**.
