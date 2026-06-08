# review/ deploy notes — pending terraform reconciliation

## ⚠️ Live drift to reconcile: `review` min-replicas

On **2026-06-06** the running `drone-audio-review` Container App was rolled to
**scale-to-zero** out of band (no terraform), to stop paying for an always-on
replica that only matters when a human has the live-spectrogram socket open:

```bash
az containerapp update -g BattleLabAFTAC -n drone-audio-review --min-replicas 0
# → revision drone-audio-review--0000004, min=0 max=2, Succeeded
```

**Drift:** terraform state still has `min_replicas = 1`. The next
`terraform apply` will revert the live app to `1` **unless** the staged change
below is landed first.

### Staged change to make it durable — `infra/terraform/dataplane_variables.tf`

```diff
 variable "review_min_replicas" {
-  description = "Min replicas. Default 1 (not scale-to-zero) so the live spectrogram WebSocket survives; set 0 for REST-only use."
+  description = "Min replicas. Default 0 (scale-to-zero): the live-spectrogram WebSocket is on-demand (an inbound viewer wakes the app and the held-open socket keeps the replica alive while watching), so idle costs ~nothing. Set 1 only for continuous live viewing or to avoid cold-start."
   type        = number
-  default     = 1
+  default     = 0
 }
```

(Not applied here — `infra/terraform/` is owned by another working session.)

## Why
- The live socket (`/api/ws/live`) only exists while a human has the Review
  **Live** tab open; a scale-to-zero app wakes on the inbound connection and the
  held-open WebSocket keeps the replica alive for the session, then scales back
  to 0.
- Idle cost: **~$210–240/yr → ~$1/yr** (Azure Gov). No functional loss while the
  live feed is dry (the cloud resampler that feeds `audio_bursts_8k` isn't
  deployed yet).

## Revert (if continuous live viewing is needed later)
```bash
az containerapp update -g BattleLabAFTAC -n drone-audio-review --min-replicas 1
```
…and set `default = 1` back in the variable above.
