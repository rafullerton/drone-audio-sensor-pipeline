"""Admin dashboard — the operator console (GCP backend/admin analog).

A scale-to-zero web app showing live device state of health and recent
detections, with device lifecycle actions (set-state / wipe). Data sources are
pluggable so it renders locally against the cascade's Redis output and runs in
production against the Azure-native stores:

  detections  ->  Cosmos DB  (prod)  |  Redis `detections` stream  (local)
  devices     ->  IoT Hub twins (prod) |  derived from recent detections (local)
  commands    ->  IoT Hub direct methods (prod) |  logged (local)
"""

__version__ = "0.1.0"
