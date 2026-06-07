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
#   GCP_PROJECT=argosuat   ZONE=us-central1-a   MACHINE=e2-standard-8
#   VM=argos-backfill      SA_SECRET=argos-live-pull-sa-key   PARALLEL=16
#   START / END (required, YYYY/MM/DD)   STATIONS (optional)
set -euo pipefail

: "${START:?set START=YYYY/MM/DD}"; : "${END:?set END=YYYY/MM/DD}"
GCP_PROJECT="${GCP_PROJECT:-argosuat}"
ZONE="${ZONE:-us-central1-a}"
MACHINE="${MACHINE:-e2-standard-8}"
VM="${VM:-argos-backfill}"
SA_SECRET="${SA_SECRET:-argos-live-pull-sa-key}"
PARALLEL="${PARALLEL:-16}"
HERE="$(cd "$(dirname "$0")" && pwd)"
[ -f "$HERE/backfill.env" ] || { echo "create $HERE/backfill.env from backfill.env.example first"; exit 1; }

echo ">> creating VM $VM in $GCP_PROJECT/$ZONE ($MACHINE)"
gcloud compute instances create "$VM" \
  --project "$GCP_PROJECT" --zone "$ZONE" --machine-type "$MACHINE" \
  --image-family debian-12 --image-project debian-cloud \
  --boot-disk-size 100GB --no-address \
  --scopes cloud-platform                      # so the VM SA can read the SA-key secret + GCS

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
