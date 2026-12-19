# edge-ocpp-router

An OCPP 1.6J central system that shares a building's spare electrical capacity among
EV chargers. A CT meter measures the site's load: a Shelly Pro 3EM clamped on part of
the building (its reading scaled up to the whole building by `ct_meter.scale_factor`,
300), or a meter on the main incoming feeder that measures the whole site. From that
reading, the server works out what everything *other* than the EVs is drawing.
It then gives the EVs what is left, by priority, as `SetChargingProfile` limits. Cuts
go out immediately, and it never hands out power that a car might still be using.

Built for sites where the panel is the constraint: commercial buildings, parking lots,
fleet depots, and landlord/HOA buildings.

## Reference site

`config/site_config.json` describes a realistic small building: a small commercial or HOA
building with six Level-2 chargers in its parking area. The config records the physical
equipment, and the server refuses to start if a kW setting is more than that equipment
can carry.

| | Value | Where the number comes from |
|---|---|---|
| Utility transformer | 150 kVA | Pad-mount, sized above the service |
| Service | 208Y/120 V, 3-phase, 400 A main breaker (standard, 80 %-rated) | 208 × 400 × √3 = 144.1 kVA |
| Continuous capacity | 103.8 kW | 80 % of 144.1 kVA = 115.3 kVA (the transformer is larger), × 0.9 worst power factor |
| `panel_limit_kw` | **100 kW** | Below the continuous capacity |
| `safety_margin_kw` | **20 kW** | ≥ largest load step (15 kW HVAC compressor) + CT noise + CT accuracy |
| Usable for the building + EVs | 80 kW | 100 − 20 |
| Building load | 55 kW base, +15 kW when the HVAC compressor runs | → EV budget about 25 kW / 10 kW |
| Chargers | 6 × Level 2, 32 A at 208 V on 40 A breakers | 6.656 kW each, 40 kW if all ran flat out |
| `min_charger_kw` | 1.44 kW | 6.9 A at 208 V, above the SAE J1772 6 A minimum (1.248 kW) |

The six chargers could draw 40 kW, but the building only leaves 10–25 kW. That gap is
why this router exists: without it, the site would need a bigger service.

## Architecture

```mermaid
flowchart LR
    SHELLY["Shelly Pro 3EM CTs on part of the building<br/>(x scale_factor 300, EVs excluded)"] -- "Modbus TCP :502<br/>input registers 31000+" --> SM["edge_router/shelly_modbus.py<br/>poll every 0.5 s"] --> CS
    CT["or: OCPP site meter<br/>(SITE_METER)"] -. "MeterValues<br/>Power.Active.Import" .-> WS
    CP1["Charger CP_1"] <-- "OCPP 1.6J / WebSocket" --> WS
    CP2["Charger CP_2"] <-- "OCPP 1.6J / WebSocket" --> WS
    GRID["Grid signal poller<br/>(stub: CAISO / GridStatus)"] -. "grid_signal_cap_kw" .-> CS

    subgraph edge_router/server.py
        WS["WebSocket glue<br/>ws://host:9000/&lt;charger id&gt;"] --> CS["CentralSystem<br/>chargers, connectors, sessions"]
        LOOP["allocation loop<br/>every allocation_interval_s,<br/>or at once when the CT is over the limit"] --> CS
    end

    CS -- "readings" --> METER["edge_router/ocpp_meter.py<br/>parse SoC / Wh / W / A"]
    CS -- "loads, caps, weights" --> GW["edge_router/gateway.py<br/>pure allocation math"]
    CFG["config/site_config.json"] --> CONF["edge_router/config.py<br/>strict validation"] --> CS
    CS -- "SetChargingProfile, ChangeConfiguration,<br/>RemoteStopTransaction" --> WS
    CS -- "one line per finished session" --> LOG[("data/sessions.jsonl")]
    CS -- "state, savings" --> DASH["edge_router/dashboard.py<br/>http://host:8000<br/>GET /api/state"]
    DASH --> BROWSER["edge_router/static/dashboard.html<br/>(polls every 1 s)"]
```

### Project layout

```
edge-ocpp-router/
├── edge_router/              the application (a Python package)
│   ├── server.py             OCPP central system + entry point for a real site
│   ├── gateway.py            pure allocation and savings math
│   ├── ocpp_meter.py         meter-value parsing
│   ├── config.py             config loading and validation
│   ├── auth.py               charger and site-meter passwords
│   ├── tls.py                TLS settings and development certificates
│   ├── pricing.py            CAISO wholesale-price mode and its offline fallback
│   ├── shelly_modbus.py      Shelly Pro 3EM CT meter over Modbus TCP
│   ├── dashboard.py          JSON API and dashboard HTTP server
│   ├── static/
│   │   └── dashboard.html    the dashboard page (Tailwind CSS embedded, works offline)
│   └── sim/
│       ├── chargers.py       simulated chargers and CT meter
│       ├── sim_shelly_modbus.py  simulated Shelly Pro 3EM (Modbus TCP on 127.0.0.1)
│       └── demo.py           interactive demo entry point
├── config/
│   ├── site_config.json      the real site's configuration
│   ├── site_config.demo.json the demo site's configuration
│   ├── credentials.json      password hashes (git-ignored, created by edge_router.auth)
│   ├── sim_passwords.json    plain-text simulator passwords (git-ignored)
│   └── tls/                  certificates and keys (git-ignored, created by edge_router.tls)
├── integrations/
│   └── everest/              EVerest (real charger software) in Docker as an outside charger
├── tests/                    pytest suite (conftest.py + test_*.py)
├── tailwind/                 sources for rebuilding the dashboard CSS
├── data/                     runtime output (git-ignored): sessions.jsonl, EVerest password and settings
├── pytest.ini
└── requirements.txt / requirements-dev.txt
```

| Module | Role |
|---|---|
| `edge_router/server.py` | `CentralSystem` (all logic, no sockets) plus the WebSocket glue, allocation loop and grid poller. |
| `edge_router/gateway.py` | Pure math: other-load estimate, EV budget, priority weights, capped weighted split, transition-safe limits, charging-profile messages. |
| `edge_router/ocpp_meter.py` | Reads `meterValue → sampledValue` (and simple `{"soc": ..}` JSON) into fixed units. |
| `edge_router/auth.py` | Charger and site-meter passwords (OCPP 1.6 Security Profile 1) and the command to manage them. |
| `edge_router/tls.py` | TLS for `wss://` and `https://` (Security Profile 2 with `auth.py`), plus development certificates. |
| `edge_router/pricing.py` | CAISO real-time price mode: live price from CAISO OASIS, the offline duck-curve schedule, demo scenarios, and the price → EV budget policy. |
| `edge_router/shelly_modbus.py` | The building CT reading from a Shelly Pro 3EM over Modbus TCP: register decoding, the client, the poller and its dashboard status. |
| `edge_router/config.py` | Loads and strictly validates `config/site_config.json`. |
| `edge_router/sim/chargers.py` | Simulated chargers (with battery physics) and a simulated main-feeder CT clamp. |
| `edge_router/sim/sim_shelly_modbus.py` | A simulated Shelly Pro 3EM serving the meter's Modbus registers on 127.0.0.1:5020. |
| `edge_router/dashboard.py` / `static/dashboard.html` | JSON API and live web dashboard (asyncio HTTP, no web framework). |
| `edge_router/sim/demo.py` | One-process interactive demo: controller + simulated site + dashboard with demo controls. |

