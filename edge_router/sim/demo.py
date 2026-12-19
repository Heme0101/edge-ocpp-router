"""Interactive demo: the real controller, simulated chargers and CT meter, and the live
dashboard with demo controls, all in one process.

    python -m edge_router.sim.demo          then open http://localhost:8000
    python -m edge_router.sim.demo --tls    chargers connect over wss:// with the
                                            certificates in config/tls/ (make them once
                                            with: python -m edge_router.tls dev-certs)
    python -m edge_router.sim.demo --credentials data/everest_credentials.json
                                            also let in chargers from outside the demo
                                            (e.g. EVerest in Docker), each with its own
                                            password from python -m edge_router.auth add
    python -m edge_router.sim.demo --simulated-shelly
                                            use the simulated Shelly on 127.0.0.1 even
                                            when the config names a physical one (e.g.
                                            the real meter is unplugged)

The dashboard's controls change the SIMULATED building: the base (non-EV) load, a
temporary HVAC spike, and the tariff peak window. With a physical Shelly (a non-loopback
ct_meter.shelly_ip) the real clamps measure the building, so the base load does nothing,
and the HVAC spike is added on top of the meter's scaled reading. The controller is not told about any
of it directly; it sees only what the simulated CT meter reports, exactly as on a real
site, and throttles the chargers from that.

They also switch the pricing mode (PG&E peak windows or the CAISO wholesale price),
pick a fixed price scenario, and run an intrusion test: a real connection attempt as a
charger with no credentials, which the server must refuse with HTTP 401.

The CT reading comes the way ct_meter in the config says. The demo config reads a Shelly
Pro 3EM over Modbus TCP on 127.0.0.1, so the demo runs a simulated one there (port 5020)
and the controller polls it like the physical meter; "Cut Modbus link" stops its answers
to show the safe-throttle fallback. With ct_meter.source "ocpp" the simulated meter
reports over OCPP instead.

The default site (site_config.demo.json) is a mid-size commercial building: 480 V
3-phase, 1200 A main breaker, 750 kVA transformer (675 kW continuous at power factor
0.9), a 600 kW limit with a 120 kW safety margin, and ten 48 A / 208 V chargers.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import math
import time

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidHandshake, InvalidStatus

from edge_router import auth, dashboard, gateway, pricing, server, shelly_modbus, tls
from edge_router.config import CONFIG_DIR, DEMO_CONFIG_PATH, ConfigError, is_loopback_host, load_site_config
from edge_router.sim.chargers import SimCharger, SimSiteMeter, parse_cars, tls_args
from edge_router.sim.sim_shelly_modbus import SimShellyPro3EM, phase_voltage_v

DEFAULT_CARS = "CP_1:12,CP_2:25,CP_3:38,CP_4:47,CP_5:none,CP_6:58,CP_7:66,CP_8:74,CP_9:83,CP_10:none"
ROGUE_CHARGER_ID = "CP_99"
ROGUE_TIMEOUT_S = 5.0
DEMO_TLS_DIR = CONFIG_DIR / "tls"


class DemoController:
    """What the dashboard's demo controls act on: the simulated meter and the peak window."""

    def __init__(self, cs: server.CentralSystem, meter: SimSiteMeter, *, max_base_load_kw=550.0,
                 spike_kw=150.0, spike_s=30.0, ocpp_url=None, client_ssl=None, shelly_sim=None):
        self.cs, self.meter = cs, meter
        self.shelly_sim = shelly_sim        # SimShellyPro3EM, or None (OCPP meter / physical Shelly)
        # A physical Shelly measures the real clamps, not the simulated building, so the
        # HVAC spike is added to its scaled reading instead (the simulated meter and the
        # OCPP meter already include it).
        self.spike_on_physical_meter = cs.ct_meter is not None and shelly_sim is None
        if self.spike_on_physical_meter:
            cs.simulated_extra_load_kw = meter.spike_now_kw
        self.max_base_load_kw, self.spike_kw, self.spike_s = max_base_load_kw, spike_kw, spike_s
        self.ocpp_url, self.client_ssl = ocpp_url, client_ssl   # for the intrusion test
        self.rogue_test_running = False
        self.last_rogue_test: dict | None = None
        self.rogue_tests = 0

    def set_base_load(self, kw):
        if isinstance(kw, bool) or not isinstance(kw, (int, float)) or not math.isfinite(kw):
            raise ValueError("kw must be a number")
        if not 0.0 <= kw <= self.max_base_load_kw:
            raise ValueError(f"kw must be from 0 to {self.max_base_load_kw:g}")
        self.meter.load_kw = float(kw)
        server.log.info("demo: building non-EV load set to %.1f kW", kw)

    def spike(self):
        self.meter.start_spike(self.spike_kw, self.spike_s)
        server.log.warning("demo: simulated %.0f kW HVAC spike for %.0f s%s", self.spike_kw, self.spike_s,
                           ", added to the physical meter's building load" if self.spike_on_physical_meter else "")

    def toggle_peak(self):
        self.set_peak(not self.cs.peak_active(self.cs.wall_clock()))

    def set_peak(self, active):
        if active is not None and not isinstance(active, bool):
            raise ValueError("active must be true, false or null")
        self.cs.set_peak_override(active)

    def set_pricing_mode(self, mode):
        if not isinstance(mode, str):
            raise ValueError("mode must be a string")
        self.cs.prices.set_mode(mode)
        self.cs.wake_now()

    def set_scenario(self, scenario):
        """A fixed price scenario. Picking one other than "live" also switches to the
        CAISO price mode, where scenarios apply."""
        if not isinstance(scenario, str):
            raise ValueError("scenario must be a string")
        self.cs.prices.set_scenario(scenario)
        if scenario != "live":
            self.cs.prices.set_mode("caiso_lmp")
        self.cs.wake_now()

    def set_meter_link(self, connected):
        """Cut (False) or restore (True) the simulated Shelly's Modbus link. Cut, the
        controller stops receiving readings and, ct_meter.stale_after_s later, holds
        the EVs to the safe floor."""
        if not isinstance(connected, bool):
            raise ValueError("connected must be true or false")
        if self.shelly_sim is None:
            raise ValueError("no simulated Modbus meter in this demo (ct_meter.source is not shelly_modbus "
                             "on 127.0.0.1)")
        if connected:
            self.shelly_sim.resume()
        else:
            self.shelly_sim.pause()
        server.log.warning("demo: Modbus link to the simulated Shelly Pro 3EM %s",
                           "restored" if connected else "cut: no more CT readings")

    async def test_rogue_charger(self, charger_id=ROGUE_CHARGER_ID) -> dict:
        """Connect to the real OCPP server as `charger_id` with no credentials, exactly as
        an intruder on the network would, and report what the server answered."""
        if self.ocpp_url is None:
            raise ValueError("the intrusion test needs the OCPP server's address")
        self.rogue_test_running = True
        started = time.monotonic()
        try:
            try:
                async with asyncio.timeout(ROGUE_TIMEOUT_S):
                    async with connect(f"{self.ocpp_url}/{charger_id}", subprotocols=["ocpp1.6"],
                                       open_timeout=ROGUE_TIMEOUT_S, **tls_args(self.ocpp_url, self.client_ssl)):
                        pass                # connected: authentication did not stop it
                result = {"blocked": False, "status": 101, "detail": "connected without credentials"}
            except InvalidStatus as error:
                status = error.response.status_code
                result = {"blocked": True, "status": status,
                          "detail": f"HTTP {status} {error.response.reason_phrase}"}
            except (InvalidHandshake, OSError, TimeoutError) as error:
                result = {"blocked": None, "status": None,
                          "detail": f"the test could not reach the server ({type(error).__name__})"}
        finally:
            self.rogue_test_running = False
        self.rogue_tests += 1
        result.update(test_number=self.rogue_tests, charger_id=charger_id,
                      elapsed_ms=round((time.monotonic() - started) * 1000),
                      time=gateway.utc_iso(self.cs.wall_clock()))
        self.last_rogue_test = result
        if result["blocked"]:
            server.log.warning("SECURITY: intrusion test: rogue charger %s tried to connect without "
                               "credentials and was blocked (%s)", charger_id, result["detail"])
        elif result["blocked"] is False:
            server.log.error("SECURITY: intrusion test: rogue charger %s CONNECTED without credentials: "
                             "charger authentication is off", charger_id)
        else:
            server.log.warning("intrusion test inconclusive: %s", result["detail"])
        return result

    def state(self) -> dict:
        return {
            "enabled": True,
            "base_load_kw": round(self.meter.load_kw, 3),
            "max_base_load_kw": self.max_base_load_kw,
            "spike_kw": self.spike_kw,
            "spike_s": self.spike_s,
            "spike_remaining_s": round(self.meter.spike_remaining_s(), 1),
            "spike_on_physical_meter": self.spike_on_physical_meter,
            "simulated_other_load_kw": round(self.meter.other_kw(), 3),
            "rogue_charger_id": ROGUE_CHARGER_ID,
            "rogue_test_running": self.rogue_test_running,
            "last_rogue_test": self.last_rogue_test,
            "meter_link": {"available": self.shelly_sim is not None,
                           "connected": self.shelly_sim is not None and not self.shelly_sim.paused},
        }


