#!/usr/bin/env python3
"""
Traffic-aware SDN controller for the Mininet video-streaming experiment.

Path A: h1-s1-s2-s4-h2
Path B: h1-s1-s3-s4-h2

Congestion is measured using total TX utilization on s4 port 2, the
10 Mbps s4->s2 bottleneck used by Path A. The experiment can therefore
trigger a path change before the video download starts, using background
traffic already present on that link.
"""
a
import csv
import json
import logging
import os
import time

from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import (
    CONFIG_DISPATCHER,
    MAIN_DISPATCHER,
    DEAD_DISPATCHER,
    set_ev_cls,
)
from os_ken.ofproto import ofproto_v1_3
from os_ken.lib import hub
from os_ken.lib.packet import packet
from os_ken.lib.packet import ethernet
from os_ken.lib.packet import ether_types


# ---------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------

LINK_MBPS = 10.0
POLL_S = 1
COOLDOWN_S = 5

CONFIG_FILE = os.environ.get("SDN_CONFIG", "config.json")
EVENTS_FILE = os.environ.get("SDN_EVENTS", "events.csv")
TRACE_FILE = os.environ.get("SDN_TRACE", "utilization.csv")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("SDNController")


# ---------------------------------------------------------------------
# PATH DEFINITIONS
# Port numbers correspond to topology.py.
# ---------------------------------------------------------------------

# h1 -> h2, Path A: s1 -> s2 -> s4
FWD_A = {1: 2, 2: 3, 4: 1}

# h2 -> h1, Path A
REV_A = {4: 2, 2: 2, 1: 1}

# h1 -> h2, Path B: s1 -> s3 -> s4
FWD_B = {1: 3, 3: 3, 4: 1}

# h2 -> h1, Path B
REV_B = {4: 3, 3: 2, 1: 1}

# Background traffic: h2 -> h3 through s4 -> s2
BG_H2_H3 = {4: 2, 2: 1}

# Background traffic: h3 -> h2
BG_H3_H2 = {2: 3, 4: 1}


