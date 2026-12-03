#!/usr/bin/env python3
"""
Run the video-streaming SDN experiment.

For SDN runs, the video download and background traffic start together.
The controller continuously measures TOTAL Path A bottleneck utilization
while the video is downloading and switches A->B when the threshold is crossed.

Default matrix:
  thresholds: 70%, 80%, 90%
  video sizes: 5 MB, 10 MB, 100 MB

Topology and port mappings are preserved from topology.py.
"""

import argparse
import csv
import functools
import json
import os
import pathlib
import subprocess
import threading
import time

from mininet.net import Mininet
from mininet.node import RemoteController, OVSSwitch, OVSBridge, DefaultController
from mininet.link import TCLink
from mininet.log import setLogLevel, info

from topology import VideoTopo


ROOT = pathlib.Path(__file__).resolve().parent
OUT = ROOT / "results"
DATA = ROOT / "payload"

CONFIG = OUT / "config.json"
EVENTS = OUT / "switch_events.csv"
TRACE = OUT / "utilization.csv"
RESULTS = OUT / "results.csv"

LINK_MBPS = 10.0
DL_TMP = "/tmp/sdn_download.bin"
DEVNULL = subprocess.DEVNULL


def manager_cmd():
    """Locate the OS-Ken manager inside the project's virtual environment."""
    for name in ("osken-manager", "osken"):
        exe = ROOT / "venv" / "bin" / name
        if exe.exists() and name == "osken-manager":
            return [str(exe)]

    return [
        str(ROOT / "venv" / "bin" / "python"),
        "-c",
        "from os_ken.cmd.manager import main; main()",
    ]


def parse_args():
    parser = argparse.ArgumentParser(
        description="Congestion-aware SDN video download experiment"
    )
    parser.add_argument(
        "--thresholds", type=int, nargs="+", default=[70, 80, 90],
        help="total Path A utilization thresholds in percent",
    )
    parser.add_argument(
        "--sizes", type=int, nargs="+", default=[5, 10, 100],
        help="video file sizes in MB",
    )
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument(
        "--network",
        choices=["sdn", "traditional_sdn", "default", "legacy"],
        default="sdn",
    )
    parser.add_argument("--out", default="results")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--ramp-start", type=int, default=50)
    parser.add_argument("--ramp-step", type=int, default=5)
    parser.add_argument("--step-s", type=int, default=3)
    parser.add_argument("--ramp-max", type=int, default=100)
    parser.add_argument(
        "--confirm-samples", type=int, default=2,
        help="consecutive port-stat samples required to switch",
    )
    parser.add_argument(
        "--bg-lead", type=int, default=0,
        help="extra delay before download for non-SDN runs",
    )
    return parser.parse_args()


class Ramp(threading.Thread):
    """Continuously offer increasing UDP background load from h2 to h3."""

    def __init__(self, h2, args):
        super().__init__(daemon=True)
        self.h2 = h2
        self.args = args
        self.stop_evt = threading.Event()
        self.proc = None

    def run(self):
        rate_pct = self.args.ramp_start

        while not self.stop_evt.is_set():
            rate_mbps = rate_pct / 100.0 * LINK_MBPS
            info(
                f"Starting background UDP load: {rate_pct}% "
                f"({rate_mbps:.2f} Mbps)\n"
            )

            self.proc = self.h2.popen(
                [
                    "iperf3", "-c", "10.0.0.3", "-p", "5201",
                    "-u", "-b", f"{rate_mbps:.2f}M",
                    "-t", str(self.args.step_s),
                ],
                stdout=DEVNULL,
                stderr=DEVNULL,
            )

            while self.proc.poll() is None and not self.stop_evt.is_set():
                time.sleep(0.1)

            if self.stop_evt.is_set():
                if self.proc.poll() is None:
                    self.proc.terminate()
                break

            rate_pct = min(
                rate_pct + self.args.ramp_step,
                self.args.ramp_max,
            )

    def stop(self):
        self.stop_evt.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.join(timeout=5)


