#!/usr/bin/env bash
# Turnkey: stand up a GCE worker in a US region and run the Argos->Azure backfill
# THERE (free same-region GCS reads; only the compressed FLAC egresses to Azure).
#
# Run this from your workstation (needs: gcloud auth + permission to create a VM
# in $GCP_PROJECT, and the Azure creds in backfill.env). It:
#   1. creates a VM (default e2-standard-8, US zone),
#   2. copies this tools/argos_backfill dir + your backfill.env to it (over IAP),
#   3. on the VM: installs deps, points GCS at the live-pull SA key from Secret
#      Manager (same identity the live-pull uses), and runs run.sh,
#   4. leaves it running in tmux; you SSH in to watch, then delete the VM.
#
# Usage:
#   GCP_PROJECT=argosuat START=2026/04/01 END=2026/06/30 ./bootstrap_gce.sh
#
# Env (defaults):
#   GCP_PROJECT=argosuat   ZONE=us-central1-a   MACHINE=e2-standard-16
#   VM=argos-backfill      SA_SECRET=argos-live-pull-sa-key   PARALLEL=12
#   START / END (required, YYYY/MM/DD)   STATIONS (optional)
#
# MEMORY: Argos SH stations record ~continuously (~21k clips/day ~= 1.3 GB WAV).
# A *daily* segment holds that day in RAM per worker, so PARALLEL x ~2.7 GB must
# fit. e2-standard-16 = 64 GB handles PARALLEL=12 daily. For a smaller VM, set
# SEGMENT=hourly in backfill.env (~57 MB/unit, trivial memory; 24x more units).
set -euo pipefail

: "${START:?set START=YYYY/MM/DD}"; : "${END:?set END=YYYY/MM/DD}"
GCP_PROJECT="${GCP_PROJECT:-argosuat}"
ZONE="${ZONE:-us-central1-a}"
MACHINE="${MACHINE:-e2-standard-16}"
VM="${VM:-argos-backfill}"
SA_SECRET="${SA_SECRET:-argos-live-pull-sa-key}"
PARALLEL="${PARALLEL:-12}"
HERE="$(cd "$(dirname "$0")" && pwd)"
[ -f "$HERE/backfill.env" ] || { echo "create $HERE/backfill.env from backfill.env.example first"; exit 1; }

# The VM's service account must be able to read the SA-key secret. Granting it
# here (you're project owner) makes the bootstrap turnkey.
VM_SA="$(gcloud iam service-accounts list --project "$GCP_PROJECT" \
  --filter='email~compute@developer' --format='value(email)' | head -1)"
echo ">> granting $VM_SA secretAccessor on $SA_SECRET"
gcloud secrets add-iam-policy-binding "$SA_SECRET" --project "$GCP_PROJECT" \
  --member="serviceAccount:$VM_SA" --role="roles/secretmanager.secretAccessor" \
  --condition=None >/dev/null

NETWORK="${NETWORK:-default}"
# IAP SSH firewall (idempotent). The VM keeps an ephemeral EXTERNAL IP so it has
# outbound internet (apt + Azure uploads); SSH still goes over IAP.
gcloud compute firewall-rules create allow-iap-ssh --project "$GCP_PROJECT" \
  --network "$NETWORK" --direction INGRESS --action allow --rules tcp:22 \
  --source-ranges 35.235.240.0/20 >/dev/null 2>&1 || true

echo ">> creating VM $VM in $GCP_PROJECT/$ZONE ($MACHINE)"
gcloud compute instances create "$VM" \
  --project "$GCP_PROJECT" --zone "$ZONE" --machine-type "$MACHINE" \
  --service-account "$VM_SA" --network "$NETWORK" \
  --image-family debian-12 --image-project debian-cloud \
  --boot-disk-size 50GB \
  --scopes cloud-platform                      # SA reads the SA-key secret + GCS; ephemeral ext IP = egress

trap 'echo ">> (VM $VM left running; delete with: gcloud compute instances delete $VM --zone $ZONE --project $GCP_PROJECT -q)"' EXIT

echo ">> waiting for SSH (IAP) ..."
until gcloud compute ssh "$VM" --zone "$ZONE" --project "$GCP_PROJECT" --tunnel-through-iap \
        --command "true" >/dev/null 2>&1; do sleep 5; done

echo ">> copying scripts + env to VM"
gcloud compute scp --recurse --tunnel-through-iap --zone "$ZONE" --project "$GCP_PROJECT" \
  "$HERE"/migrate_unit.py "$HERE"/enumerate_units.py "$HERE"/run.sh \
  "$HERE"/requirements.txt "$HERE"/backfill.env "$VM":~/backfill/

echo ">> bootstrapping + launching on VM (tmux session 'bf')"
gcloud compute ssh "$VM" --zone "$ZONE" --project "$GCP_PROJECT" --tunnel-through-iap --command "
  set -e
  sudo apt-get -qq update && sudo apt-get -qq install -y python3-venv tmux >/dev/null
  cd ~/backfill
  python3 -m venv .venv && ./.venv/bin/pip -q install -r requirements.txt
  # GCS auth: pull the live-pull SA key from Secret Manager (VM SA needs
  # secretmanager.secretAccessor on $SA_SECRET) and point ADC at it.
  gcloud secrets versions access latest --secret=$SA_SECRET --project=$GCP_PROJECT > sa.json
  echo 'export GOOGLE_APPLICATION_CREDENTIALS=~/backfill/sa.json' >> run_env
  echo 'set -a; source ~/backfill/backfill.env; source ~/backfill/run_env; set +a' > start.sh
  echo 'PYTHON=~/backfill/.venv/bin/python PARALLEL=$PARALLEL ./run.sh $START $END' >> start.sh
  chmod +x start.sh
  tmux new-session -d -s bf 'bash ~/backfill/start.sh 2>&1 | tee ~/backfill/run.log'
  echo 'launched. tail with: tmux attach -t bf   (or: tail -f ~/backfill/run.log)'
"
echo ">> running. watch:  gcloud compute ssh $VM --zone $ZONE --project $GCP_PROJECT --tunnel-through-iap --command 'tail -f ~/backfill/run.log'"
echo ">> when done, DELETE the VM:  gcloud compute instances delete $VM --zone $ZONE --project $GCP_PROJECT -q"