def make_chargers(cfg, cars, time_scale, passwords=None, ssl_context=None):
    rating_kw = cfg.charger_voltage_v * cfg.charger_max_current_a / 1000
    passwords = passwords or {}
    return [SimCharger(charger_id, 50.0 if soc is None else soc, reports_soc=soc is not None,
                       battery_kwh=75.0, car_max_kw=11.5, evse_max_kw=rating_kw,
                       voltage_v=cfg.charger_voltage_v, time_scale=time_scale,
                       meter_interval_s=cfg.meter_sample_interval_s,
                       plug_in_delay_s=1.0 + 1.5 * i, quiet=True, password=passwords.get(charger_id),
                       ssl_context=ssl_context)
            for i, (charger_id, soc) in enumerate(cars)]


def demo_tls(tls_dir=DEMO_TLS_DIR):
    """-> (server context, client context) from the dev certificates in tls_dir.
    Raises tls.TLSError if they are missing or unusable."""
    from pathlib import Path

    tls_dir = Path(tls_dir)
    missing = [name for name in ("ca.pem", "server.pem", "server.key") if not (tls_dir / name).is_file()]
    if missing:
        raise tls.TLSError(f"{', '.join(missing)} not found in {tls_dir}. "
                           f"Make them once with: python -m edge_router.tls dev-certs")
    return (tls.server_context(tls_dir / "server.pem", tls_dir / "server.key"),
            tls.client_context(tls_dir / "ca.pem"))


