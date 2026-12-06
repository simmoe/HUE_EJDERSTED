# Garden electrical topology (loads)

Canonical map of **what draws from Fossibot** in the kolonihave hut. Use this
when discussing power budgeting, camera interval, DC/USB policy, or “should we
turn something on”. **Not** a solar/array diagram — measure **load (W / Wh)**
on these rails regardless of how much PV is coming in.

Default when nobody is there: **230 V AC off**. Pi + router + phone stay on the
Fossibot **12 V / 5 V** groups so the hub and kiosk keep working.

## Rails (Fossibot F2400)

| Rail | Physical | Loads in this repo’s mental model |
| --- | --- | --- |
| **12 V DC** | DC group (`dcOn` in Firestore samples) | **Huawei B535** (router) and **Raspberry Pi 5** each **directly** on Fossibot 12 V (Pi via **12 V → USB-C PD**; Pi was unreliable on Fossibot **5 V USB** — low-voltage warnings and shutdown). |
| **5 V USB** | USB group (`usbOn` in samples) | **Samsung A12** (kiosk + GardenCam) and **IKEA Vindstyrka** (temp/humidity), each on its **own** Fossibot **5 V USB** port. Phone stays ~100 % charged; count both as **continuous USB load**, not phone SOC. Pi reads Vindstyrka over **Zigbee** (coordinator on the Pi). |
| **230 V AC** | AC outlet (`acOn` in samples) | Garden **mains lamps** (Zigbee + Flare) when someone turns AC on. **Default off** when the hut is empty. Not used for Pi/router/phone. |

**Not on Fossibot rails**

- **Gate M5** (`have_laage`): own small solar / cell — separate from this diagram.
- **Sol panel → Fossibot PV input**: energy **in**, not part of load budgeting per rail above.

## One-line flow

```text
Fossibot battery
  ├─ 12 V DC ── Huawei router (direct)
  │            └─ Pi 5 (direct 12 V → USB-C PD)
  │                 ├─ USB Zigbee coordinator → Vindstyrka (RF only)
  │                 ├─ Tailscale, BLE (Fossibot), ONNX (camera path)
  │                 └─ HTTPS hub
  └─ 5 V USB ──── port A: Galaxy A12 (kiosk + camera upload)
                 └─ port B: IKEA Vindstyrka (USB power)

230 V AC (usually OFF) ── mains bulbs when AC on
```

## Firestore vs measurement

- **`ejdersted/fossibot_garden` samples**: `socPercent`, `solarWatts`, `inWatts`,
  `outWatts`, `usbOn`, `dcOn`, `acOn` — **whole-station**, not per-rail watts.
- To attribute **camera interval** or **person detection**: measure **USB W** (phone
  ± Pi if shared) or **Pi 5 V W** inline; compare **Wh per day** on similar
  weather days, not phone battery %.

## Software policy (intent)

- **Empty hut**: no extra camera rate because “someone might be home”.
- **Later**: motion-based **alarm** mode (burst images + light/sound) — separate
  from the steady low-rate feed documented in surveillance flow.

## Hardware facts (look here first)

| Part | Fact |
| --- | --- |
| Battery | Fossibot **F2400**, ~2048 Wh. PV input 11.5–50 V, 20 A, 500 W (XT90). |
| Panel | One **DAH 500 W** (DHN-54Z16/DG/FS-500): Vmp 33.9 V / Imp 14.75 A, Voc 39.9 V (~43 V at −10 °C), Isc 15.7 A. |
| Charge relay | **Solid-state relay, 40 A DC/DC** (bought 2026-06-08, 64 kr), in the panel → Fossibot line. Control from Pi **GPIO17**, 5 V/GND from the Pi header. Polarity in `hub_globals.json` `solar.activeHigh` on the garden Pi. |
| Why the relay | The Fossibot clicks on/off for ~30 min at dawn/dusk in weak light. The relay keeps the panel off outside `sunrise+30 min … sunset−90 min` (`backend/solar.py`). Simon wants no clicking: **the relay stays.** |
| Load | ~9 W continuous (~220 Wh/day): Pi 5 + Huawei B535 + A12 + Vindstyrka. |
| Uplink | SIM Wi-Fi (Alohomora). Finite data; a dead Tailscale hop may just be an empty SIM. |
| Not in `.static/` | `Solar-Power-Manager*` is an old Waveshare 3.7 V Li board, not the relay. |

### Known failure: the garden cannot restart itself

An SSR is open without control current. When the battery runs flat the Pi dies,
GPIO17 drops, the relay opens and the panel is disconnected, so the battery never
charges again. `solar.py`'s fail-open only covers a running Pi with an untrusted
clock. Recovery needs someone on site charging from 230 V.

Observed in `ejdersted/fossibot_garden/samples` (Danish time):

| Died | SoC | Back | How |
| --- | --- | --- | --- |
| 2026-10-30 23:45 | 1 % | 2026-11-03 15:00 | 230 V in ~700 W, no sun |
| 2026-11-12 05:10 | 4 % | 2026-11-21 12:30 | 230 V in ~550 W (nine days of daylight did nothing) |
| 2026-11-24 03:35 | 3 % | — | still dead on 2026-12-06 |

November solar was 130–430 Wh/day against ~220 Wh/day load, so a full battery
lasts about ten days. The `sunset−90 min` cutoff also drops winter afternoon sun
(off around 14:30 in November).

Decision (2026-12-06): keep the relay. Either find a fail-connected way to drive
it (e.g. control current from the panel through a small step-down, with the Pi
only able to *open* it via an optocoupler) or live with manual recovery.
Untested: whether the F2400 turns the 12 V DC group back on by itself after a
full cutoff.

Reading history: `POST …/documents/ejdersted/fossibot_garden:runQuery` with a
`__name__ > samples/<yyyyMMdd>` filter (plain `orderBy=__name__ desc` needs an index).

## See also

- `docs/garden.md` — Fossibot DC ports, AC policy, Pi power notes.
- `docs/architecture.md` — hub roles and camera data flow.