Run every command from the repository root: the modules are started with `python -m`,
which needs the root on Python's path.

## Quick start

```bash
python3 -m venv venv
venv/bin/pip install -r requirements-dev.txt

# once: a password for the site meter and each simulated charger (see "Charger authentication")
venv/bin/python -m edge_router.auth add SITE_METER CP_1 CP_2 CP_3 CP_4 CP_5 CP_6 \
    --password-file config/sim_passwords.json

# terminal 1
venv/bin/python -m edge_router.server

# terminal 2
venv/bin/python -m edge_router.sim.chargers --password-file config/sim_passwords.json
```

The simulator starts six chargers and, because `site_config.json` reads the CT from a
Shelly Pro 3EM on `127.0.0.1`, a simulated Shelly on `127.0.0.1:5020` that the server polls
over Modbus TCP (see "Shelly Pro 3EM CT meter"). The chargers boot, accept the 0 W default
for new sessions, and their cars plug in at random moments over the first 20 s:

```
[CP_1 | 15.0% SoC] Default limit for new sessions: 0.0 W
...
[CP_1 | 15.0% SoC] Received limit: 6250.0 W
```

The building's base load is 55 kW, so the EV budget is 80 − 55 = 25 kW. The cars below 30 %
and the car without SoC get 6250 W each, the cars at 48 % and 67 % get 3125 W each, and the
85 % car waits (its 1.0 kW share is under the 1.44 kW minimum). Every 60 s the HVAC
compressor adds 15 kW. The budget then drops to 10 kW within one CT reading: the three
priority cars get 3333 W each and the others pause. When the compressor stops, they all
resume.

Between **16:00 and 21:00 site time** (the PG&E peak window), the budget is capped at
`peak_budget_cap_kw` (5.0 kW): the three priority cars get 1666 W each and the others wait.

At startup the server logs `waiting for the first CT reading` (INFO) until the meter
answers. It warns if no reading has arrived after 15 s, and holds the EVs to the safe
floor as soon as the last reading is older than `ct_meter.stale_after_s` (2 s).

Run the tests (no internet needed; the end-to-end tests use loopback only):

```bash
venv/bin/pytest -q
```

## Live dashboard and interactive demo

```bash
venv/bin/python -m edge_router.sim.demo            # then open http://localhost:8000
venv/bin/python -m edge_router.sim.demo --tls      # chargers on wss:// (needs: python -m edge_router.tls dev-certs, once)
venv/bin/python -m edge_router.sim.demo --offline  # never fetch the live CAISO price
venv/bin/python -m edge_router.sim.demo --simulated-shelly   # pretend Shelly, when the real one is unplugged
venv/bin/python -m edge_router.sim.demo --credentials data/everest_credentials.json   # also let EVerest in
```

`config/site_config.demo.json` names the physical Shelly (`ct_meter.shelly_ip`). When it is
unplugged the router gets no building reading and, by design, holds every car together to
the 2 kW safe floor. `--simulated-shelly` runs the pretend meter on `127.0.0.1:5020`
instead, driven by the dashboard's building-load slider and HVAC button. Between 4 and 9 PM
Pacific the PG&E peak window also caps all cars together at 5 kW; turn it off with the
dashboard's peak toggle to see full charging in the evening.

The demo runs the real controller, ten simulated chargers and a simulated Shelly Pro 3EM
CT meter (Modbus TCP on `127.0.0.1:5020`, polled like the real one) in one process, using
`config/site_config.demo.json`. That file describes a mid-size commercial
building: 480 V 3-phase, a 1200 A main breaker and a 750 kVA transformer (675 kW
continuous at power factor 0.9), a 600 kW limit with a 120 kW safety margin, and 48 A /
208 V chargers (9.984 kW). The page refreshes every second and shows:

* **Demo controls:**
  * the building's non-EV load (0–550 kW)
  * a 150 kW HVAC spike lasting 30 s
  * the PG&E 4–9 PM peak window, which can be forced on or off (PG&E mode)
  * the pricing mode: **PG&E Peak TOU** or **CAISO Real-Time LMP ($/MWh)**
  * a price scenario: **Live Clock**, **Midday Solar Glut (−$12/MWh)** or
    **Evening Spike ($240/MWh)**, to show boosting and throttling at any time of day
    (picking a scenario switches to CAISO mode)
  * **Test Rogue Charger Intrusion**: a real connection attempt as `CP_99` with no
    password. The server refuses it with HTTP 401 and the dashboard flashes the result.
* **Power flow:** grid → main panel → building and EV chargers. A capacity bar shows the
  building load, the EV draw and the 120 kW NEC Safety Reserve against the 600 kW limit.
* **Estimated savings:** this month and this session, and the peak kW shaved right now.
* **Wholesale grid price:** the CAISO price now, where it came from (**CAISO Live**,
  **CAISO Offline Cache** or a demo scenario), the charging response (boost, moderate,
  throttle) and the duck curve with the current price marked. See "CAISO price mode".
* **CT Meter Telemetry (Modbus TCP):** phase A/B/C voltage, current, power and power
  factor from the Shelly Pro 3EM, the total, the poll latency, the age of the last reading
  and the poll counts. When readings stop for more than 2 s, the card raises the **NEC
  625.42 safe-throttle** alarm and the EV budget drops to the safe floor. In the demo,
  **Cut Modbus link** silences the simulated meter to show this; **Restore Modbus link**
  brings it back.
* **Security posture**, measured rather than assumed:
  * **Local PKI CA:** TLS on or off, and the TLS versions chargers actually negotiated
  * **OCPP Auth:** password checking on or off, logins accepted
  * **Air-Gapped CSS:** the served page embeds its CSS and loads nothing from another host
  * intrusions blocked (every refused login, even when the log line is throttled) and
    the latest ones
* **One card per charger:**
  * SoC
  * priority tier
  * allocated limit
  * actual draw
  * status
  * plug-in time
* **Recent warnings and critical alerts.**

The demo controls change only the **simulated building**. The controller sees what the
simulated CT reports, exactly as on a real site. `edge_router.server` serves the same dashboard,
read-only: on a live site the demo endpoints answer 404, so nothing on the network can
fake the building load. The page embeds its CSS and loads nothing from the internet.

With `--tls`, the chargers and the meter connect over `wss://` using the certificates in
`config/tls/`; the demo dashboard stays on `http://localhost`, which only this computer can
reach, so the browser shows no certificate warning.

| Endpoint | Body | |
|---|---|---|
| `GET /` | | The dashboard page. |
| `GET /api/state` | | Site, telemetry, peak window, savings, chargers, alerts (JSON). |
| `POST /api/demo/load` | `{"kw": 420}` | Building non-EV load (demo only). |
| `POST /api/demo/spike` | | 150 kW for 30 s (demo only). |
| `POST /api/demo/toggle-peak` | none, or `{"active": true\|false\|null}` | Flip, force, or (`null`) follow the schedule (demo only). |
| `POST /api/demo/pricing-mode` | `{"mode": "pge_tou"}` or `"caiso_lmp"` | Pricing mode (demo only). |
| `POST /api/demo/price-scenario` | `{"scenario": "live"}`, `"solar_glut"` or `"evening_spike"` | Fixed demo price; any but `live` also selects CAISO mode (demo only). |
| `POST /api/demo/rogue-charger` | | Connect as `CP_99` without credentials; returns what the server answered (demo only). |
| `POST /api/demo/meter-link` | `{"connected": false}` or `true` | Cut or restore the simulated Shelly's Modbus link (demo only). |