def with_simulated_shelly(cfg):
    """cfg with the Shelly Pro 3EM on 127.0.0.1 (the demo then runs its simulated one
    there, on the simulator's port) instead of a physical meter. Raises SystemExit if
    the config does not read a Shelly at all."""
    if cfg.ct_source != "shelly_modbus":
        raise SystemExit("--simulated-shelly: ct_meter.source is not shelly_modbus in this config")
    return dataclasses.replace(cfg, shelly_ip="127.0.0.1", shelly_port=None)


def outside_charger_hashes(path, demo_ids) -> dict[str, str]:
    """-> {id: password hash} from a credentials file, for chargers outside the demo
    (e.g. EVerest). Raises auth.CredentialsError if the file is unusable or names one of
    the demo's own ids (the demo gives those a fresh random password every run)."""
    hashes = auth.load_credentials(path)
    clash = sorted(set(hashes) & set(demo_ids))
    if clash:
        raise auth.CredentialsError(f"{path}: {', '.join(clash)} is one of the demo's own simulated "
                                    f"chargers or its site meter; give the outside charger another id")
    return hashes


async def run(cfg, args):
    cs = server.CentralSystem(cfg)
    # Every simulated charger and the meter log in with their own password, as on a real
    # site (OCPP 1.6 Security Profile 1). The passwords are random and live in memory only.
    ids = [cfg.site_meter_id, *(charger_id for charger_id, _ in args.cars)]
    outside = outside_charger_hashes(args.credentials, ids) if args.credentials else {}
    passwords = {charger_id: auth.generate_password() for charger_id in ids}
    hashes = await asyncio.to_thread(lambda: {i: auth.hash_password(p) for i, p in passwords.items()})
    hashes.update(outside)
    server_ssl, client_ssl = demo_tls() if args.tls else (None, None)
    ws_server = await server.start_server(cs, cfg.host, cfg.port, authenticator=auth.Authenticator(hashes),
                                          ssl_context=server_ssl)
    url = f"{'wss' if server_ssl else 'ws'}://{cfg.host}:{ws_server.sockets[0].getsockname()[1]}"
    chargers = make_chargers(cfg, args.cars, args.time_scale, passwords, client_ssl)
    meter = SimSiteMeter(cfg.site_meter_id, args.base_load_kw, chargers=chargers, interval_s=1.0,
                         noise_pct=args.noise_pct, password=passwords[cfg.site_meter_id],
                         ssl_context=client_ssl)
    shelly_sim = shelly_server = None
    ct_tasks = []
    if cfg.ct_source == "shelly_modbus":
        port = cfg.ct_meter_port
        if is_loopback_host(cfg.shelly_ip):
            # Its clamps read the building (no cars) / scale_factor; the router scales it back.
            shelly_sim = SimShellyPro3EM(lambda: meter.clamp_kw(cfg.ct_scale_factor),
                                         phase_voltage_v=phase_voltage_v(cfg))
            try:
                shelly_server = await shelly_sim.start(cfg.shelly_ip, port)
            except OSError as error:
                raise SystemExit(f"cannot start the simulated Shelly Pro 3EM on {cfg.shelly_ip}:{port}: {error} "
                                 f"(is another simulator using the port?)")
            port = shelly_server.sockets[0].getsockname()[1]
            ct_text = f"simulated Shelly Pro 3EM, Modbus TCP {cfg.shelly_ip}:{port}"
        else:
            ct_text = f"physical Shelly Pro 3EM, Modbus TCP {cfg.shelly_ip}:{port}"
        ct_tasks.append(shelly_modbus.ct_meter_poller(cs, shelly_modbus.ShellyModbusClient.from_config(cfg, port)))
    else:
        ct_text = f"simulated site meter {cfg.site_meter_id} over OCPP"
        ct_tasks.append(meter.run(url))
    demo = DemoController(cs, meter, max_base_load_kw=args.max_base_load_kw,
                          spike_kw=args.spike_kw, spike_s=args.spike_s, ocpp_url=url, client_ssl=client_ssl,
                          shelly_sim=shelly_sim)
    # The dashboard stays on http://localhost: it is only reachable from this machine,
    # and a browser would warn about the private development CA.
    web = await dashboard.start_dashboard(cs, cfg.host, cfg.dashboard_port, demo=demo)
    print(f"Dashboard: http://{cfg.host}:{web.port}   (Ctrl+C to stop)", flush=True)
    print(f"Chargers connect to {url} ({'TLS, ' if server_ssl else 'no TLS, '}password required)", flush=True)
    print(f"CT meter: {ct_text}", flush=True)
    if outside:
        print(f"Also accepting, with their own passwords: {', '.join(sorted(outside))}", flush=True)
    tasks = [asyncio.create_task(server.allocation_loop(cs))]
    tasks += [asyncio.create_task(task) for task in ct_tasks]
    tasks += [asyncio.create_task(charger.run(url)) for charger in chargers]
    if cfg.caiso_live_fetch:
        tasks.append(asyncio.create_task(pricing.caiso_poller(cs.prices, wake=cs.wake_now)))
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await web.close()
        ws_server.close()
        await ws_server.wait_closed()
        if shelly_server is not None:
            shelly_server.close()
            await shelly_server.wait_closed()
        cs.close_all_sessions("DemoStopped")