def make_payloads(sizes):
    DATA.mkdir(parents=True, exist_ok=True)

    for mb in sizes:
        payload = DATA / f"video_{mb}MB.mp4"
        expected_size = mb * 1024 * 1024

        if payload.exists() and payload.stat().st_size == expected_size:
            continue

        info(f"Creating {payload.name} ({mb} MB)\n")
        with open(payload, "wb") as fh:
            remaining = mb
            while remaining:
                fh.write(os.urandom(1024 * 1024))
                remaining -= 1


def read_rows(path):
    if not path.exists() or path.stat().st_size == 0:
        return []

    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def write_config(run_id, enabled, threshold, confirm_samples):
    CONFIG.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "enabled": enabled,
                "threshold_pct": threshold or 0,
                "clear_pct": 20,
                "confirm_samples": confirm_samples,
            },
            indent=2,
        )
    )


def find_run_events(run_id):
    return [
        row for row in read_rows(EVENTS)
        if row.get("run_id") == run_id
    ]


def diagnostics(net, h1, h2, h3):
    """Save useful OVS/controller/network state if connectivity fails."""
    def sh(command):
        result = subprocess.run(
            command, capture_output=True, text=True
        )
        return (
            f"$ {' '.join(command)}\n"
            f"{result.stdout}{result.stderr}\n"
        )

    lines = []
    for sw in ("s1", "s2", "s3", "s4"):
        lines.extend(
            [
                sh(["ovs-vsctl", "get-controller", sw]),
                sh(["ovs-vsctl", "get-fail-mode", sw]),
                sh(["ovs-ofctl", "-O", "OpenFlow13", "dump-flows", sw]),
            ]
        )

    lines.extend(
        [
            "$ h1 ping h2\n" + h1.cmd("ping -c 2 -W 2 10.0.0.2") + "\n",
            "$ h3 ping h2\n" + h3.cmd("ping -c 2 -W 2 10.0.0.2") + "\n",
            "$ h1 arp -n\n" + h1.cmd("arp -n") + "\n",
        ]
    )
    (OUT / "diagnostics.txt").write_text("\n".join(lines))


def reachable(host, ip):
    for _ in range(3):
        output = host.cmd(f"ping -c 3 -W 2 {ip}")
        if " 0 received" not in output and "100% packet loss" not in output:
            return True
    return False