POSTs must be `Content-Type: application/json`. The dashboard has no login (chargers do
log in; see "Charger authentication"). It is served over HTTPS when TLS is configured
(see "TLS encryption"). Keep the dashboard port on a trusted network.

### How savings are estimated

Savings are counted only while a peak window is in effect and the CT reading is fresh.
Each cycle compares the measured site load with the load the site **would** have drawn
unmanaged. "Unmanaged" assumes every charging car draws its charger's full rating
(`max_charger_kw`). A car that is full, tapered, or reports that it is not drawing counts
at its actual draw.

* **Demand charge avoided** = (highest 15-minute average peak-window demand unmanaged −
  the same, measured) × `peak_demand_rate_per_kw`.
  * Both maxima are this calendar month's, in site-local time.
  * Demand is averaged per 15-minute clock interval, as PG&E bills it.
  * The interval in progress counts with its average so far.
* **Energy moved off-peak** = kWh the EVs did not draw during the peak ×
  (`peak_energy_rate_per_kwh` − `offpeak_energy_rate_per_kwh`). This assumes that energy
  is delivered later at the off-peak rate.
* **This session** = energy savings since the server started. Demand charges are monthly,
  so they appear only under the month. Each charger card shows its own share, and the
  finished-session log records `peak_shifted_kwh`.
* All dollar amounts are rounded **down** to the cent.
* Savings live in memory, so a restart starts the month's count again.

These are estimates for demonstrating value, **not a bill**. Real demand charges depend on
the rate schedule (e.g. B-19 vs. B-20, seasonal rates, and max-demand charges outside
the peak), and on whether unmanaged cars would really have charged at full power then.

### Rebuilding the dashboard CSS

