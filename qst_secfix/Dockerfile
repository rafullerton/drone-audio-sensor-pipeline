# QST CVE-patch overlay.
#
# The QST app's source tree is NOT in this repo (it lives elsewhere; the
# deployed qst:v8 is itself an overlay on qst:v6). To remediate OS-package CVEs
# without that source, we patch the base packages ON TOP of the deployed image.
# This is VERSION/PACKAGE-ONLY: no application code or config is changed
# (Entrypoint/Cmd/WorkingDir are inherited; we only refresh apt packages and
# restore the original non-root user).
#
# Rebuild this periodically (or upstream the upgrade into the real qst Dockerfile
# when its source is available) so it keeps pulling Debian's latest patches.
FROM droneaudioacrmchmr.azurecr.us/qst:v8
USER root
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Patch build tooling too (clears pip/wheel/jaraco.context language CVEs).
RUN pip install --no-cache-dir --upgrade pip wheel jaraco.context
USER appuser
