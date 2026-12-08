# HUE_EJDERSTED

Kiosk/hub for Ejderstedgade (`home`) and the allotment garden (`garden`), one codebase.
The project rules live in `.cursor/rules/`; they apply here too:

@.cursor/rules/main-only.mdc
@.cursor/rules/site-location.mdc
@.cursor/rules/kiosk-ui-both-hubs.mdc
@.cursor/rules/garden-sim-data.mdc
@.cursor/rules/simon-looks.mdc

Garden power and hardware facts (battery, panel, relay, load, known outages):

@docs/electrical-topology.md

Deploy with `scripts/hubctl`. `deploy.sh` and `scripts/quick-deploy-static.sh` still copy to
`backend/static`, which the hub no longer serves.

## Firebase

This app uses its own Firebase project `p5-diary-ca5f7`, not the shared `p5-firebase-eebc1`. Its Firestore and Storage rules live here (`firestore.rules`, `storage.rules`) and are the only copy; they are not part of `personal-assistant/infra/firebase-rules/`.

## Spotify

Home and garden hubs share one Spotify account (Anna's family plan). Simon rejected a paid second account (2026-12-06). Separate home and garden playback in code (device-scoped observation, never auto-advance on another device's playback) and in Airbnb mode (log the M5 out of Spotify Connect). A free unused slot in the family plan is the only account-based option worth mentioning.
