# RosterWatch — Transaction-Capable MVP

This package implements the smallest v1 that can take a stranger from provider roster → public NPI/CMS result → $99/month Stripe subscription → monthly public Medicare revalidation monitoring.

## 1. Exact MVP screens/pages

1. `/` — landing + pricing + roster paste + practice email.
2. `/resolve/<token>` — only when identity is ambiguous. Customer selects an NPPES candidate or enters exact NPI. No founder cleanup.
3. `/results/<token>` — first-value public Medicare revalidation snapshot + `$99/month` CTA.
4. Stripe-hosted Checkout — recurring subscription.
5. `/success/<token>` — purchase confirmation.
6. `/account/<token>` — current roster snapshot + Stripe billing portal.

No other v1 screens.

## 2. Exact data inputs

Practice:
- `email` required
- `practice_name` optional

Roster row, preferred:
- `npi`

Roster row fallback for individual:
- `first_name`
- `last_name`
- `state`

Roster row fallback for organization:
- `organization_name`
- `state`

Accepted CSV:
```csv
npi,first_name,last_name,state
1234567890,Jane,Smith,NV
```

Accepted plain text:
```text
Jane Smith | NV | 1234567890
```

Do not request/store patient data, DOB, MRN, diagnosis, claims, SSN, patient insurance, or PHI.

## 3. Exact customer workflow

```text
Landing
→ paste roster + email
→ syntax validation
→ supplied NPI? exact NPPES lookup : name/state NPPES search
→ exactly one safe active identity? auto-resolve : customer resolves
→ all rows resolved
→ fetch current CMS Revalidation Due Date List
→ display every matching Medicare enrollment row
→ show first-value result
→ $99/month Stripe Checkout
→ Stripe webhook marks subscription active
→ monthly scheduler POSTs /jobs/monthly-monitor
→ refresh CMS data
→ email monthly roster report
→ recurring Stripe billing continues
```

There is no founder onboarding path.

## 4. Exact minimum schema

### practices
`id, token, email, practice_name, stripe_customer_id, stripe_subscription_id, subscription_status, created_at, last_monitored_at`

### roster
`id, practice_id, source_row, first_name, last_name, organization_name, state, supplied_npi, resolved_npi, match_status, candidates_json`

### snapshots
`id, practice_id, roster_id, npi, enrollment_id, provider_name, enrollment_state, enrollment_type, provider_type_text, specialty, revalidation_due_date, adjusted_due_date, effective_due_date, source_dataset_id, source_checked_at`

SQLite is sufficient for the first paid customer. Run it on persistent storage.

## 5. Exact matching rules

### NPI supplied
1. Strip non-digits.
2. Require 10 digits.
3. Validate NPI check digit.
4. Query NPPES by `number`.
5. Exactly one active identical NPI → auto-resolve.
6. Anything else → customer confirmation/correction.

### No NPI — individual
Query exact `first_name + last_name + state + enumeration_type=NPI-1`.
Auto-resolve only if exactly one active result has exact normalized first name, last name, and practice-location state.

### No NPI — organization
Same rule using exact normalized organization name + state.

### Deliberate v1 rule
No fuzzy auto-match. False negatives are cheaper than attaching the wrong clinician.

## 6. Exact CMS/NPPES interfaces

### NPPES NPI Registry Read API
Base:
```text
https://npiregistry.cms.hhs.gov/api/
```
Exact NPI:
```text
GET ?version=2.1&number={NPI}
```
Individual fallback:
```text
GET ?version=2.1&enumeration_type=NPI-1&first_name={FIRST}&last_name={LAST}&state={ST}&limit=20
```

### CMS Medicare Revalidation Due Date List
CMS dataset UUID is required configuration. There is no hard-coded fallback:
```text
CMS_REVALIDATION_DATASET_ID=3746498e-874d-45d8-9c69-68603cafea60  # mutable deployment bootstrap only
CMS_CATALOG_URL=https://data.cms.gov/data.json
SOURCE_STATE_PATH=/data/rosterwatch_source_state.json
```
If missing, startup fails with:
```text
CMS latest-release resolver failed and no last-known-good dataset ID is available
```
Targeted API pattern used for each resolved NPI:
```text
GET https://data.cms.gov/data-api/v1/dataset/{UUID}/data?filter[NPI]={NPI}&size=100
```
Interactive customer refresh never paginates or scans the national CMS dataset.

Relevant fields handled:
- Enrollment ID
- NPI / National Provider Identifier
- First Name
- Last Name
- Organization Name
- Enrollment State Code
- Enrollment Type
- Provider Type Text
- Enrollment Specialty
- Revalidation Due Date
- Adjusted Due Date

Effective date rule:
`Adjusted Due Date` if present, else `Revalidation Due Date`, else `TBD`.

One NPI can have multiple Medicare enrollment rows. Never silently collapse them.

### OIG LEIE monthly exclusion screening

Official active-exclusions CSV:
```text
https://oig.hhs.gov/exclusions/leie-database-supplement-downloads/
```

The application caches this official CSV locally and refreshes it monthly. Screening rules:
- exact NPI match: `EXACT NPI MATCH — VERIFY AT SOURCE`
- exact name + state only: `POSSIBLE MATCH — VERIFY AT SOURCE`
- no candidate: `NO LEIE MATCH FOUND`
- source unavailable: `LEIE_SOURCE_UNAVAILABLE`

Name-only matching never automatically states that a provider is excluded. Monthly reports include the OIG LEIE screen run date and per-provider status.

## 7. Exact Stripe flow