class TrafficAwareController(app_manager.OSKenApp):

    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super(TrafficAwareController, self).__init__(*args, **kwargs)

        self.datapaths = {}
        self.path = "A"
        self.last_switch = 0

        # Port counters and calculated rates, keyed by (dpid, port).
        self.last_stats = {}
        self.rates = {}

        # Flow counters are retained for separate video/background reporting.
        self.video_prev = None
        self.video_rate = 0.0
        self.bg_prev = None
        self.bg_rate = 0.0

        self.hits = 0

        self.cfg = {
            "run_id": "",
            "enabled": False,
            "threshold_pct": 80,
            "clear_pct": 20,
            "confirm_samples": 2,
        }

        hub.spawn(self.stats_loop)
        logger.info("Traffic-aware SDN controller initialized")

    # -----------------------------------------------------------------
    # CSV HELPER
    # -----------------------------------------------------------------

    def _append(self, filename, header, row):
        directory = os.path.dirname(filename)
        if directory:
            os.makedirs(directory, exist_ok=True)

        exists = os.path.exists(filename)
        with open(filename, "a", newline="") as f:
            writer = csv.writer(f)
            if not exists or os.path.getsize(filename) == 0:
                writer.writerow(header)
            writer.writerow(row)

    # -----------------------------------------------------------------
    # UTILIZATION
    # -----------------------------------------------------------------

    def util(self, dpid, port):
        """Return measured TX utilization as a percentage of link capacity."""
        rate_mbps = self.rates.get((dpid, port), 0.0)
        return (rate_mbps / LINK_MBPS) * 100.0

    # -----------------------------------------------------------------
    # FLOW INSTALLATION
    # -----------------------------------------------------------------

    def _flow(self, datapath, priority, match, out_port,
              idle_timeout=0, hard_timeout=0):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        actions = [parser.OFPActionOutput(out_port)]
        instructions = [
            parser.OFPInstructionActions(
                ofproto.OFPIT_APPLY_ACTIONS, actions
            )
        ]

        mod = parser.OFPFlowMod(
            datapath=datapath,
            priority=priority,
            match=match,
            instructions=instructions,
            idle_timeout=idle_timeout,
            hard_timeout=hard_timeout,
        )
        datapath.send_msg(mod)

    def _delete_video_flows(self, datapath):
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        for src, dst in (
            ("10.0.0.1", "10.0.0.2"),
            ("10.0.0.2", "10.0.0.1"),
        ):
            match = parser.OFPMatch(
                eth_type=ether_types.ETH_TYPE_IP,
                ipv4_src=src,
                ipv4_dst=dst,
            )

            mod = parser.OFPFlowMod(
                datapath=datapath,
                command=ofproto.OFPFC_DELETE,
                out_port=ofproto.OFPP_ANY,
                out_group=ofproto.OFPG_ANY,
                match=match,
            )
            datapath.send_msg(mod)

    def install_path(self, path):
        if path == "A":
            forward, reverse = FWD_A, REV_A
        else:
            forward, reverse = FWD_B, REV_B

        # Delete only the video flows. Background rules remain installed.
        for datapath in list(self.datapaths.values()):
            self._delete_video_flows(datapath)

        for mapping, src, dst in (
            (forward, "10.0.0.1", "10.0.0.2"),
            (reverse, "10.0.0.2", "10.0.0.1"),
        ):
            for dpid, out_port in mapping.items():
                datapath = self.datapaths.get(dpid)
                if datapath is None:
                    logger.error(
                        "Cannot install path %s: switch %s is not connected",
                        path, dpid
                    )
                    continue

                match = datapath.ofproto_parser.OFPMatch(
                    eth_type=ether_types.ETH_TYPE_IP,
                    ipv4_src=src,
                    ipv4_dst=dst,
                )
                self._flow(datapath, 20, match, out_port)

        self.path = path
        self.video_prev = None
        self.video_rate = 0.0
        self.hits = 0

        logger.info("ACTIVE PATH => %s", path)

    # -----------------------------------------------------------------
    # BACKGROUND FLOW RULES
    # -----------------------------------------------------------------

    def install_background(self):
        for mapping, src, dst in (
            (BG_H2_H3, "10.0.0.2", "10.0.0.3"),
            (BG_H3_H2, "10.0.0.3", "10.0.0.2"),
        ):
            for dpid, out_port in mapping.items():
                datapath = self.datapaths.get(dpid)
                if datapath is None:
                    continue

                match = datapath.ofproto_parser.OFPMatch(
                    eth_type=ether_types.ETH_TYPE_IP,
                    ipv4_src=src,
                    ipv4_dst=dst,
                )
                self._flow(datapath, 30, match, out_port)

        logger.info("Background traffic rules installed")

    # -----------------------------------------------------------------
    # SWITCH CONNECTION
    # -----------------------------------------------------------------

    @set_ev_cls(
        ofp_event.EventOFPStateChange,
        [MAIN_DISPATCHER, DEAD_DISPATCHER],
    )
    def switch_state(self, ev):
        datapath = ev.datapath

        if ev.state == MAIN_DISPATCHER:
            self.datapaths[datapath.id] = datapath
            logger.info("Switch connected dpid=%s", datapath.id)

        elif ev.state == DEAD_DISPATCHER:
            self.datapaths.pop(datapath.id, None)
            logger.info("Switch disconnected dpid=%s", datapath.id)

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features(self, ev):
        datapath = ev.msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        # Table-miss: send unmatched packets to the controller.
        match = parser.OFPMatch()
        actions = [
            parser.OFPActionOutput(
                ofproto.OFPP_CONTROLLER,
                ofproto.OFPCML_NO_BUFFER,
            )
        ]
        instructions = [
            parser.OFPInstructionActions(
                ofproto.OFPIT_APPLY_ACTIONS, actions
            )
        ]
        mod = parser.OFPFlowMod(
            datapath=datapath,
            priority=0,
            match=match,
            instructions=instructions,
        )
        datapath.send_msg(mod)

        self.datapaths[datapath.id] = datapath

        if len(self.datapaths) >= 4:
            self.install_path("A")
            self.install_background()

    # -----------------------------------------------------------------
    # PACKET IN: ARP FLOODING
    # -----------------------------------------------------------------

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in(self, ev):
        msg = ev.msg
        datapath = msg.datapath
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)

        if eth is None or eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        if eth.ethertype == ether_types.ETH_TYPE_ARP:
            actions = [parser.OFPActionOutput(ofproto.OFPP_FLOOD)]
            out = parser.OFPPacketOut(
                datapath=datapath,
                buffer_id=ofproto.OFP_NO_BUFFER,
                in_port=msg.match["in_port"],
                actions=actions,
                data=msg.data,
            )
            datapath.send_msg(out)

    # -----------------------------------------------------------------
    # STATISTICS REQUESTS
    # -----------------------------------------------------------------

    def request_port_stats(self, datapath):
        parser = datapath.ofproto_parser
        req = parser.OFPPortStatsRequest(
            datapath, 0, datapath.ofproto.OFPP_ANY
        )
        datapath.send_msg(req)

    def request_flow_stats(self, datapath):
        parser = datapath.ofproto_parser
        req = parser.OFPFlowStatsRequest(datapath)
        datapath.send_msg(req)

    # -----------------------------------------------------------------
    # PORT STATISTICS: TOTAL LINK UTILIZATION
    # -----------------------------------------------------------------

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def port_stats(self, ev):
        datapath = ev.msg.datapath
        dpid = datapath.id
        now = time.time()

        for stat in ev.msg.body:
            port = stat.port_no
            if port >= datapath.ofproto.OFPP_MAX:
                continue

            key = (dpid, port)
            current_bytes = stat.tx_bytes
            previous = self.last_stats.get(key)

            if previous is not None:
                prev_bytes, prev_time = previous
                dt = now - prev_time

                if dt > 0 and current_bytes >= prev_bytes:
                    rate_mbps = (
                        (current_bytes - prev_bytes) * 8.0
                        / dt / 1_000_000.0
                    )
                    self.rates[key] = rate_mbps
                else:
                    self.rates[key] = 0.0

            self.last_stats[key] = (current_bytes, now)

        # s4 port 2 is the Path A bottleneck egress (s4 -> s2).
        # Evaluate once its port statistics have been refreshed.
        if dpid == 4:
            self.evaluate()

    # -----------------------------------------------------------------
    # FLOW STATISTICS: VIDEO/BACKGROUND DIAGNOSTICS ONLY
    # -----------------------------------------------------------------

    @set_ev_cls(ofp_event.EventOFPFlowStatsReply, MAIN_DISPATCHER)
    def flow_stats(self, ev):
        if ev.msg.datapath.id != 4:
            return

        now = time.time()
        video_bytes = None
        background_bytes = None

        for stat in ev.msg.body:
            match = stat.match
            src = match.get("ipv4_src")
            dst = match.get("ipv4_dst")

            if src == "10.0.0.2" and dst == "10.0.0.1":
                video_bytes = stat.byte_count
            elif src == "10.0.0.2" and dst == "10.0.0.3":
                background_bytes = stat.byte_count

        if video_bytes is not None:
            if self.video_prev is not None:
                prev_bytes, prev_time = self.video_prev
                dt = now - prev_time
                if dt > 0 and video_bytes >= prev_bytes:
                    self.video_rate = (
                        (video_bytes - prev_bytes) * 8.0
                        / dt / 1_000_000.0
                    )
                else:
                    self.video_rate = 0.0
            self.video_prev = (video_bytes, now)

        if background_bytes is not None:
            if self.bg_prev is not None:
                prev_bytes, prev_time = self.bg_prev
                dt = now - prev_time
                if dt > 0 and background_bytes >= prev_bytes:
                    self.bg_rate = (
                        (background_bytes - prev_bytes) * 8.0
                        / dt / 1_000_000.0
                    )
                else:
                    self.bg_rate = 0.0
            self.bg_prev = (background_bytes, now)

    # -----------------------------------------------------------------
    # CONGESTION EVALUATION AND PATH SWITCHING
    # -----------------------------------------------------------------

    def evaluate(self):
        now = time.time()

        # Total measured egress utilization on Path A's bottleneck.
        # This includes every flow traversing s4 -> s2.
        total_a = self.util(4, 2)

        # Alternate path's egress utilization, useful for comparison.
        total_b = self.util(4, 3)

        self._append(
            TRACE_FILE,
            [
                "ts", "run_id",
                "total_util_A_pct", "total_util_B_pct",
                "video_Mbps", "background_Mbps", "active_path",
            ],
            [
                now, self.cfg.get("run_id", ""),
                round(total_a, 3), round(total_b, 3),
                round(self.video_rate, 3), round(self.bg_rate, 3),
                self.path,
            ],
        )

        logger.info(
            "CONGESTION path=%s total_A=%.1f%% total_B=%.1f%% "
            "video=%.3fMbps background=%.3fMbps hits=%d",
            self.path, total_a, total_b,
            self.video_rate, self.bg_rate, self.hits,
        )

        if not self.cfg.get("enabled", False):
            self.hits = 0
            return

        if now - self.last_switch < COOLDOWN_S:
            self.hits = 0
            return

        threshold = float(self.cfg.get("threshold_pct", 80))
        clear = float(self.cfg.get("clear_pct", 20))
        confirm = max(1, int(self.cfg.get("confirm_samples", 2)))

        if self.path == "A":
            condition = total_a >= threshold
        else:
            # Return to A only after Path A's bottleneck has cleared.
            condition = total_a <= clear

        self.hits = self.hits + 1 if condition else 0

        if self.hits < confirm:
            return

        old_path = self.path
        new_path = "B" if old_path == "A" else "A"

        self.install_path(new_path)
        self.last_switch = now

        logger.warning(
            "SWITCH %s->%s total_util_A=%.1f%% threshold=%.1f%%",
            old_path, new_path, total_a, threshold,
        )

        self._append(
            EVENTS_FILE,
            [
                "ts", "run_id", "old_path", "new_path",
                "total_util_A_pct", "threshold_pct",
            ],
            [
                now, self.cfg.get("run_id", ""),
                old_path, new_path, round(total_a, 3), threshold,
            ],
        )

    # -----------------------------------------------------------------
    # CONFIGURATION
    # -----------------------------------------------------------------

    def load_config(self):
        try:
            with open(CONFIG_FILE, "r") as f:
                cfg = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return

        new_run_id = cfg.get("run_id", "")
        old_run_id = self.cfg.get("run_id", "")

        if new_run_id != old_run_id:
            self.last_switch = 0
            self.hits = 0

            self.last_stats.clear()
            self.rates.clear()

            self.video_prev = None
            self.video_rate = 0.0
            self.bg_prev = None
            self.bg_rate = 0.0

            # Reset the actual OpenFlow rules as well as the Python state.
            if len(self.datapaths) >= 4:
                self.install_path("A")
                self.install_background()
            else:
                self.path = "A"

            logger.info("New run initialized: %s", new_run_id)

        self.cfg = {
            "run_id": new_run_id,
            "enabled": cfg.get("enabled", False),
            "threshold_pct": cfg.get("threshold_pct", 80),
            "clear_pct": cfg.get("clear_pct", 20),
            "confirm_samples": cfg.get("confirm_samples", 2),
        }

    # -----------------------------------------------------------------
    # MAIN POLLING LOOP
    # -----------------------------------------------------------------

    def stats_loop(self):
        while True:
            self.load_config()

            for datapath in list(self.datapaths.values()):
                self.request_port_stats(datapath)

            datapath = self.datapaths.get(4)
            if datapath is not None:
                self.request_flow_stats(datapath)

            hub.sleep(POLL_S)