def save_results(rows):
    if not rows:
        return

    with open(RESULTS, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def run_once(h1, h2, h3, mode, threshold, size, repeat, args):
    label = threshold if mode == "sdn" else "none"
    run_id = (
        f"{mode}-{label}-{size}MB-r{repeat}-{int(time.time())}"
    )

    write_config(
        run_id,
        enabled=(mode == "sdn"),
        threshold=threshold,
        confirm_samples=args.confirm_samples,
    )

    # Give the controller time to load the new run and reinstall Path A.
    time.sleep(2)

    if os.path.exists(DL_TMP):
        os.remove(DL_TMP)

    server = h3.popen(
        ["iperf3", "-s", "-p", "5201"],
        stdout=DEVNULL,
        stderr=DEVNULL,
    )
    time.sleep(1)

    ramp = Ramp(h2, args)
    ramp_start_time = time.time()
    ramp.start()

    download_start = None
    download_end = None
    return_code = 1

    try:
        # Start the background load and video download together. The
        # controller observes their combined traffic and switches mid-download.
        download_start = time.time()
        download_proc = h1.popen(
            ["wget", "-q", "-O", DL_TMP,
             f"http://10.0.0.2:8080/video_{size}MB.mp4"],
            stdout=DEVNULL,
            stderr=DEVNULL,
        )

        deadline = time.monotonic() + args.timeout
        while download_proc.poll() is None:
            if time.monotonic() >= deadline:
                download_proc.terminate()
                try:
                    download_proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    download_proc.kill()
                    download_proc.wait()
                return_code = 124
                break
            time.sleep(0.1)
        else:
            return_code = download_proc.returncode

        download_end = time.time()

    finally:
        ramp.stop()
        server.terminate()
        try:
            server.wait(timeout=3)
        except subprocess.TimeoutExpired:
            server.kill()

    downloaded_bytes = (
        os.path.getsize(DL_TMP) if os.path.exists(DL_TMP) else 0
    )
    duration = download_end - download_start

    # Allow the controller to flush any final statistics/events.
    time.sleep(1.5)

    events = find_run_events(run_id)
    trace = [
        row for row in read_rows(TRACE)
        if row.get("run_id") == run_id
        and ramp_start_time <= float(row["ts"]) <= download_end
    ]

    total_a_values = [
        float(row["total_util_A_pct"])
        for row in trace
        if row.get("total_util_A_pct") not in ("", None)
    ]

    first_switch = events[0] if events else None
    final_path = events[-1]["new_path"] if events else "A"

    status = (
        "ok" if return_code == 0
        else "timeout" if return_code == 124
        else f"error{return_code}"
    )

    row = {
        "mode": mode,
        "threshold_pct": label,
        "size_MB": size,
        "repeat": repeat,
        "status": status,
        "bytes": downloaded_bytes,
        "seconds": round(duration, 2),
        "avg_Mbps": round(
            downloaded_bytes * 8 / 1_000_000 / max(duration, 0.001),
            3,
        ),
        "switched": "yes" if events else "no",
        "switch_during_download": (
            "yes" if any(
                download_start <= float(event["ts"]) <= download_end
                for event in events
            ) else "no"
        ),
        "switch_util_A_pct": (
            first_switch["total_util_A_pct"] if first_switch else ""
        ),
        "max_total_util_A_pct": (
            round(max(total_a_values), 1) if total_a_values else ""
        ),
        "final_path": final_path,
    }

    info(
        f"{mode:16s} threshold={label!s:>4} size={size:>3}MB "
        f"status={status:8s} switched={row['switched']} "
        f"during_download={row['switch_during_download']} "
        f"path={final_path}\n"
    )

    report = (
        f"--- {mode.upper()} | threshold {label} | "
        f"video {size} MB | repeat {repeat} ---\n"
        f"Status: {status}\n"
        f"Downloaded bytes: {downloaded_bytes}\n"
        f"Download time: {duration:.3f} seconds\n"
        f"Average throughput: {row['avg_Mbps']} Mbps\n"
        f"Switched A->B: {row['switched']}\n"
        f"Switched during download: {row['switch_during_download']}\n"
        f"Final path: {final_path}\n\n"
    )

    print("\n" + report)
    with open(OUT / "report.txt", "a") as report_file:
        report_file.write(report)

    if os.path.exists(DL_TMP):
        os.remove(DL_TMP)

    time.sleep(1)
    return row


def main():
    global OUT, CONFIG, EVENTS, TRACE, RESULTS

    args = parse_args()

    if args.timeout <= 0:
        raise ValueError("--timeout must be positive")
    if args.ramp_step <= 0 or args.step_s <= 0:
        raise ValueError("--ramp-step and --step-s must be positive")
    if not 0 <= args.ramp_start <= 100:
        raise ValueError("--ramp-start must be between 0 and 100")
    if not 0 <= args.ramp_max <= 100:
        raise ValueError("--ramp-max must be between 0 and 100")
    if args.confirm_samples < 1:
        raise ValueError("--confirm-samples must be at least 1")

    OUT = ROOT / args.out
    CONFIG = OUT / "config.json"
    EVENTS = OUT / "switch_events.csv"
    TRACE = OUT / "utilization.csv"
    RESULTS = OUT / "results.csv"

    OUT.mkdir(parents=True, exist_ok=True)
    make_payloads(args.sizes)

    for file_path in (EVENTS, TRACE, RESULTS, OUT / "report.txt"):
        if file_path.exists():
            file_path.unlink()

    CONFIG.write_text(
        json.dumps(
            {
                "run_id": "init",
                "enabled": False,
                "threshold_pct": 80,
                "clear_pct": 20,
                "confirm_samples": args.confirm_samples,
            },
            indent=2,
        )
    )

    mode = args.network
    needs_stp = mode in ("default", "legacy")
    controller_process = None
    network = None
    rows = []

    try:
        if mode in ("sdn", "traditional_sdn"):
            env = dict(
                os.environ,
                SDN_CONFIG=str(CONFIG),
                SDN_EVENTS=str(EVENTS),
                SDN_TRACE=str(TRACE),
            )
            log_file = open(OUT / "controller.log", "w")
            controller_process = subprocess.Popen(
                manager_cmd() + [str(ROOT / "controller.py")],
                cwd=str(ROOT),
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            time.sleep(3)

        if mode == "legacy":
            switch_cls = functools.partial(OVSBridge, stp=True)
            controller_cls = None
        elif mode == "default":
            switch_cls = functools.partial(OVSSwitch, stp=True)
            controller_cls = DefaultController
        else:
            switch_cls = OVSSwitch
            controller_cls = None

        network = Mininet(
            topo=VideoTopo(),
            controller=controller_cls,
            switch=switch_cls,
            link=TCLink,
            autoSetMacs=False,
            autoStaticArp=True,
        )

        if needs_stp:
            network.start()

            if mode == "default":
                for sw in ("s1", "s2", "s3", "s4"):
                    subprocess.run(
                        ["ovs-vsctl", "set", "bridge", sw, "stp_enable=true"],
                        check=False,
                    )

            for sw, priority in (
                ("s1", 4096), ("s2", 8192), ("s3", 12288)
            ):
                subprocess.run(
                    [
                        "ovs-vsctl", "set", "bridge", sw,
                        f"other_config:stp-priority={priority}",
                    ],
                    check=False,
                )

            info("Waiting 50 seconds for spanning tree convergence...\n")
            time.sleep(50)

        else:
            network.addController(
                "c0",
                controller=RemoteController,
                ip="127.0.0.1",
                port=6653,
            )
            network.start()
            time.sleep(8)

        h1 = network.get("h1")
        h2 = network.get("h2")
        h3 = network.get("h3")

        if not reachable(h1, "10.0.0.2") or not reachable(h3, "10.0.0.2"):
            diagnostics(network, h1, h2, h3)
            raise RuntimeError(
                "h1<->h2 or h3<->h2 is unreachable. "
                f"Inspect {OUT / 'diagnostics.txt'} and controller.log."
            )

        http_server = h2.popen(
            [
                "python3", "-m", "http.server", "8080",
                "--directory", str(DATA),
            ],
            stdout=DEVNULL,
            stderr=DEVNULL,
        )
        time.sleep(2)

        try:
            for size in args.sizes:
                for repeat in range(1, args.repeats + 1):
                    if mode == "sdn":
                        for threshold in args.thresholds:
                            row = run_once(
                                h1, h2, h3, mode,
                                threshold, size, repeat, args,
                            )
                            rows.append(row)
                            save_results(rows)
                    else:
                        row = run_once(
                            h1, h2, h3, mode,
                            None, size, repeat, args,
                        )
                        rows.append(row)
                        save_results(rows)
        finally:
            http_server.terminate()
            try:
                http_server.wait(timeout=3)
            except subprocess.TimeoutExpired:
                http_server.kill()

        print("\n=== RESULTS ===")
        print(
            f"{'mode':16} {'thr%':>5} {'MB':>4} {'rep':>3} "
            f"{'status':8} {'Mbps':>8} {'sw':>4} "
            f"{'during':>6} {'path':>5}"
        )

        for row in rows:
            print(
                f"{row['mode']:16} {str(row['threshold_pct']):>5} "
                f"{row['size_MB']:>4} {row['repeat']:>3} "
                f"{row['status']:8} {row['avg_Mbps']:>8} "
                f"{row['switched']:>4} "
                f"{row['switch_during_download']:>6} "
                f"{row['final_path']:>5}"
            )

        print(
            f"\nSaved results: {RESULTS}\n"
            f"Utilization trace: {TRACE}\n"
            f"Switch events: {EVENTS}\n"
            f"Controller log: {OUT / 'controller.log'}\n"
        )

    finally:
        if network is not None:
            network.stop()

        if controller_process is not None:
            controller_process.terminate()
            try:
                controller_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                controller_process.kill()

        subprocess.run(
            ["mn", "-c"], stdout=DEVNULL, stderr=DEVNULL
        )


if __name__ == "__main__":
    setLogLevel("info")
    main()
