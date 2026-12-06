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