The dashboard's Tailwind CSS is pre-built and embedded in
`edge_router/static/dashboard.html`, so the page needs no internet and no build step to
run. Rebuild it only after adding Tailwind classes to the page. Download the
[Tailwind v3.4.17 standalone CLI](https://github.com/tailwindlabs/tailwindcss/releases/tag/v3.4.17)
for your platform (no Node.js needed), then, from the repository root:

```bash
./tailwindcss-linux-x64 -c tailwind/tailwind.config.js -i tailwind/tailwind.input.css \
    -o tailwind/dashboard.css --minify
```

Paste the new `tailwind/dashboard.css` over the first `<style>` block in
`dashboard.html` and restart. Don't commit the CLI binary.

### Simulator options

| Option | Effect |
|---|---|
| `--cars CP_1:15,...,CP_5:none,CP_6:85` | Chargers and starting SoC. `none` = a J1772 car that reports no SoC (weighted by kWh delivered). |
| `--building-load-kw 55` | The building's base load. The simulated CT reports the total: base + HVAC + noise + **what the cars draw**. |
| `--hvac-kw 15 --hvac-period 60` | An HVAC compressor that runs 60 s on, 60 s off. |
| `--noise-pct 2` | Each CT reading varies by up to ±2 % of the base load. |
| `--arrival-spread 20` | Cars plug in at random times within 20 s of startup (0 = all at once). |
| `--charger-kw 6.656` | Each charger's hardware rating (defaults from `config/site_config.json`). |
| `--ct-interval 1` | Seconds between CT readings (OCPP site meter). |
| `--ct-source shelly_modbus` | How the CT reading reaches the server (default: `ct_meter.source`). `shelly_modbus` with a loopback `--shelly-ip` runs a simulated Shelly Pro 3EM whose clamps read the building load (no cars) divided by `--ct-scale-factor` (default `ct_meter.scale_factor`); with any other address the physical meter measures the site and no meter is simulated. `ocpp` reports as `SITE_METER` over OCPP. |
| `--shelly-ip 127.0.0.1 --shelly-port 5020` | Where the simulated Shelly listens (defaults from `ct_meter`). |
| `--phase-voltage 120` | The simulated Shelly's line-to-neutral voltage (default: from the service voltage). |
| `--reject-tx CP_2` | CP_2 rejects TxProfile, so the server falls back to ChargePointMaxProfile. |
| `--reject-all CP_2` | CP_2 rejects every profile, so the server sends RemoteStopTransaction and raises a CRITICAL alert. |
| `--ct-dropout-after 10` | The CT goes silent after 10 s; the budget drops to the 2.0 kW floor once the last reading is `stale_after_s` old (2 s for the Shelly, 15 s for an OCPP meter). |
| `--time-scale 600 --battery-kwh 5` | Speeds up charging to watch cars fill up and taper off. |

## EVerest: a real charger program as an outside charger

[EVerest](https://github.com/EVerest) is open-source software that runs *inside* EV
chargers (a Linux Foundation Energy project, started by PIONIX). Its demo images simulate
a charging station and the cars plugged into it, using the same code a real charger runs.
`integrations/everest/` starts one in Docker and connects it to the router's demo over
OCPP 1.6J, so the router controls charger software it did not write, not just its own
simulator.

What runs, all on this computer:

| Part | What it is |
|---|---|
| `manager` container | **The charging station `EVEREST_1`** with two plugs, and **two simulated cars**. Its OCPP module talks to the router. |
| `node-red` container | **The control page**, http://127.0.0.1:1880/ui: buttons that act out what a driver does. |
| `mqtt-server` container | EVerest's internal message bus between those parts. |

On the router's dashboard the station shows as two cards, one per plug:
**`EVEREST_1`** (plug 1) and **`EVEREST_1/2`** (plug 2).

### Run it

Needs Docker (with permission to use it, or `sudo`) and Python 3. From the repository root:

```bash
# Once: give the station a password. Both files are in data/, which git ignores.
venv/bin/python -m edge_router.auth --credentials data/everest_credentials.json \
    add EVEREST_1 --password-file data/everest_password.json

# Terminal 1: the router's demo, letting EVEREST_1 in (no --tls: EVerest is set up for ws://)
venv/bin/python -m edge_router.sim.demo --credentials data/everest_credentials.json --simulated-shelly

# Terminal 2: EVerest
integrations/everest/start.sh
```

The router prints `Also accepting, with their own passwords: EVEREST_1`, and then
`EVEREST_1 connected` once EVerest is up. `start.sh` first stops EVerest's own AC demo
(`everest-ac-demo`) if it is running: that one has no OCPP and holds port 1880.

### Charge a car

On http://127.0.0.1:1880/ui, start with **Connector 2 [Basic Charging]**:

1. **Car Plugin**.
2. Within **30 seconds**, in the **RFID** box: set **connectors** to `2` (which plug the
   card is for, not how many) and press **Swipe RFID**. This is the driver tapping a
   charging card. EVerest will not start without it, and after 30 s it gives up and shows
   **Finishing**. The router accepts every card.
3. The router's card for `EVEREST_1/2` shows a limit and the real draw. EVerest's
   **Max Current** shows the limit the router set, and **Kilowatt** what the car draws.
4. Raise the building load or press the HVAC spike on the router's dashboard: the router
   cuts `EVEREST_1/2`, and EVerest's Kilowatt gauge drops.

**Car unplug** ends the session. **Connector 1 [ISO15118]** uses the digital car-charger
protocol ISO 15118, which needs network settings that host networking (below) does not
give it, so it may not charge here; connector 2 is enough to show the control.

No **SoC** is shown: on AC charging the car only receives "you may draw up to X amps" and
cannot report its battery level, as on most real AC chargers. The router then ranks the
car by kWh delivered.

### How it is wired, and why

| Problem | What `start.sh` / `docker-compose.yml` do |
|---|---|
| EVerest's standard AC demo has no OCPP, so it never contacts any server. | Runs EVerest's OCPP 1.6 setup (`run-sil-ocpp.sh`) instead. |
| The router listens on 127.0.0.1 only; inside a normal container, 127.0.0.1 is the container itself. | The `manager` container uses host networking, so 127.0.0.1 is this computer. The router keeps its loopback-only, password-required setup. |
| EVerest's settings point at another server. | Copies EVerest's own OCPP 1.6 settings out of its image and changes only: the id (`EVEREST_1`), the address (`127.0.0.1:9000/EVEREST_1`), Security Profile 1 (HTTP Basic password over `ws://`) with the password from `data/everest_password.json`, and power and current readings every 5 s. The result is `data/everest_ocpp_config.json`, readable by the owner only. |
| The demo only knows its own simulated chargers' passwords. | `demo --credentials` also accepts the ids in that file; an id that clashes with the demo's own chargers or meter is refused. |
| EVerest's message bus and control page have no password. | Both are published on 127.0.0.1 only, never on the network. |

`TAG` (default `2025.10.0-single-phase`, the everest-demo release this was tested with),
`CHARGER_ID`, `ROUTER` and `PASSWORD_FILE` can be overridden in the environment.

### When it does not work

| Router says | Meaning |
|---|---|
| nothing about `EVEREST_1` | EVerest is not reaching it: `docker logs everest-edge-router-manager-1`. |
| `refused a connection as EVEREST_1 ... unknown id or wrong password` | The router was started without `--credentials data/everest_credentials.json`, or the password changed: rerun `start.sh`. |
| `EVEREST_1 did not answer the site default profile` once after connecting | Harmless: EVerest ignores requests until it has introduced itself (BootNotification); the router retries. |
| cards say **no recent reading**, status **Finishing** | No session started: swipe RFID within 30 s of plugging in. |
| plug **EVSE paused**, limit 0 W | The router has no power to give: an unreachable Shelly (use `--simulated-shelly`) or the PG&E peak cap. |

## How a cycle decides power

1. **Measure the other loads.** With the Shelly (the shipped setting) the scaled clamp
   reading is the building alone, so it *is* the other loads (see "Scale factor" under
   the Shelly section). With the OCPP site meter, the CT clamp on the main feeder
   measures the whole site, **EVs included**. So: *other loads = CT reading − what the EVs drew at that instant*.
   The CT and the chargers report at different moments, so each car's draw is paired
   with the CT reading by time and bounded from below and above:
   * The car's last power reading at or before the CT reading is used. With none, the
     car counts as 0, because a car that only started afterwards is not in that reading.
   * A lower reading just afterwards is used instead (the car may have stopped by
     itself), unless a new limit was accepted in between. In that case the drop is the
     server's own cut, which the CT reading predates.
   * The value is capped by the limit in force at that instant. A car still ramping down
     after a cut only counts its new limit. With no known limit, it is capped at
     `max_charger_kw`, so a garbage value such as 1e9 W can't wipe out the other loads.
   * A car whose charger reports SuspendedEV/SuspendedEVSE counts as 0.
   * **The upper bound.** Right after a limit change, a car may or may not have followed
     yet, so its draw lies between its last reading and its new limit. That window is the
     J1772 response time (5 s) plus one meter-sample interval.

   The other loads are therefore known to lie in a band. The previous estimate is kept,
   **clamped into that band**:
   * A CT rise fully explained by our own raise changes nothing. Without this, the server
     would mistake its own raise for building load and cut the cars, and they would flip
     on and off every cycle.
   * A CT move the cars cannot explain moves the estimate at once.
   * When all readings are current, the band is a single value, so the estimate is exact
     with no lag.
   * A charger that never reports power stops widening the band once that window
     passes, so it cannot hide a real load increase. Its draw then counts as other load,
     which is the safe side.

   The result is rounded **up** to whole watts.
2. **Building budget** = `panel_limit_kw − other loads − safety_margin_kw`, never negative,
   rounded **down** to whole watts.
3. **Bad CT data.**
   * No reading yet, or one older than `stale_after_s` (15 s): the budget is held at
     `stale_floor_kw` (2.0 kW). That is neither 0 W, which can fault EVs, nor full power,
     which can trip breakers.
   * A **negative** reading means the clamp is installed backwards (or the site is
     exporting). Trusting it would hand the EVs the whole panel, so the budget is 0 and a
     CRITICAL alert is logged.
4. **Caps.** A live grid signal (`grid_signal_cap_kw`, no older than `max_age_s`) caps
   the budget. Without one, in CAISO price mode the wholesale price sets the cap (see
   "CAISO price mode"); otherwise the tariff `peak_windows` apply with
   `peak_budget_cap_kw`. The lower of the budget and the cap is used, so a cheap price can
   never raise the budget above what the building allows.
5. **Reserved power.** A charger that disconnects mid-session keeps its last limit
   reserved, because its profile is still in force on the charger. That lasts until it
   reconnects or `offline_session_timeout_s` passes. A charger that refused every limit
   has `max_charger_kw` reserved until its transaction stops.
6. **Priority.** If the car reports SoC: below 30 % → 3.0, below 80 % → 1.5, below 100 % →
   0.5, full → 0. If it reports no SoC: kWh delivered this session below 10 → 3.0,
   10–30 → 1.5, above 30 → 0.5.
7. **Split.** The budget is shared by weight in **exact integer watts** (with 208 V
   line-to-line chargers, under a per-conductor limit too: see "Phase-pair balancing"). Weights are
   Python `Fraction`s, so no binary floating-point error enters a share, and every share
   is rounded down. No car gets more than `max_charger_kw`, and any excess is
   redistributed. A share below `min_charger_kw` becomes 0 W and its power goes to the
   others, lowest priority first. Between equal weights it is first come, first served:
   the car that plugged in first keeps charging, and the choice does not flip between
   cycles.
8. **Taper reclaim.** A car that has been allowed to charge for `taper_grace_s` but
   draws under `taper_threshold_w` is capped at `min_charger_kw`. The freed power goes
   to the other cars, and the car gets its full share back as soon as it draws again.

## Phase-pair balancing (208 V line-to-line)

On a 3-phase 208Y/120 V service, a 208 V charger is wired across two of the three
conductors (L1-L2, L2-L3 or L3-L1) and draws the same current on both. Breakers trip per
conductor, so a site can overload L1 while the total kW is fine: ten chargers all on
L1-L2 draw 480 A on L1 and L2 and nothing on L3. The router therefore holds **every
conductor** to its own limit, as well as holding the total EV power to the budget.

* **When it applies.** `electrical_service.phases` is 3 and `chargers.voltage_v` equals
  `electrical_service.voltage_v` (the shipped site: 208 V chargers on 208 V service).
  Anywhere else, e.g. the demo's 208 V chargers behind a step-down transformer on a 480 V
  service, the CT and the main breaker do not see the chargers' conductors, so only the
  total kW is managed, exactly as before.
* **Limit per conductor:** `main_breaker_a × 0.8` (the NEC's 125 % rule for continuous
  loads; × 1.0 for a 100 %-rated breaker), or the transformer's full-load current if that
  is lower. 400 A breaker → **320 A** on each of L1, L2, L3.
* **Which pair each charger is on:** `chargers.phase_pairs`, e.g.
  `{"CP_1": "L1-L2", "CP_2": "L2-L3", "CP_3": "L3-L1"}`. A charger not listed (or listed
  as `null`) is **assumed** to follow the usual rotation by the number at the end of its
  id: CP_1 → L1-L2, CP_2 → L2-L3, CP_3 → L3-L1, CP_4 → L1-L2, and so on. The assumption
  is logged once per charger. It never depends on connection order, so it does not change
  across restarts. Listing pairs on a site where balancing does not apply is a config
  error.
* **Non-EV current on each conductor**, at the last CT reading:
  * the OCPP site meter's `Current.Import` for L1, L2 and L3, minus the cars' own current
    on each conductor (their lower bound, so the building is never under-counted);
  * a Shelly with `scale_factor` 1 (clamps on all three conductors): its own per-phase
    currents;
  * a **scaled** Shelly (the desk demo: one clamp × 300), or a meter without per-phase
    current: the non-EV kW spread evenly, as a balanced load at the worst power factor.
    A desk clamp's own phase says nothing about how the building is spread, so it can't
    starve one pair;
  * no usable reading: 0 A. The budget is then the safe floor, far below any limit.
* **Allocation.** Each charger's current, its watts ÷ the charger voltage, counts on
  **both** of its conductors. The split is weighted max-min fair ("water-filling"):
  * every car rises in proportion to its priority weight until it reaches its cap, the
    total budget runs out, or one of its conductors is full;
  * a full conductor holds back only the cars on it, and the rest keep rising. A load on
    L1 alone caps the L1-L2 and L3-L1 chargers, while L2-L3 chargers keep full power;
  * a car whose share falls below `min_charger_kw` sits out, lowest priority first, and
    the others are re-shared.

  With room on every conductor, the result is identical to the split without phases.
* **The same safety rules as the total.** Raises are only granted from headroom on
  **both** conductors while every other car may still draw its committed limit. Cuts go
  out at once. A small cut is only held back if its conductors stay within their limit.
  An offline or uncontrollable car's reserve counts on its own two conductors.
* **Visibility.** A conductor that holds cars back is logged once per episode. The
  dashboard's `/api/state` has a `phases` section (building, EV and total amps per
  conductor, and the limit), and each charger card has its `phase_pair`.

## Throttling sharply without tripping a breaker

* **New cars start at 0 W.** When a charger boots or connects, the server installs a
  **TxDefaultProfile on connector 0 at 0 W**: every new session starts there, not at the
  charger's full hardware default. Plugging in triggers an immediate cycle, so the car
  gets its own limit within milliseconds. Without this, cars arriving together would all
  draw full power before their first limit arrived. In testing, six cars at once pushed
  the site 9 kW over the panel limit. The default has its own profile id and stack
  level, so it never replaces a per-car profile.
* **Cuts are immediate.** A cut is sent on the cycle it is computed, to all chargers in
  parallel. A charger still answering a previous message gets it on the next cycle;
  meanwhile, its old limit stays counted as committed. The only exception is cuts too
  small for the CT to resolve (below its accuracy, `ct_accuracy_pct`): they may be held,
  smallest first, as long as the total held across the **whole site** stays within that
  accuracy (800 W here). Anything bigger goes out at once, including any cut that stops a
  car. Otherwise every charger would get a message on every reading, chasing
  measurement noise.
* **Raises only from real headroom.** A charger only lowers its draw once it has
  accepted a new limit. Until then, each car is counted at its *committed* power: its
  accepted limit, any higher limit still in flight, or one that was sent and never
  answered. An unknown car counts as `max_charger_kw`. Raises are granted, highest
  priority first, only from headroom that exists while every car still draws its
  committed power. Moving power from car A to car B therefore takes two cycles: A's
  cut, then B's raise once A has confirmed. At no point can the worst case exceed the
  budget, plus at most the small cuts held within CT accuracy (below). The tests check this property over 20,000 random situations and through
  300 cycles of a busy site.
* **No waiting when the site is over.** A CT reading above `panel_limit_kw −
  safety_margin_kw` starts a cycle immediately instead of waiting for the next one.
  In the end-to-end stress test, the building load jumped randomly every 0.4 s. The
  overshoot never exceeded the size of the jump itself (the part no controller can
  prevent), and it lasted at most one car-reading interval. That's the case where a
  building jump coincides with one of the server's own raises and can't be told apart
  until the cars' next reading.
* **Less network chatter, safely.** A raise smaller than `min_increase_w` (100 W) is not
  sent, because holding the lower value is always safe. Small cuts follow the site-wide
  accuracy rule above. Unchanged limits are refreshed every `profile_refresh_s` (30 s).
  On the reference site with a noisy CT, this halved the limit messages, with no on/off
  flapping.
* **Sizing the safety margin.** A load that switches on between two CT readings
  overshoots by its own size before any controller can react. So `safety_margin_kw`
  must be at least the **largest single load step** (here, the 15 kW HVAC compressor)
  plus CT noise and accuracy. With a 10 kW margin and a 15 kW compressor, testing showed
  the site reaching 102.4 kW for one second. With 20 kW, it never passed 95 kW.
* **Fresh readings.** After each boot, the server sets the charger's
  `MeterValueSampleInterval` and `MeterValuesSampledData` (standard OCPP 1.6 keys), so
  power readings arrive often enough to pair with the CT. If a charger cannot sample
  SoC, the server asks again without it.
* **One message at a time.** Each charger has at most one of the server's CALLs
  outstanding, as OCPP-J requires.

## Sending limits, and what happens when a charger refuses

* A car with a transaction gets a **TxProfile** (with its `transactionId`). A car without
  a transaction gets a **TxDefaultProfile**. Limits are whole watts, rounded down.
* **Rejected** (or `NotSupported`, or a CALLERROR): the server retries once with a
  **ChargePointMaxProfile** (connector 0, stackLevel 0, Absolute). If it is accepted, that
  charger is limited through ChargePointMax from then on, until it reboots.
* **Still rejected**: the server sends **RemoteStopTransaction** and logs a `CRITICAL ALERT`.
  If there is no transaction to stop, or the stop is refused, the alert says manual
  intervention is required.
* **No answer** within `call_timeout_s` is not treated as a refusal. The limit is retried
  next cycle, and is counted as possibly in force in the meantime.
* **Accepted but ignored.** A charger that accepts a limit but still draws more than it
  10 s later (SAE J1772 gives the car 5 s to follow) is logged as an error once. The site
  stays protected, because its excess shows up in the CT reading as other load.

## CAISO price mode

`pricing.mode: "caiso_lmp"` (or the dashboard's demo switch) makes the EV budget follow
the CAISO real-time locational marginal price at one pricing node (`pricing.caiso_node`,
default the NP15 trading hub, which covers PG&E territory), instead of the PG&E peak
windows:

| Price ($/MWh) | Response | EV budget cap |
|---|---|---|
| ≤ `boost_below_usd_per_mwh` (20) | **Boost**: midday solar oversupply | none: all the building headroom |
| between | **Moderate** | falls linearly from the usable capacity to `peak_budget_cap_kw` |
| ≥ `throttle_above_usd_per_mwh` (150) | **Throttle**: evening ramp, scarcity | `peak_budget_cap_kw` |

The price only ever lowers the budget: the building load, the NEC safety reserve, the
stale-telemetry floor and a live grid signal all apply first.

Where the price comes from:

1. **A demo scenario**, when one is selected (demo only).
2. **CAISO Live:** with `pricing.live_fetch: true`, the latest 5-minute real-time price
   from CAISO's public OASIS API, every `poll_interval_s` (at least 30 s). The fetch runs
   in a background thread with a timeout, so a slow network never delays the controller.
3. **CAISO Offline Cache:** after any failed fetch (no internet, CAISO down, bad data),
   or when the last live price is older than `max_age_s`, a built-in, representative
   California duck-curve schedule by time of day. It is not today's real price; it keeps
   the behaviour sensible (cheap midday, expensive evening) with no internet. The
   dashboard says which source is in use.

The shipped `site_config.json` keeps PG&E mode with `live_fetch: false`, so a production
router makes no internet connections unless you turn it on. The demo config fetches live
prices and falls back on its own when the Wi-Fi is off.

## Shelly Pro 3EM CT meter (Modbus TCP)

With `ct_meter.source: "shelly_modbus"` (the shipped setting), the CT reading comes from
a Shelly Pro 3EM polled over Modbus TCP every `poll_interval_s` (0.5 s), instead of from
a site meter sending OCPP MeterValues. One source at a time: in this mode MeterValues
from `SITE_METER` are ignored, with one warning.

**Scale factor: the clamps measure part of the building.** The Shelly's CTs are not on
the utility feed and do not set the panel or grid capacity (that is `site.panel_limit_kw`).
They sit on circuits that are a sample of the building, so:

* *building load = clamp reading × `ct_meter.scale_factor`* (300: a commercial building
  about 300 times the clamped circuits; 0.2 kW on the clamps = a 60 kW building);
* the EV chargers are **not** on the clamped circuits, so the scaled reading *is* the
  other loads: nothing is subtracted for the cars;
* *site load = building load + the cars' own recent power readings*, which is what the
  over-panel alert and the dashboard's site total use.

The dashboard card shows both the raw clamp kW (per phase and total) and the scaled
building load. The OCPP site meter is never scaled: it is on the main feeder and
measures the whole site, cars included (see "How a cycle decides power").

**What is read.** Input registers (function code 4) of the meter's EM block, from the
Shelly API documentation: total active power at 31013 (the CT reading the budget uses),
total current and apparent power, and per phase A/B/C (31020 / 31040 / 31060) voltage,
current, active power, apparent power and power factor, plus the meter's error flags.
Four requests per poll, documented registers only. Two details the documentation leaves
open are taken from the meter's own answers:
* **Float word order:** only one order yields a plausible mains voltage, and the meter is
  powered from phase A, so a working meter always shows one. The first reading decides.
* **Address base:** 31000 is tried first; if the meter refuses it as an illegal address,
  the same block is read at 1000 (the numbering in Shelly's own `modbus_cli` example).
The dashboard shows what was detected ("input regs 31000+ · float32 low word first").

**Safe-throttle (NEC 625.42).** A reading is discarded if it fails a check: a phase
meter-error flag, a non-finite number, or a voltage, current or power that no real
service produces. A reply that doesn't match its request (transaction id, protocol,
function, length) is discarded too, and the connection is dropped. A discarded reading
counts as no reading. Once the last good reading is older than `stale_after_s` (2 s), the
EV budget drops to `telemetry.stale_floor_kw`. A timer armed by each reading wakes the
allocation loop the moment that happens, rather than at the next 2 s cycle. While
telemetry is stale, cuts are no longer held back as "within CT accuracy": the floor is
enforced to the watt. Readings that come back restore the normal budget on the next
cycle.

**Security.** Modbus TCP has no login and no encryption, and the Shelly answers any
client that reaches port 502. So:
* `shelly_ip` must be an IP address on a private network, link-local or loopback. Public
  addresses and host names (DNS would decide which device is trusted) are refused at
  startup. The client also checks the connected peer is that address.
* Put the meter and the router on their own VLAN or behind a firewall rule, so nothing
  else can reach the meter's port 502.
* The simulator listens on loopback only and accepts connections from an allowlist of
  source addresses (default: this machine), closing anything else unanswered.

**The simulator.** `python -m edge_router.sim.sim_shelly_modbus` serves the same
registers on `127.0.0.1:5020` (port 5020, not 502, so no root is needed). It simulates a
fixed building load (`--load-kw`, `--noise-pct`), which its clamps read divided by
`--scale-factor` (default `ct_meter.scale_factor`), and can go silent with
`--dropout-after`. The charger simulator and the demo start one by themselves when
`shelly_ip` is a loopback address; its clamps read the simulated building (no cars)
divided by the scale factor, so the router's scaled reading matches the building.

**Moving to the physical meter.** `ct_meter.port: null` means 5020 on loopback and the
standard 502 anywhere else, so switching takes one change:

1. On the Shelly, enable the Modbus TCP server (off by default since firmware 2.2.2):
   `curl -X POST -d '{"id":1,"method":"Modbus.SetConfig","params":{"config":{"enable":true}}}' http://192.168.33.2/rpc`
2. Give the meter a fixed address (static IP or DHCP reservation).
3. In `config/site_config.json`, set `ct_meter.shelly_ip` to that address
   (`"127.0.0.1"` → `"192.168.33.2"`), and restart the server.
4. Check the dashboard card: **Physical meter · 192.168.33.2:502**, **Live**, three
   plausible phase voltages, and the detected register base and word order. Unplug the
   meter's network cable: within about 2 s the card shows the safe-throttle alarm and
   the EV budget drops to the floor.
5. Clamp the CTs on building circuits that **do not feed the chargers**, and set
   `ct_meter.scale_factor` to how many times larger the whole building's load is than
   those circuits (300 shipped). Check the CT rating on the clamps: the readings are
   only good up to that current per phase.

## Charger authentication

Every charger and the site meter must log in when they connect (OCPP 1.6 Security
Profile 1: HTTP Basic auth). The username is the charge point id, the last part of the
URL it connects to, e.g. `ws://host:9000/CP_1`. The password is the charger's own
`AuthorizationKey`, 16 to 40 characters. The server refuses a connection during the
handshake, before the controller sees it, if:

* there are no credentials, or the header is malformed
* the id is unknown or the password is wrong
* the username is not the id in the URL (one charger's password can't be used as another)

So nothing on the network can connect as `SITE_METER` and feed the controller false
readings, or take over a real charger's connection by connecting with its id. Refusals
are logged as warnings, at most once a minute per client address, so a flood of bad
logins can't bury real alerts.

The server stores only a salted **scrypt** hash of each password, in
`config/credentials.json` (git-ignored, readable by its owner only). Manage it with:

```bash
venv/bin/python -m edge_router.auth add CP_7              # random password, printed once
venv/bin/python -m edge_router.auth add CP_7 --prompt     # type the password the charger already has
venv/bin/python -m edge_router.auth add CP_7 --replace    # new password for an existing id
venv/bin/python -m edge_router.auth remove CP_7
venv/bin/python -m edge_router.auth list
```

Enter the password in the charger's setup (its OCPP `AuthorizationKey`, or the
"password" field next to the central-system URL). Restart the server after changing the
file: it is read once at startup. A removed charger that is still connected stays
connected until it reconnects or the server restarts.

New **cars** need nothing: they plug into a charger, and only chargers connect to the
server. A new **charger** must be added before it can connect. Until then it is refused
and never controlled, so it draws its full hardware rating, unmanaged, if its own
default allows charging. Add chargers before they are put into service.

* **Startup.** The server will not start if `server.credentials_path` names a missing or
  damaged file, and it warns if the site meter has no password (the EV budget would stay
  at the safe floor). `credentials_path: null` turns authentication off; the config
  refuses that unless `server.host` is a loopback address.
* **The demo** creates random passwords in memory at startup, so its simulated chargers
  log in too.
* **Encryption.** Passwords are only private when TLS is on (next section). Without it
  they cross the network in plain text, so the config refuses to run without TLS unless
  the server listens on loopback only.
* `config/sim_passwords.json` holds plain-text passwords for the simulators. Never
  create one on a real site.

## TLS encryption (wss:// and https://)

With TLS on, chargers connect to `wss://` and the dashboard is served over `https://`,
using the same certificate. Together with the passwords above, this is OCPP 1.6
Security Profile 2:

* **Encrypted.** Passwords, readings and limits can't be read or changed on the network.
  The TLS handshake completes before a charger sends its password.
* **The server proves who it is.** Each charger checks the server's certificate against
  the certificate authority (CA) it was told to trust, so nothing can pose as the server.
* **TLS 1.2 or newer only**, as the OCPP 1.6 security whitepaper requires. Plain `ws://`
  and `http://` connections to a TLS port are refused before any password is checked.

TLS is required whenever `server.host` is not a loopback address; the config refuses to
load otherwise. On loopback (the shipped configs) it is optional and off.

**Certificates.** On a real site, use a certificate from your organization's CA for the
exact name or IP address the chargers connect to, and load that CA into each charger as
its CSMS root certificate. For development and testing, make a private CA:

```bash
venv/bin/python -m edge_router.tls dev-certs                          # config/tls/, for localhost
venv/bin/python -m edge_router.tls dev-certs --host 192.168.1.20 --host gw.site.local --force
```

This writes `config/tls/` (git-ignored): `ca.pem` to load into the chargers,
`server.pem` and `server.key` for the server, and `ca.key`, the CA's private key, which
can sign certificates the chargers would trust: keep it private. Then set:

```json
"tls_cert_path": "tls/server.pem",
"tls_key_path": "tls/server.key"
```

To run the simulator against it (the server's `host` must be a name or address in the
certificate):

```bash
venv/bin/python -m edge_router.sim.chargers --url wss://localhost:9000 \
    --ca-file config/tls/ca.pem --password-file config/sim_passwords.json
```

* The server won't start if the certificate or key is missing, unreadable or doesn't
  match, and warns if the key file can be read by other users.
* A browser shows a warning for the dashboard unless it trusts the CA. With a
  development CA, either import `ca.pem` into the browser or accept the warning.
* Certificates expire (development ones after 825 days). Renew before then: an expired
  certificate stops every charger from connecting. Restart the server after replacing it.
* **Still to do:** the dashboard has no login. TLS encrypts it but doesn't control who
  can view it, so keep its port on a trusted network or behind a login proxy.

## Sessions

A session runs from plug-in to unplug (`Available`). Plug-in is detected from
`StatusNotification` Preparing/Charging/SuspendedEV/SuspendedEVSE, `StartTransaction`, a
first SoC reading, or `MeterValues` for a running transaction the server had not seen.
For each session, the server tracks plug-in time, duration, transaction start/stop,
kWh delivered (from `meterStart`/`Energy.Active.Import.Register`/`meterStop`) and start
and end SoC. Each finished session is appended as one JSON line to `session_log_path`.

## Configuration (`config/site_config.json`)

Every key is required, except the three tariff rates. Give all three or none; without
them, savings are shown in kW and kWh only. An unknown key, a wrong type or an
out-of-range value stops the server at startup with a message naming the key. The rate
bounds catch cents typed as dollars.

| Key | Default | Meaning |
|---|---|---|
| `site.panel_limit_kw` | 100.0 | Most the whole site may draw **continuously**. Checked against `electrical_service`. |
| `site.safety_margin_kw` | 20.0 | Kept free below the limit (usable: 80 kW). At least the largest load step + CT accuracy. |
| `site.site_meter_id` | `SITE_METER` | Connection id of the main-feeder CT meter when `ct_meter.source` is `ocpp`. |
| `site.timezone` | `America/Los_Angeles` | Site time for the peak windows (DST handled). |
| `electrical_service.voltage_v` / `phases` | 208 / 3 | The service. |
| `electrical_service.main_breaker_a` | 400 | Main breaker rating. |
| `electrical_service.breaker_100_percent_rated` | false | A standard breaker carries 80 % continuously; a 100 %-rated one carries 100 %. |
| `electrical_service.transformer_kva` | 150 | Utility transformer. |
| `electrical_service.min_power_factor` | 0.9 | Worst expected power factor: breakers limit current (kVA); the CT reports kW. |
| `chargers.voltage_v` / `max_current_a` | 208 / 32 | Charger supply and rating; `max_charger_kw` may not exceed their product. |
| `chargers.max_charger_kw` | 6.656 | Most one car may get (32 A × 208 V). |
| `chargers.min_charger_kw` | 1.44 | Smallest limit sent other than 0. Must be ≥ 6 A × `voltage_v` (SAE J1772). |
| `chargers.min_increase_w` | 100.0 | Raises smaller than this are not sent (cuts always are). |
| `chargers.taper_threshold_w` | 100.0 | Below this measured draw, a car counts as tapered. |
| `chargers.taper_grace_s` | 30.0 | Ramp-up time before a car can count as tapered. |
| `chargers.offline_session_timeout_s` | 300.0 | How long an offline charger's limit stays reserved. |
| `chargers.phase_pairs` (optional) | `{}` | Charger id → `"L1-L2"`, `"L2-L3"` or `"L3-L1"`: the conductors each 208 V charger is wired across. Unlisted chargers are assumed to rotate by id number. Only for line-to-line chargers on a 3-phase service (see "Phase-pair balancing"). |
| `telemetry.stale_after_s` | 15.0 | OCPP site meter: CT reading age after which the budget drops to the floor. |
| `telemetry.stale_floor_kw` | 2.0 | Total EV budget on stale telemetry (~9.6 A at 208 V). |
| `telemetry.ct_accuracy_pct` | 1.0 | The CT meter's accuracy class. Cuts within it may be held, site-wide (800 W here). |
| `tariff.peak_windows` | 16:00–21:00 | Daily windows, site time; `end` < `start` wraps past midnight. |
| `tariff.peak_budget_cap_kw` | 5.0 | EV budget cap inside a peak window. |
| `tariff.peak_demand_rate_per_kw` | 25.0 | *Optional.* $ per kW of monthly peak-window demand (0–200). |
| `tariff.peak_energy_rate_per_kwh` | 0.42 | *Optional.* $ per kWh inside a peak window (0–5). |
| `tariff.offpeak_energy_rate_per_kwh` | 0.18 | *Optional.* $ per kWh outside it; not above the peak rate. |
| `grid_signal.enabled` | false | Run the grid signal poller. |
| `grid_signal.poll_interval_s` | 60.0 | Seconds between polls. |
| `grid_signal.max_age_s` | 300.0 | Older signals are ignored (tariff windows apply). |
| `pricing.mode` | `pge_tou` | `pge_tou`: PG&E peak windows cap the EV budget. `caiso_lmp`: the CAISO real-time price does (see "CAISO price mode"). |
| `pricing.caiso_node` | `TH_NP15_GEN-APND` | CAISO pricing node (letters, digits, `_`, `-`). |
| `pricing.live_fetch` | false | Fetch the live price from CAISO OASIS. `false`: never go online; use the built-in schedule. |
| `pricing.poll_interval_s` | 300.0 | Seconds between fetches (at least 30: CAISO refuses clients that poll too often). |
| `pricing.max_age_s` | 900.0 | An older live price is replaced by the built-in schedule; above `poll_interval_s`. |
| `pricing.boost_below_usd_per_mwh` | 20.0 | At or below: no price cap. |
| `pricing.throttle_above_usd_per_mwh` | 150.0 | At or above: `peak_budget_cap_kw`. Above the boost price. |
| `ct_meter.source` | `shelly_modbus` | Where the CT reading comes from: `shelly_modbus` (a Shelly Pro 3EM over Modbus TCP) or `ocpp` (MeterValues from `site.site_meter_id`). |
| `ct_meter.shelly_ip` | `127.0.0.1` | The Shelly's IP address: private, link-local or loopback, never a host name. `127.0.0.1` = the simulator. |
| `ct_meter.port` | `null` | Modbus TCP port. `null`: 5020 on loopback (the simulator, no root needed), 502 otherwise. |
| `ct_meter.unit_id` | 1 | Modbus unit id sent with each request. |
| `ct_meter.poll_interval_s` | 0.5 | Seconds between polls (at least 0.1, below `stale_after_s`). |
| `ct_meter.timeout_s` | 1.0 | Most one poll may take, connecting included (below `stale_after_s`). |
| `ct_meter.scale_factor` | 300.0 | Shelly only: the clamps measure part of the building; reading × this = the building's load (EVs excluded). Above 0, at most 10000. The OCPP site meter is never scaled. |
| `ct_meter.stale_after_s` | 2.0 | Shelly: reading age after which the EV budget drops to `telemetry.stale_floor_kw` (NEC 625.42 safe-throttle). At most 60. |
| `server.host` / `server.port` | localhost / 9000 | Where the server listens. |
| `server.dashboard_port` | 8000 | Dashboard and JSON API (same host); must differ from `port`. |
| `server.allocation_interval_s` | 2.0 | Seconds between allocation cycles. |
| `server.profile_refresh_s` | 30.0 | Re-send an unchanged limit this often. |
| `server.call_timeout_s` | 10.0 | Wait this long for a charger's reply. |
| `server.meter_sample_interval_s` | 5 | `MeterValueSampleInterval` pushed to chargers (whole seconds, below `stale_after_s`). |
| `server.session_log_path` | `../data/sessions.jsonl` | Finished-session log (relative to the config file, so `data/sessions.jsonl` in the repository); `null` to disable. |
| `server.credentials_path` | `credentials.json` | Charger and site-meter password hashes (relative to the config file). `null` turns authentication off, allowed only when `host` is a loopback address. |
| `server.tls_cert_path` / `tls_key_path` | `null` | TLS certificate and private key, PEM (relative to the config file). Both or neither; required unless `host` is a loopback address. |

## Codes, standards and policies this design assumes

This is engineering guidance, not legal advice. The authority having jurisdiction
(AHJ), the utility and a licensed electrician decide what applies to a given site.

* **EV charging is a continuous load (NEC Article 625).** A standard (non-100 %-rated)
  breaker may carry at most 80 % of its rating continuously. The config enforces this:
  `panel_limit_kw` may not exceed the service's continuous capacity, computed from
  `electrical_service`.
* **Load management (NEC 625.42, Article 750).** The NEC allows an automatic load
  management system to limit the EV load used in service and feeder calculations. The
  AHJ may require the system to be listed. UL 916 covers energy management equipment,
  and the chargers themselves are typically listed to UL 2594. A load manager that loses
  its measurement must fail safe: with no CT reading for `ct_meter.stale_after_s` (2 s),
  this one holds the EVs to `stale_floor_kw` until readings return.
* **SAE J1772.** The minimum pilot current is 6 A. The config refuses a `min_charger_kw`
  below 6 A at the chargers' voltage. An EV has 5 s to follow a new pilot. That is why
  overdraw is only reported after 10 s, and why the other-loads band (above) stays open
  for 5 s plus one meter sample.
* **Selling energy by the kWh.** Selling energy by the kWh needs type-approved EVSE metering
  (NIST Handbook 44, §3.40 "Electric Vehicle Fueling Systems"; enforced in California by
  the Division of Measurement Standards). The kWh this router records come from charger
  telemetry for load management. **Do not bill from them.**
* **Privacy.** `data/sessions.jsonl` contains `idTag`s and plug-in times, which can identify
  drivers. Under California's CCPA/CPRA, that log needs a retention and access policy.
* **Utility tariffs.** The PG&E peak window (16:00–21:00) is configuration. Check it
  against the site's actual rate schedule.

## Assumptions and limits

* **Where the CT is decides the math.** The OCPP site meter must be on the main feeder,
  upstream of the chargers, so it measures the EVs too (their draw is subtracted). The
  Shelly must be on building circuits that do **not** feed the chargers (nothing is
  subtracted; the reading is scaled by `ct_meter.scale_factor`). A Shelly clamp that
  saw the chargers would count their draw as building load: safe, but it wastes capacity.
  The scaled reading is only as good as the factor: if the rest of the building does not
  move with the clamped circuits, the estimate is off by the difference.
* **Phase-pair balancing applies only to line-to-line chargers on the measured service.**
  On a 208Y/120 V service with 208 V chargers, each charger sits across L1-L2, L2-L3 or
  L3-L1, and every conductor is held to 80 % of the main breaker's rating (see
  "Phase-pair balancing"). On other sites, such as the demo's 208 V chargers behind a
  transformer on a 480 V service, only the total kW is managed: size `safety_margin_kw`
  for the worst imbalance there.