def main():
    parser = argparse.ArgumentParser(description="Live dashboard demo with simulated chargers")
    parser.add_argument("--config", default=str(DEMO_CONFIG_PATH))
    parser.add_argument("--cars", type=parse_cars, default=parse_cars(DEFAULT_CARS),
                        help="ID:SOC pairs; SOC 'none' = a car that reports no SoC")
    parser.add_argument("--base-load-kw", type=float, default=420.0, help="starting non-EV load")
    parser.add_argument("--max-base-load-kw", type=float, default=550.0, help="slider maximum")
    parser.add_argument("--spike-kw", type=float, default=150.0)
    parser.add_argument("--spike-s", type=float, default=30.0, help="how long a spike lasts")
    parser.add_argument("--noise-pct", type=float, default=0.5,
                        help="random variation of each CT reading, +/- %% of the base load")
    parser.add_argument("--time-scale", type=float, default=10.0,
                        help="simulated battery seconds per real second (SoC visibly rises)")
    parser.add_argument("--tls", action="store_true",
                        help="chargers connect over wss:// using config/tls/ (python -m edge_router.tls dev-certs)")
    parser.add_argument("--credentials", metavar="PATH",
                        help="also accept the chargers in this credentials file (python -m edge_router.auth "
                             "--credentials PATH add ID), e.g. EVerest running in Docker")
    parser.add_argument("--simulated-shelly", action="store_true",
                        help="use the simulated Shelly Pro 3EM on 127.0.0.1 instead of the physical one "
                             "in the config (when the real meter is not connected)")
    parser.add_argument("--offline", action="store_true",
                        help="never fetch the live CAISO price: always use the built-in schedule")
    parser.add_argument("--verbose", action="store_true", help="log every allocation cycle")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)-8s %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    try:
        cfg = load_site_config(args.config)
    except ConfigError as error:
        raise SystemExit(f"config error: {error}")
    if not 0.0 <= args.base_load_kw <= args.max_base_load_kw:
        raise SystemExit("--base-load-kw must be from 0 to --max-base-load-kw")
    if args.offline:
        cfg = dataclasses.replace(cfg, caiso_live_fetch=False)
    if args.simulated_shelly:
        cfg = with_simulated_shelly(cfg)
    try:
        asyncio.run(run(cfg, args))
    except tls.TLSError as error:
        raise SystemExit(f"TLS error: {error}")
    except auth.CredentialsError as error:
        raise SystemExit(f"credentials error: {error}")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
