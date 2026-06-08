# Review signature seed (QST import) — and the cost fix

## What's here
- **`../src/review/seed/signatures.json`** — the 6 reference signatures imported
  from Argos **QST**, mapped to the review/Cosmos signature shape. Shipped
  *inside the package* so it's baked into the container image.
- **`qst_signatures_raw.json`** — the full, unmapped QST export (all 40+ fields:
  `classification`, `likelihood`, `platform_type`, `analyst_id`, the UTC/epoch
  variants, etc.) kept for fidelity / future schema growth. Not loaded at runtime.

## The cost fix (why this exists)
GCP QST's biggest line item was an **always-on Cloud SQL Postgres** instance —
billing 24/7 largely to hold these few reference rows. The Azure rebuild kills
that cost two ways:

1. **No dedicated SQL instance at all.** The signature library lives in the
   *shared, serverless* Cosmos account (no idle charge), not a standalone DB.
2. **Reference signatures are served in-memory, never from the database.** At
   startup `review` loads this seed into a `SeededSignatureRepo` overlay
   (`repos/signatures.py`); `list()/get()` merge it on top of the backend, so the
   reference set costs **zero** database access. The backend (serverless Cosmos)
   is only touched for **net-new analyst signatures**. Reference rows are
   read-only (can't be deleted).

Net effect: the common read path (the 6 reference signatures) is free; the DB
only bills for the rare write. No 24/7 SQL bill.

## Config
- `REVIEW_SIGNATURES_SEED` — path to the seed JSON. Defaults to the bundled
  `review/seed/signatures.json`. Set empty to disable the overlay (backend only).
- `REVIEW_SIGNATURES_SOURCE` — `memory` (dev) or `cosmos` (prod) for the
  *mutable* backend. The seed overlays either.

## Refreshing from QST
The seed was pulled from the live QST API. To re-pull (needs the QST creds in
`../../../yamnet-drone-detector/.env`):

```bash
python review/seed/refresh_from_qst.py
```
