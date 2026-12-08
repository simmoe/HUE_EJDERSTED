---
name: hubctl
description: Deploy static/backend, read kiosk heartbeat, and reload kiosk Chrome via scripts/hubctl. Use instead of rediscovering SSH passwords, scp, ADB, or CDP.
---

# hubctl

Run from the repo root. Never print vault passwords.

This repo always **pushes `main` and deploys** after a change unless Simon
says otherwise. Do not leave work only on the Mac.

**Garden deploy from Vesterbro:** `hubctl` uses Tailscale SSH to `simmoe@100.111.167.54`.
Before `backend garden`, `static garden`, or `reload garden`, verify SSH works
(`ssh -o BatchMode=yes simmoe@100.111.167.54 'echo ok'`). If Tailscale asks for
an extra check, open the `login.tailscale.com/a/…` link for Simon to approve —
do not start a long `hubctl` run that will hang until auth is done.

```bash
scripts/hubctl status
scripts/hubctl static garden|home|both [--replace-unstamped]
scripts/hubctl backend garden|home|both
scripts/hubctl reload home|garden
```

Before the first deploy after 28 Sep 2026, read `docs/til-den-anden-agent.md`. Do not rebuild the garden page from current `main` to repair Sunday's overwrite. `hubctl static` will refuse until a page has a baked `build-id`; do not pass `--replace-unstamped` for that repair.

`hubctl backend` uploads Python only. It does not copy `backend/static` and it does not write `static-id`. On first backend copy, the Pi copies its live `backend/static` into `served/`. After that, a copy of `backend/` cannot replace the page.

`hubctl static` builds a fresh page from published `main`, stamps the commit into `index.html` and `build-id`, stamps `data-hue-site` so garden paints HAVEN before JS, and swaps it onto `served/` only after the uploaded `build-id` matches HEAD. It never uploads the checkout's `backend/static`. It refuses when the live page has no `build-id`, unless `--replace-unstamped` is passed. After the swap it reloads the kiosk through the hub's own adb and DevTools (this Mac needs no adb); `hubctl reload` does the same on its own.

Do not scp `backend/`, `backend/static`, or `served` by hand.

`status` curls `/api/health` and `/api/kiosk/status` (ADB heartbeat, also in Firestore `ejdersted/kiosk_{site}`). Trust `buildId` over `staticId` when both are set. `staticMismatch` means the stamp is not the page.

If `kiosk.adb` is false, do not `reload` that site. Say the tablet is unreachable.

Do not `reload` for favicon/PWA/icon work. iOS Safari caches `/apple-touch-icon.png` at the origin even in a private window; that is a phone Settings → Safari website-data problem, not a kiosk CDP problem.