* **A charger's phase pair is assumed unless configured.** A charger missing from
  `chargers.phase_pairs` is assumed to follow the installer rotation by the number in
  its id (a warning is logged once). If the real wiring differs, the wrong conductors are
  protected. Enter the actual wiring for a real installation.
* **Per-conductor current is added arithmetically.** A charger's current is counted in
  full on both of its conductors. On a balanced 3-phase load the real line current is
  only √3/2 ≈ 87 % of that, so the limit errs on the safe side by up to about 15 %.
* **On-site generation (solar) is not supported.** A negative CT reading is treated as a
  fault (EV budget 0), as described above.
* **The grid signal poller is a stub.** It makes no network call and reports "no signal",
  so the tariff windows apply. To use a real signal, give `grid_signal_poller` an async
  `fetch` that returns a cap in kW (or `None`), or construct `CentralSystem` with
  `grid_signal_cap_kw=`.
* **Every `idTag` is accepted.** Driver authorization is outside this router's scope.
* **Limits are sent in watts** (`chargingRateUnit: "W"`). Some AC chargers only accept
  amps. Such a charger would reject the profile, which triggers the fallback and
  escalation path above.
* **A charger's limit is unknown until it accepts one.** Until then, it is counted at
  `max_charger_kw`. A charger whose hardware default is higher draws more until its first
  limit lands, normally within one cycle. Its excess shows up in the CT reading.
* **State is in memory and the server is a single process.** After a restart, running
  transactions are adopted from the chargers' next `MeterValues` (OCPP chargers include
  the `transactionId`), and new plug-ins are picked up from `StatusNotification`.