Create one Stripe Product: `RosterWatch`.
Create one recurring USD Price: `$99/month`.
Set `STRIPE_PRICE_ID=price_...`.

`POST /checkout/<token>` creates Checkout with:
- `mode=subscription`
- one recurring Price
- practice email
- practice ID in metadata

Webhook: `/stripe/webhook`
Events:
- `checkout.session.completed`
- `customer.subscription.updated`
- `customer.subscription.deleted`

Completed checkout stores customer/subscription IDs and marks the practice active. Customer cancellation uses Stripe Billing Portal.

## 8. Exact first-value result

Before payment, customer sees for each provider:
- provider identity
- NPI
- every matching Medicare Enrollment ID
- enrollment state
- specialty
- current public Revalidation Due Date / Adjusted Due Date
- computed status bucket
- source check time

Status buckets:
`PAST_DUE_DATE, DUE_30, DUE_60, DUE_90, DUE_180, FUTURE, TBD, NO_MATCH, DATE_REVIEW`.

`NO_MATCH` means only that no row was found in the current public Revalidation Due Date List. It must never be represented as a Medicare eligibility or enrollment conclusion.

## 9. Exact monthly deliverable

Email subject:
`RosterWatch monthly report`

Body format:
```text
RosterWatch — Monthly Medicare Revalidation Monitoring
Practice: Example Medical Group
Source checked: [timestamp]

Provider | NPI | Enrollment | Due | Status
Jane Smith | 123... | I... | 2026-11-30 | DUE_90
```

Every active/trialing customer is refreshed monthly. Report states that it displays public CMS information, performs no filing, and does not replace CMS/MAC notices.

## 10. Exact error/customer-confirmation behavior

- Invalid roster syntax → block with row-specific error.
- Invalid NPI → customer corrects.
- Multiple NPPES matches → never guess; customer selects.
- No NPPES match → customer enters exact NPI.
- NPPES unavailable → source-unavailable message; never fabricate.
- CMS unavailable → keep prior persisted snapshot for subscribed customers, but do not label it current; interactive first check reports source unavailable.
- Multiple CMS enrollment rows → show all.
- No CMS row → show `NO_MATCH`, without interpreting eligibility.
- Blank/no due date → show `TBD`, never predict.
- Wrong customer selection → v1 requires customer to submit a corrected roster; no founder cleanup queue.

## 11. Minimal implementation stack

Required only:
- Flask
- SQLite on persistent disk
- NPPES public Read API
- CMS Data API
- Stripe Checkout / Billing Portal / webhooks
- Google Workspace SMTP (or swap `send_mail()` for Gmail API)
- one monthly scheduler/cron

Not required for first customer:
OpenClaw, Apollo, Origami, Taskade, HeyGen, Base44, Atoms.dev, runtime multi-AI orchestration.

## 12. Build sequence — smallest number of steps

1. **Deploy this package** with persistent DB and environment variables.
2. **Configure Stripe**: one $99/month recurring Price; webhook → `/stripe/webhook`.
3. **Configure monthly reporting**: SMTP credentials + monthly authenticated POST to `/jobs/monthly-monitor`.
4. **Run one end-to-end live transaction**: roster → identity confirmation → CMS result → Stripe checkout → webhook → active account → monthly report.

## 13. Omit entirely from v1

Do not build:
- state licenses
- DEA
- CAQH
- payer credentialing
- PECOS filing/application submission
- credential document vault
- PHI/patient data
- EHR integrations
- roster sync
- user teams/roles
- SSO
- CRM
- chat support
- AI compliance advice
- predictive due dates
- SMS
- mobile app
- custom branding
- custom report designer
- annual pricing
- enterprise tier
- multiple pricing plans
- founder admin cleanup queue.

## 14. Definition of DONE

v1 is DONE only when production proves all of these:

- stranger opens landing page
- stranger pastes provider roster
- valid NPIs resolve automatically
- safe unique name/state matches resolve automatically
- ambiguous identity is resolved by customer
- Eric performs no roster cleanup
- current public CMS revalidation rows display
- truthful first-value result appears before purchase
- stranger clicks `$99/month`
- Stripe creates recurring subscription
- webhook marks account active
- customer reaches monitoring screen
- monthly job refreshes CMS source
- report emails automatically
- Stripe can rebill
- customer can cancel via Billing Portal
- no patient data/PHI is requested or stored
- no credential filing occurs
- no founder onboarding is required

**Commercial DONE = an unrelated stranger sees value, resolves their own ambiguous identity, pays $99 recurring, and receives continuing monitoring without Eric touching the transaction.**

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# export env vars or load with your deployment platform
python app.py
```

## Monthly scheduler

Call once monthly:
```bash
curl -X POST https://YOUR-HOST/jobs/monthly-monitor \
  -H "X-Job-Secret: $MONTHLY_JOB_SECRET"
```


## Production source refresh

- CMS: reads the official `https://data.cms.gov/data.json` catalog, selects the `Revalidation Due Date List` API distribution marked latest (or newest API distribution), records dataset ID/release/version in `SOURCE_STATE_PATH`, and performs targeted `filter[NPI]` queries. If catalog resolution fails, the last successfully stored dataset ID is reused. `CMS_REVALIDATION_DATASET_ID` is only a mutable deployment/bootstrap seed.
- OIG LEIE: reads the official LEIE Database & Supplement Downloads page, selects the newest labeled complete `Updated LEIE Database` CSV, records its release month/version, and caches the file at `LEIE_CACHE_PATH`. A discovered release older than the stored release is rejected. If refresh fails, the last-known-good cached LEIE remains in use.
