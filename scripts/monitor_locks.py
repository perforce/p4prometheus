#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# ==============================================================================
# Copyright and license info is available in the LICENSE file included with
# the Server Deployment Package (SDP), and also available online:
# https://swarm.workshop.perforce.com/projects/perforce-software-sdp/view/main/LICENSE
# ------------------------------------------------------------------------------

"""
NAME:
    monitor_locks.py

DESCRIPTION:
    This script monitors locks using lslocks and p4 monitor show for Perforce server metrics for use with Prometheus.

    Assumes it is wrapped by a simple bash script p4monitor_locks.sh
    that configures SDP env or equivalent env vars.

    The script takes a config file as an argument. This allows customization of notification settings and other parameters.
    Notification options include Slack webhooks, email (SMTP), MS Teams webhooks, and custom shell scripts.

    For Slack notifications, there is an options to provide a bot token to have automatic replies sent to the channel
    for the original post.
"""

# Python 2.7/3.3 compatibility.
from __future__ import print_function

import sys
import os
import textwrap
import argparse
import logging
import re
import subprocess
import datetime
import json
import hashlib
import time
import urllib.request
import urllib.error
import smtplib
from email.mime.text import MIMEText
from xmlrpc import server

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

python3 = (sys.version_info[0] >= 3)

LOGGER_NAME = 'p4monitor_locks'
logger = logging.getLogger(LOGGER_NAME)

metrics_root = "/p4/metrics"
metrics_file = "locks.prom"

LOGDIR = os.getenv('LOGS', '/p4/1/logs')

DEFAULT_LOG_FILE = "p4monitor_locks.log"
if os.path.exists(LOGDIR):
    DEFAULT_LOG_FILE = os.path.join(LOGDIR, DEFAULT_LOG_FILE)
DEFAULT_VERBOSITY = 'DEBUG'


def get_metrics_file_name(sdp_instance, serverid):
    if sdp_instance and serverid:
        return "locks-%s-%s.prom" % (sdp_instance, serverid)
    return metrics_file


def remove_legacy_metrics_file(metrics_root, logger):
    legacy_file = os.path.join(metrics_root, metrics_file)
    try:
        os.remove(legacy_file)
        logger.info("Removed legacy metrics file: %s", legacy_file)
    except FileNotFoundError:
        pass
    except OSError as error:
        logger.warning("Could not remove legacy metrics file %s: %s", legacy_file, error)


def remove_stale_server_metrics_files(metrics_root, sdp_instance, serverid, logger):
    if not sdp_instance or not serverid:
        return
    current_file = get_metrics_file_name(sdp_instance, serverid)
    prefix = "locks-%s-" % sdp_instance
    try:
        entries = os.listdir(metrics_root)
    except OSError as error:
        logger.warning("Could not read metrics directory %s: %s", metrics_root, error)
        return
    for name in entries:
        if name == current_file or not name.startswith(prefix) or not name.endswith(".prom"):
            continue
        stale_file = os.path.join(metrics_root, name)
        if not os.path.isfile(stale_file):
            continue
        try:
            os.remove(stale_file)
            logger.info("Removed stale metrics file: %s", stale_file)
        except OSError as error:
            logger.warning("Could not remove stale metrics file %s: %s", stale_file, error)


class MonitorPid:
    """Monitor table pid"""

    def __init__(self, pid, user, cmd, args, elapsed, prog="unknown") -> None:
        self.pid = pid
        self.user = user
        self.cmd = cmd
        self.args = args
        self.elapsed = elapsed
        self.prog = prog


class Blocker:
    """Blocking pid"""

    def __init__(self, pid, user, cmd, elapsed, table) -> None:
        if not table or table == "unknown":
            table = "tblUnknown"
        self.pid = pid
        self.user = user
        self.cmd = cmd
        self.elapsed = elapsed
        self.table = table
        self.blockedPids = []


class MonitorMetrics:
    """Metric counts"""

    def __init__(self):
        self.dbReadLocks = 0
        self.dbWriteLocks = 0
        self.clientEntityReadLocks = 0
        self.clientEntityWriteLocks = 0
        self.metaReadLocks = 0
        self.metaWriteLocks = 0
        self.replicaReadLocks = 0
        self.replicaWriteLocks = 0
        self.blockedCommands = 0
        self.msgs = []
        self.blockingCommands = {}
        self.monitorCommands = {}
        self.tcp = None


class TcpMetrics:
    """Aggregated TCP connection metrics for one sampling run."""

    def __init__(self):
        self.collection_success = 0
        self.established_connections = 0
        self.send_queue_bytes = 0
        self.receive_queue_bytes = 0
        self.max_send_queue_bytes = 0
        self.persist_connections = 0
        self.rtt_total_ms = 0.0
        self.rtt_samples = 0
        self.rtt_max_ms = 0.0
        self.retransmitting_connections = 0
        self.retransmissions_total = None
        self.connections = []


SS_HEADER = re.compile(r"^\s*(?:ESTAB\s+)?(\d+)\s+(\d+)\s+(\S+)\s+(\S+)(?:\s+(.*))?$")
SS_COOKIE = re.compile(r"(?:^|\s)sk:([^\s]+)")
SS_RTT = re.compile(r"(?:^|\s)rtt:([\d.]+)/([\d.]+)")
SS_RETRANS = re.compile(r"(?:^|\s)retrans:(\d+)/(\d+)")
SS_TIMER = re.compile(r"timer:\(([^)]*)\)")
SS_PROCESS = re.compile(r'users:\(\("([^"]+)",pid=(\d+)')


def tcp_port_from_p4port(p4port):
    """Return the numeric listener port at the end of a P4PORT value."""
    match = re.search(r"(?:^|:)(\d+)$", p4port or "")
    if not match:
        return None
    port = int(match.group(1))
    return port if 0 < port <= 65535 else None


def parse_ss_output(output):
    """Parse ss records and their indented TCP detail lines."""
    records = []
    current = None
    for line in output.splitlines():
        if not line.strip():
            continue
        match = SS_HEADER.match(line)
        if match:
            if current is not None:
                records.append(current)
            current = {
                "recvq": int(match.group(1)),
                "sendq": int(match.group(2)),
                "local": match.group(3),
                "peer": match.group(4),
                "details": match.group(5) or "",
            }
        elif current is not None and line[0].isspace():
            current["details"] += " " + line.strip()
        else:
            raise ValueError("unrecognized ss output: {!r}".format(line))

    if current is not None:
        records.append(current)

    for record in records:
        details = record["details"]
        cookie = SS_COOKIE.search(details)
        rtt = SS_RTT.search(details)
        retrans = SS_RETRANS.search(details)
        timer = SS_TIMER.search(details)
        process = SS_PROCESS.search(details)
        process_name = process.group(1) if process else None
        record["cookie"] = cookie.group(1) if cookie else None
        record["rtt_ms"] = float(rtt.group(1)) if rtt else None
        record["rttvar_ms"] = float(rtt.group(2)) if rtt else None
        record["retrans_current"] = int(retrans.group(1)) if retrans else None
        record["retrans_total"] = int(retrans.group(2)) if retrans else None
        record["timer"] = timer.group(1) if timer else None
        record["pid"] = (process.group(2) if process and process_name.startswith("p4d")
                         else None)
    return records


def aggregate_tcp_metrics(records):
    """Build low-cardinality gauges from parsed ss connection records."""
    metrics = TcpMetrics()
    metrics.collection_success = 1
    metrics.established_connections = len(records)
    for record in records:
        metrics.send_queue_bytes += record["sendq"]
        metrics.receive_queue_bytes += record["recvq"]
        metrics.max_send_queue_bytes = max(metrics.max_send_queue_bytes, record["sendq"])
        if record["timer"] and record["timer"].startswith("persist,"):
            metrics.persist_connections += 1
        if record["rtt_ms"] is not None:
            metrics.rtt_total_ms += record["rtt_ms"]
            metrics.rtt_samples += 1
            metrics.rtt_max_ms = max(metrics.rtt_max_ms, record["rtt_ms"])
        if record["retrans_current"] is not None and record["retrans_current"] > 0:
            metrics.retransmitting_connections += 1
    metrics.connections = records
    return metrics


def analyze_tcp_connections(records, previous_sockets, previous_samples):
    """Flag potential problems using the same thresholds as inspect_tcp_connections."""
    for record in records:
        cookie = record["cookie"]
        key = "{}|{}|{}".format(cookie, record["local"], record["peer"]) if cookie else None
        old_retrans = previous_sockets.get(key)
        old_sample = previous_samples.get(key, {})
        current_retrans = record["retrans_total"]
        delta = None
        if old_retrans is not None and current_retrans is not None and current_retrans >= old_retrans:
            delta = current_retrans - old_retrans
        flags = []
        if delta:
            flags.append("retrans+{}".format(delta))
        if record["timer"] and record["timer"].startswith("persist,"):
            flags.append("persist (peer receive window closed)")
        if (record["sendq"] >= 1048576 and old_sample.get("sendq") is not None
                and old_sample["sendq"] >= 1048576):
            flags.append("sendq sustained")
        if (record["rtt_ms"] is not None and record["rtt_ms"] >= 150
                and old_sample.get("rtt_ms") is not None and old_sample["rtt_ms"] >= 150):
            flags.append("high RTT sustained")
        record["retrans_delta"] = delta
        record["flags"] = flags


def update_tcp_retransmission_counter(metrics, state_file, logger):
    """Compare socket samples and accumulate retransmission deltas across runs."""
    previous_total = 0
    previous_sockets = {}
    previous_samples = {}
    try:
        with open(state_file, "r") as file_handle:
            state = json.load(file_handle)
        previous_total = int(state["total"])
        if previous_total < 0:
            raise ValueError("total retransmissions cannot be negative")
        state_sockets = state["sockets"]
        if not isinstance(state_sockets, dict):
            raise ValueError("socket state is not a mapping")
        previous_sockets = {str(key): int(value) for key, value in state_sockets.items()}
        if any(value < 0 for value in previous_sockets.values()):
            raise ValueError("socket retransmissions cannot be negative")
        previous_samples = state.get("samples", {})
        if not isinstance(previous_samples, dict):
            raise ValueError("socket samples are not a mapping")
        for sample in previous_samples.values():
            if (not isinstance(sample, dict)
                    or not isinstance(sample.get("sendq"), int) or sample["sendq"] < 0
                    or (sample.get("rtt_ms") is not None
                        and (not isinstance(sample["rtt_ms"], (int, float))
                             or not 0 <= sample["rtt_ms"] < float("inf")))):
                raise ValueError("invalid socket sample")
    except FileNotFoundError:
        pass
    except OSError as error:
        logger.warning("Could not read TCP retransmission state %s: %s", state_file, error)
        analyze_tcp_connections(metrics.connections, {}, {})
        return
    except (ValueError, TypeError, KeyError) as error:
        logger.warning("Invalid TCP retransmission state %s: %s", state_file, error)
        previous_total = 0
        previous_sockets = {}
        previous_samples = {}

    analyze_tcp_connections(metrics.connections, previous_sockets, previous_samples)
    total = previous_total
    current_sockets = {}
    current_samples = {}
    for record in metrics.connections:
        if not record["cookie"]:
            continue
        key = "{}|{}|{}".format(record["cookie"], record["local"], record["peer"])
        current_samples[key] = {"sendq": record["sendq"], "rtt_ms": record["rtt_ms"]}
        current = record["retrans_total"]
        if current is not None:
            if record["retrans_delta"] is not None:
                total += record["retrans_delta"]
            current_sockets[key] = current

    state_tmp = state_file + ".tmp"
    file_descriptor = None
    try:
        file_descriptor = os.open(state_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.chmod(state_tmp, 0o600)
        with os.fdopen(file_descriptor, "w") as file_handle:
            file_descriptor = None
            json.dump({"total": total, "sockets": current_sockets, "samples": current_samples},
                      file_handle)
        os.rename(state_tmp, state_file)
    except OSError as error:
        logger.warning("Could not write TCP retransmission state %s: %s", state_file, error)
        if file_descriptor is not None:
            os.close(file_descriptor)
        try:
            os.remove(state_tmp)
        except OSError as cleanup_error:
            logger.debug("Could not remove temporary TCP retransmission state %s: %s",
                         state_tmp, cleanup_error)
        return
    metrics.retransmissions_total = total


def resolve_notification_secret_env(config, logger):
    """Resolve explicit notification credential environment-variable names."""
    secret_fields = (
        ("slack", "webhook_url_env", "webhook_url"),
        ("slack", "bot_token_env", "bot_token"),
        ("teams", "webhook_url_env", "webhook_url"),
        ("email", "password_env", "password"),
    )
    for section_name, env_field, credential_field in secret_fields:
        section = config.get(section_name)
        if not isinstance(section, dict):
            continue
        env_name = str(section.get(env_field, "")).strip()
        if not env_name:
            continue
        credential = os.environ.get(env_name)
        if credential:
            section[credential_field] = credential
            logger.debug("Notification %s resolved %s from environment variable %s",
                         section_name, credential_field, env_name)
        else:
            logger.warning("Notification %s is configured to use unset environment variable %s",
                           section_name, env_name)


class Notifier:
    """Sends notifications when blocked commands exceed a configured threshold.

    Supports Slack webhooks or bot API messages, email (SMTP), MS Teams webhooks, and a generic
    shell script.  A cooldown mechanism prevents notification floods.

        In Slack bot mode, each run persists the blocked-command count and the
        timestamp of its parent alert. The next run compares its count to the
        saved value:

        * No saved count: send a parent alert when the count reaches the threshold.
        * Lower count: reply "Blocks reduced" in the saved parent alert's thread,
            regardless of threshold or cooldown. On success, clear the saved thread
            timestamp so further reductions cannot reply to the resolved alert.
        * Equal or higher count: never reply. Send a new parent alert only after
            the cooldown expires; that new alert becomes the target for a later
            reduction reply.
        * A count below threshold that is not a lower-count transition sends no
            notification.

        Slack webhook, email, Teams, and script notifications do not support the
        threaded reduction reply. They use the threshold, cooldown, and duplicate
        payload checks only.

    Configuration is loaded from the ``notifications`` section of the YAML
    config file passed via ``--config``.
    """

    def __init__(self, config, logger):
        self.config = config
        self.logger = logger
        self.min_blocked = int(config.get("min_blocked_commands", 5))
        self.cooldown = int(config.get("cooldown_seconds", 300))
        self.state_file = config.get("state_file", "/tmp/monitor_metrics.notify.state")
        self.max_lines = int(config.get("max_lines", 80))
        self.runbook_url = str(config.get("runbook_url", "")).strip()
        self.notification_text = str(config.get("notification_text", "")).strip()

    def _load_state(self):
        """Load notification state; supports legacy timestamp-only files."""
        state = {
            "last_time": None,
            "last_signature": "",
            "last_blocked_count": None,
            "last_slack_ts": "",
            "blocker_first_seen": {},
        }
        try:
            with open(self.state_file, "r") as f:
                raw = f.read().strip()
            if not raw:
                return state
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    state["last_time"] = float(data.get("last_time", 0) or 0)
                    state["last_signature"] = str(data.get("last_signature", "") or "")
                    if data.get("last_blocked_count") is not None:
                        state["last_blocked_count"] = int(data["last_blocked_count"])
                    state["last_slack_ts"] = str(data.get("last_slack_ts", "") or "")
                    first_seen = data.get("blocker_first_seen", {})
                    if isinstance(first_seen, dict):
                        state["blocker_first_seen"] = {
                            str(key): float(value) for key, value in first_seen.items()}
                    return state
            except ValueError:
                pass
            # Backward compatibility with old format: plain float timestamp.
            state["last_time"] = float(raw)
            return state
        except (OSError, ValueError, TypeError):
            return state

    def _save_state(self, last_time, last_signature, last_blocked_count=None, last_slack_ts="",
                    blocker_first_seen=None):
        try:
            with open(self.state_file, "w") as f:
                json.dump({
                    "last_time": float(last_time),
                    "last_signature": last_signature,
                    "last_blocked_count": last_blocked_count,
                    "last_slack_ts": last_slack_ts,
                    "blocker_first_seen": blocker_first_seen or {},
                }, f)
        except OSError as e:
            self.logger.warning("Could not write notification state file: %s", e)

    def _payload_signature(self, blocked_count, blines, detail_msgs, blocking_tree, server_info_lines):
        payload_for_sig = {
            "blocked_count": blocked_count,
            "blockers": blines,
            "details": detail_msgs,
            "blocking_tree": blocking_tree or {},
            "server_info": server_info_lines or [],
        }
        text = json.dumps(payload_for_sig, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _is_cooled_down(self, state=None):
        """Returns True if enough time has passed since the last notification."""
        if state is None:
            state = self._load_state()
        last_time = state.get("last_time")
        if not last_time:
            return True
        return (time.time() - float(last_time)) >= self.cooldown

    def _record_notification(self, signature, blocked_count=None, slack_ts=None, state=None):
        if slack_ts is None:
            slack_ts = (state or {}).get("last_slack_ts", "")
        self._save_state(
            time.time(), signature, blocked_count,
            slack_ts, (state or {}).get("blocker_first_seen", {}))

    def _update_blocker_observations(self, state, tree_context):
        """Track first observation times for root blockers active in this run."""
        if not tree_context:
            return
        now = time.time()
        current_keys = tree_context.get("root_blocker_keys", [])
        first_seen = state.get("blocker_first_seen", {})
        first_seen = {key: first_seen[key] for key in current_keys if key in first_seen}
        for key in current_keys:
            first_seen.setdefault(key, now)
        state["blocker_first_seen"] = first_seen
        tree_context["blocker_first_seen"] = first_seen

        if first_seen:
            earliest = min(first_seen.values())
            tree_context["first_observed_at"] = datetime.datetime.fromtimestamp(earliest)
            tree_context["observed_duration_seconds"] = max(0, int(now - earliest))

    def _save_observation_state(self, state):
        """Save blocker observations when this run does not send a notification."""
        self._save_state(
            state.get("last_time") or 0, state.get("last_signature", ""),
            state.get("last_blocked_count"), state.get("last_slack_ts", ""),
            state.get("blocker_first_seen", {}))

    def _send_slack_reduction_reply(self, blocked_count, blocking_tree, server_info_lines,
                                    tree_context, cfg, state):
        thread_ts = state.get("last_slack_ts", "")
        if not thread_ts:
            return False
        if str(cfg.get("style", "simple")).lower() == "detailed" and tree_context:
            reply_detected_at = tree_context.get("detected_at")
            tzname = tree_context.get("tzname") or ""
            reply_time = "unknown"
            if reply_detected_at:
                reply_time = "{} ({})".format(
                    reply_detected_at.strftime("%Y-%m-%d %H:%M:%S"), tzname)
            message = ["*Blocks reduced*\nReply Detected At : {}".format(reply_time)]
            message.extend(self._format_slack_detailed_chunks(
                blocked_count, tree_context, server_info_lines=server_info_lines))
            payload = {
                "channel": str(cfg.get("channel_id", "")).strip(),
                "text": "Blocks reduced",
                "blocks": self._slack_blocks(message, cfg, pre_formatted=True),
                "thread_ts": thread_ts,
            }
        else:
            tree_text = json.dumps(blocking_tree or {}, indent=2, sort_keys=True)
            message = "Blocks reduced\n\nBlocking tree:\n{}".format(tree_text)
            payload = {
                "channel": str(cfg.get("channel_id", "")).strip(),
                "text": message,
                "thread_ts": thread_ts,
            }
        response = self._slack_api_request(str(cfg.get("bot_token", "")).strip(), payload)
        if response:
            self.logger.info("Slack blocks-reduced reply sent")
            signature = self._payload_signature(
                blocked_count, [], [], blocking_tree, server_info_lines)
            self._record_notification(signature, blocked_count, slack_ts="", state=state)
            return True
        return False

    def maybe_notify(self, blocked_count, blines, detail_msgs, blocking_tree=None, force=False,
                     server_info_lines=None, tree_context=None):
        """Send notifications if threshold is exceeded and cooldown has passed.

        Args:
            blocked_count (int): Number of currently blocked commands.
            blines (list[str]): Summary lines from findBlockers().
            detail_msgs (list[str]): Per-lock detail messages from metrics.msgs.
            blocking_tree (dict|None): Blocking tree with metadata.
            force (bool): If True, bypass threshold and cooldown checks (for testing).
            tree_context (dict|None): Rendered tree sections plus timing info, used when
                notifications.slack.style is "detailed" (see build_tree_context()).
        """
        state = self._load_state()
        self._update_blocker_observations(state, tree_context)
        slack_cfg = self.config.get("slack", {})
        if (not force and slack_cfg.get("enabled") and
            str(slack_cfg.get("mode", "webhook")).lower() == "bot" and
            state.get("last_blocked_count") is not None and
            blocked_count < state["last_blocked_count"]):
            if self._send_slack_reduction_reply(
                blocked_count, blocking_tree, server_info_lines, tree_context, slack_cfg, state):
                return
        if not force and blocked_count < self.min_blocked:
            self.logger.debug(
                "Blocked commands %d below threshold %d, skipping notification",
                blocked_count, self.min_blocked)
            self._save_observation_state(state)
            return
        if not force and not self._is_cooled_down(state):
            self.logger.debug("Notification cooldown active, skipping")
            self._save_observation_state(state)
            return
        if force:
            self.logger.info("Notification forced (--notify-test): threshold/cooldown bypassed")

        signature = self._payload_signature(
            blocked_count, blines, detail_msgs, blocking_tree, server_info_lines)
        repeat_bot_alert = (
            slack_cfg.get("enabled") and
            str(slack_cfg.get("mode", "webhook")).lower() == "bot" and
            state.get("last_blocked_count") is not None and
            blocked_count >= state["last_blocked_count"])
        if (not force and not repeat_bot_alert and
            signature == state.get("last_signature", "") and
            blocked_count <= (state.get("last_blocked_count") or 0)):
            self.logger.info("Notification duplicate detected, skipping")
            self._save_observation_state(state)
            return

        message_lines = []
        if server_info_lines:
            message_lines.extend(server_info_lines)
        message_lines.extend(blines)
        message = "\n".join(message_lines)
        if blocking_tree:
            message += "\n\nBlocking tree:\n" + json.dumps(blocking_tree, indent=2, sort_keys=True)
        payload = {
            "blocked_count": blocked_count,
            "blockers": blines,
            "details": detail_msgs,
            "blocking_tree": blocking_tree or {},
            "server_info": server_info_lines or [],
        }

        enabled_channels = [
            channel for channel in ("slack", "email", "teams", "script")
            if self.config.get(channel, {}).get("enabled")
        ]
        self.logger.debug(
            "Notification dispatch: blocked=%d force=%s enabled_channels=%s",
            blocked_count, force, ",".join(enabled_channels) or "none")

        sent = False
        slack_ts = ""
        for channel, method in (
            ("slack", self._send_slack),
            ("email", self._send_email),
            ("teams", self._send_teams),
            ("script", self._send_script),
        ):
            cfg = self.config.get(channel, {})
            if cfg and cfg.get("enabled"):
                self.logger.debug("Attempting %s notification", channel)
                if channel == "script":
                    method(payload, cfg)
                elif channel == "slack":
                    style = str(cfg.get("style", "simple")).lower()
                    if style == "detailed" and tree_context:
                        chat_chunks = self._format_slack_detailed_chunks(
                            blocked_count, tree_context, server_info_lines=server_info_lines)
                        slack_ts = method(chat_chunks, cfg, pre_formatted=True, test_notify=force) or ""
                    else:
                        max_lines = int(cfg.get("max_lines", self.max_lines))
                        chat_message = self._format_chat_message(
                            blocked_count, blocking_tree, max_lines, teams_style=False, include_intro=False,
                            server_info_lines=server_info_lines)
                        slack_ts = method(chat_message, cfg, test_notify=force) or ""
                elif channel == "teams":
                    max_lines = int(cfg.get("max_lines", self.max_lines))
                    chat_message = self._format_chat_message(
                        blocked_count, blocking_tree, max_lines, teams_style=True,
                        server_info_lines=server_info_lines)
                    method(chat_message, cfg)
                else:
                    method(message, cfg)
                sent = True

        if sent:
            self._record_notification(signature, blocked_count, slack_ts, state)
        else:
            self._save_observation_state(state)

    # ------------------------------------------------------------------
    # Channel implementations
    # ------------------------------------------------------------------

    def _format_chat_message(self, blocked_count, blocking_tree, max_lines, teams_style=False,
                             include_intro=True, server_info_lines=None):
        """Format blocking tree only and optionally prune chat output."""
        lines = []
        if server_info_lines:
            lines.extend(server_info_lines)
        if include_intro and self.notification_text:
            lines.append(self.notification_text)
        lines.extend([
            "Blocking threshold exceeded - total commands showing as blocked: {}".format(blocked_count),
            "Blocking tree:",
        ])
        if blocking_tree:
            tree_lines = json.dumps(blocking_tree, indent=2, sort_keys=True).splitlines()
            if teams_style:
                tree_lines = [self._teams_indent_line(x) for x in tree_lines]
            lines.extend(tree_lines)
        else:
            lines.append("(no blocking tree data)")

        if max_lines > 0 and len(lines) > max_lines:
            omitted = len(lines) - max_lines
            keep = max(max_lines - 1, 1)
            lines = lines[:keep]
            lines.append("... truncated {} lines (set notifications.max_lines to adjust)".format(omitted))

        return "\n".join(lines)

    def _format_slack_detailed_message(self, blocked_count, tree_context, server_info_lines=None):
        """Format the 'detailed' Slack style as a single string (used by tests/other
        channels). For Slack itself, prefer _format_slack_detailed_chunks() so large
        trees are split across blocks instead of being truncated."""
        return "\n\n".join(self._format_slack_detailed_chunks(blocked_count, tree_context, server_info_lines))

    def _chunk_lines(self, lines, limit):
        """Group lines into chunks whose joined length stays within limit chars."""
        chunks = []
        current = []
        current_len = 0
        for line in lines:
            line_len = len(line) + 1
            if current and current_len + line_len > limit:
                chunks.append("\n".join(current))
                current = []
                current_len = 0
            current.append(line)
            current_len += line_len
        if current:
            chunks.append("\n".join(current))
        return chunks

    def _wrap_section_chunks(self, header_line, code_lines, limit):
        """Render one root blocker's header + tree as one or more self-contained,
        fenced code-block chunks, each within limit chars."""
        overhead = len(header_line) + len("\n```\n\n```") + len(" (continued)")
        body_limit = max(limit - overhead, 200)
        code_chunks = self._chunk_lines(code_lines, body_limit) or [""]
        chunks = []
        for i, code_chunk in enumerate(code_chunks):
            label = header_line if i == 0 else header_line[:-1] + " (continued)*"
            chunks.append("{}\n```\n{}\n```".format(label, code_chunk))
        return chunks

    def _format_slack_detailed_chunks(self, blocked_count, tree_context, server_info_lines=None, limit=2900):
        """Format the 'detailed' Slack style as a list of chunks, each within Slack's
        per-block mrkdwn text limit (~3000 chars), so large blocking trees are split
        across multiple blocks instead of being truncated (see build_tree_context())."""
        preamble = []
        if server_info_lines:
            for raw in server_info_lines:
                key, _, val = raw.partition(":")
                preamble.append("{:<16}: {}".format(key.strip(), val.strip()))
            preamble.append("")

        tzname = tree_context.get("tzname") or ""
        detected_at = tree_context.get("detected_at")
        duration = tree_context.get("duration")
        first_observed_at = tree_context.get("first_observed_at")
        observed_duration_seconds = tree_context.get("observed_duration_seconds")
        if first_observed_at:
            preamble.append("First Blocking Observed : {} ({})".format(
                first_observed_at.strftime("%Y-%m-%d %H:%M:%S"), tzname))
        if observed_duration_seconds is not None:
            hours, remainder = divmod(observed_duration_seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            preamble.append("Observed Blocking For   : {:02d}:{:02d}:{:02d}".format(
                hours, minutes, seconds))
        if detected_at:
            preamble.append("Detected At      : {} ({})".format(
                detected_at.strftime("%Y-%m-%d %H:%M:%S"), tzname))
        if duration:
            preamble.append("Longest Blocker Elapsed : {}  (:warning: ONGOING)".format(duration))
        preamble.append("")

        preamble.append("Blocking threshold exceeded \u2014 total blocked commands: {}".format(blocked_count))
        separator = "\u2500" * 30
        preamble.append(separator)
        preamble.append("*Blocking Tree (full, untruncated)*")
        preamble.append(separator)

        chunks = ["\n".join(preamble)]

        sections = tree_context.get("sections") or []
        if not sections:
            chunks.append("(no blocking tree data)")
        for idx, (header, code_lines) in enumerate(sections, 1):
            header_line = "*[{}] {}*".format(idx, header)
            chunks.extend(self._wrap_section_chunks(header_line, code_lines, limit))
        return chunks

    def _teams_indent_line(self, line):
        """Teams can flatten whitespace; render indentation using leading dots."""
        stripped = line.lstrip(" ")
        leading = len(line) - len(stripped)
        if leading <= 0:
            return line
        return ("." * leading) + stripped

    def _truncate_slack_text(self, text, limit=2900):
        """Slack section text limit is 3000 chars; keep some headroom."""
        if len(text) <= limit:
            return text
        return text[: limit - 40] + "\n... truncated for Slack length limit"

    def _send_slack(self, message, cfg, pre_formatted=False, test_notify=False):
        if str(cfg.get("mode", "webhook")).lower() == "bot":
            return self._send_slack_bot(message, cfg, pre_formatted)
        webhook_url = cfg.get("webhook_url", "")
        if not webhook_url:
            self.logger.warning("Slack webhook_url not configured")
            return
        runbook_url = str(cfg.get("runbook_url", "")).strip() or self.runbook_url
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "P4 Lock Alert"
                }
            }
        ]
        if self.notification_text:
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": self.notification_text
                }
            })
        # Slack allows up to 50 blocks per message; leave room for the header/actions
        # blocks already added/pending, and split large payloads across several
        # section blocks (each has its own ~3000 char limit) instead of truncating.
        max_body_blocks = 47
        chunks = message if isinstance(message, list) else [message]
        for i, chunk in enumerate(chunks):
            if len(blocks) >= max_body_blocks:
                blocks.append({
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "_{} further section(s) omitted (Slack block limit)_".format(len(chunks) - i)
                    }
                })
                break
            chunk = self._truncate_slack_text(chunk)
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": chunk if pre_formatted else "```\n{}\n```".format(chunk)
                }
            })
        if runbook_url:
            blocks.append({
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "Open Runbook"
                        },
                        "url": runbook_url
                    }
                ]
            })
        body = json.dumps({
            "text": "P4 Lock Alert",
            "blocks": blocks
        }).encode("utf-8")
        req = urllib.request.Request(
            webhook_url, data=body,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.logger.info("Slack notification sent (HTTP %d)", resp.status)
        except Exception as e:
            self.logger.warning("Slack notification failed: %s", e)
        return ""

    def _send_slack_bot(self, message, cfg, pre_formatted=False, test_notify=False):
        bot_token = str(cfg.get("bot_token", "")).strip()
        channel_id = str(cfg.get("channel_id", "")).strip()
        if not bot_token or not channel_id:
            self.logger.warning("Slack bot_token and channel_id are required for bot mode")
            return

        blocks = self._slack_blocks(message, cfg, pre_formatted)
        payload = {"channel": channel_id, "text": "P4 Lock Alert", "blocks": blocks}
        response = self._slack_api_request(bot_token, payload)
        if not response or not response.get("ts"):
            return ""

        self.logger.info("Slack bot notification sent")
        return response["ts"]

    def _slack_api_request(self, bot_token, payload):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            "https://slack.com/api/chat.postMessage", data=body,
            headers={
                "Authorization": "Bearer {}".format(bot_token),
                "Content-Type": "application/json; charset=utf-8",
            })
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            if not result.get("ok"):
                self.logger.warning("Slack bot API request failed: %s", result.get("error", "unknown error"))
                return None
            return result
        except Exception as e:
            self.logger.warning("Slack bot API request failed: %s", e)
            return None

    def _slack_blocks(self, message, cfg, pre_formatted=False):
        """Build the common Slack block payload used by webhook and bot modes."""
        runbook_url = str(cfg.get("runbook_url", "")).strip() or self.runbook_url
        blocks = [{
            "type": "header",
            "text": {"type": "plain_text", "text": "P4 Lock Alert"}
        }]
        if self.notification_text:
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": self.notification_text}
            })
        max_body_blocks = 47
        chunks = message if isinstance(message, list) else [message]
        for i, chunk in enumerate(chunks):
            if len(blocks) >= max_body_blocks:
                blocks.append({
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": "_{} further section(s) omitted (Slack block limit)_".format(len(chunks) - i)}
                })
                break
            chunk = self._truncate_slack_text(chunk)
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": chunk if pre_formatted else "```\n{}\n```".format(chunk)}
            })
        if runbook_url:
            blocks.append({
                "type": "actions",
                "elements": [{
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Open Runbook"},
                    "url": runbook_url
                }]
            })
        return blocks

    def _send_email(self, message, cfg):
        smtp_host = cfg.get("smtp_host", "localhost")
        smtp_port = int(cfg.get("smtp_port", 25))
        use_tls = cfg.get("use_tls", False)
        username = cfg.get("username", "")
        password = cfg.get("password", "")
        from_addr = cfg.get("from_addr", "p4monitor@localhost")
        to_addrs = cfg.get("to_addrs", [])
        subject = cfg.get("subject", "P4 Lock Alert")
        if not to_addrs:
            self.logger.warning("Email to_addrs not configured")
            return
        msg = MIMEText(message)
        msg["Subject"] = subject
        msg["From"] = from_addr
        msg["To"] = ", ".join(to_addrs)
        try:
            server = smtplib.SMTP(smtp_host, smtp_port, timeout=10)
            if use_tls:
                server.starttls()
            if username:
                server.login(username, password)
            server.sendmail(from_addr, to_addrs, msg.as_string())
            server.quit()
            self.logger.info("Email notification sent to %s", to_addrs)
        except Exception as e:
            self.logger.warning("Email notification failed: %s", e)

    def _send_teams(self, message, cfg):
        webhook_url = cfg.get("webhook_url", "")
        if not webhook_url:
            self.logger.warning("Teams webhook_url not configured")
            return
        runbook_url = str(cfg.get("runbook_url", "")).strip() or self.runbook_url
        text = message.replace("\n", "<br>")
        if runbook_url:
            # Fallback for clients that don't render potentialAction buttons.
            text += "<br><br>[Open Runbook]({})".format(runbook_url)
        # MS Teams Incoming Webhook uses the legacy MessageCard schema
        card = {
            "@type": "MessageCard",
            "@context": "https://schema.org/extensions",
            "summary": "P4 Lock Alert",
            "themeColor": "FF0000",
            "title": "P4 Lock Alert",
            "text": text,
        }
        if runbook_url:
            card["potentialAction"] = [{
                "@type": "OpenUri",
                "name": "Open Runbook",
                "targets": [
                    {"os": "default", "uri": runbook_url},
                    {"os": "windows", "uri": runbook_url},
                    {"os": "iOS", "uri": runbook_url},
                    {"os": "android", "uri": runbook_url},
                ],
            }]
        body = json.dumps(card).encode("utf-8")
        req = urllib.request.Request(
            webhook_url, data=body,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.logger.info("Teams notification sent (HTTP %d)", resp.status)
        except Exception as e:
            self.logger.warning("Teams notification failed: %s", e)

    def _send_script(self, payload, cfg):
        command = cfg.get("command", "")
        if not command:
            self.logger.warning("Notification script command not configured")
            return
        # The script receives the payload as JSON on stdin and should exit 0 on success.
        try:
            proc = subprocess.Popen(
                command, shell=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True)
            stdout, stderr = proc.communicate(input=json.dumps(payload), timeout=30)
            if proc.returncode != 0:
                self.logger.warning(
                    "Notification script failed (rc=%d): %s", proc.returncode, stderr)
            else:
                self.logger.info("Notification script executed successfully")
        except subprocess.TimeoutExpired:
            proc.kill()
            self.logger.warning("Notification script timed out")
        except Exception as e:
            self.logger.warning("Notification script error: %s", e)


def build_blocking_tree(logger, blockingCommands):
    """
    Build a tree structure representing blocking relationships between PIDs.
    Args:
    blockingCommands (dict): A dictionary of Blocker objects, indexed by pid
    Returns:
    dict: A tree-like dictionary where each key is a root PID and value is its blocking tree
    """

    def create_subtree(pid, parents):
        """
        Recursively create a subtree for a given PID
        Args:
        pid (str): The PID to create a subtree for
        parents(list): Parent pids to this point in the tree
        Returns:
        dict: A subtree representing the blocking relationships
        """
        # If the PID is not in blockingCommands, it means it doesn't block anything
        if pid not in blockingCommands:
            return {pid: {}}
        blocker = blockingCommands[pid]
        if not blocker.blockedPids:
            return {pid: {}}

        subtree = {pid: {}}
        for blocked_pid in blocker.blockedPids:
            try:
                if blocked_pid in parents:
                    logger.debug(f"warning: Recursive add of {blocked_pid} in {str(parents)}")
                    blocked_subtree = {pid: {}}
                else:
                    blocked_subtree = create_subtree(blocked_pid, parents + [blocked_pid])
            except RecursionError:
                logger.fatal(f"recursion error processing pid {pid} recursing {blocked_pid}")
                # raise
            for key, value in blocked_subtree.items():
                subtree[pid][key] = value
        return subtree

    # Check for cyclic dependencies - and break them!
    for pid, blocker in blockingCommands.items():
        for bpid in blocker.blockedPids:
            if bpid in blockingCommands and pid in blockingCommands[bpid].blockedPids:
                blockingCommands[bpid].blockedPids.remove(pid)
                blockingCommands[bpid].blockedPids.append("cylic_dependency_%s" % pid)
                logger.warning(f"cyclic dependency pid {pid} recursingblocked by {bpid}")

    # Build the full blocking tree
    blocking_tree = {}
    for pid in blockingCommands:
        # Only include root-level PIDs (those not blocked by any other PID)
        if not any(pid in blocker.blockedPids for blocker in blockingCommands.values()):
            blocking_tree.update(create_subtree(pid, [pid]))
    return blocking_tree


def count_blocking(blocking_tree):
    """
    Recursively traverse the blocking tree and count descendants up to 9 levels.
    Args:
    blocking_tree (dict): A tree-like dictionary of blocking relationships
    Returns:
    list: A list of strings describing the blocking counts for each root PID
    """
    def recursive_descendant_count(subtree, max_depth=9):
        """
        Recursively count descendants at each level, up to max_depth.
        Args:
        subtree (dict): A subtree of the blocking relationships
        max_depth (int): Maximum depth of descendant counting
        Returns:
        blockingCounts (dict): For each pid a list of descendant counts at each level
        """
        if not subtree or max_depth == 0:
            return []
        # There should be only one key in the subtree (the current PID)
        pid = list(subtree.keys())[0]
        children = subtree[pid]
        # If no children, return empty list
        if not children:
            return []
        # Initialize counts with direct children count and recursively count descendants for next levels
        level_counts = [len(children)]
        for child_pid, child_subtree in children.items():
            child_counts = recursive_descendant_count({child_pid: child_subtree}, max_depth - 1)
            for i, count in enumerate(child_counts, 1):
                if i >= len(level_counts):
                    level_counts.append(count)
                else:
                    level_counts[i] += count
        return level_counts

    blockingCounts = {}
    # Traverse each root PID in the blocking tree
    for root_pid, subtree in blocking_tree.items():
        level_counts = recursive_descendant_count({root_pid: subtree})
        # Remove trailing zeros
        while level_counts and level_counts[-1] == 0:
            level_counts.pop()
        if level_counts:
            blockingCounts[root_pid] = level_counts
    return blockingCounts


def tree_with_metadata(tree, blockingCommands, monitorCommands, blockingCounts):
    """
    Add metadata to each PID in the tree.
    Args:
    tree (dict): The blocking tree
    blockingCommands: list of Blockers indexed by pid
    Returns:
    dict: The tree with metadata added for information
    """
    result = {}
    for pid, subtree in tree.items():
        # Get metadata for this PID and create a new key
        new_key = pid
        blocking = ""
        if pid in blockingCounts:
            bcount = sum(blockingCounts[pid])
            blocking = f" (blocks direct/indirect {'/'.join(map(str, blockingCounts[pid]))}: total {bcount})"
        p = monitorCommands.get(pid, {})
        elapsed = "unknown"
        if p and p.elapsed:
            elapsed = p.elapsed
        args = ""
        if p:
            args = p.args or ""
            if len(args) > 20:
                args = f"{args[:20]}..."
        b = blockingCommands.get(pid, {})
        if b:
            if elapsed == "unknown" and b.elapsed:
                elapsed = b.elapsed
            new_key = f"{pid} {b.user} {b.table}{blocking}, elapsed {elapsed}, {b.cmd} {args}"
        else:
            p = monitorCommands.get(pid, {})
            if p:
                new_key = f"{pid} {p.user}, elapsed {elapsed}, {p.cmd} {args}"
        # If the subtree is empty, just add the new key with empty dict or recurse
        if not subtree:
            result[new_key] = {}
        else:
            result[new_key] = tree_with_metadata(subtree, blockingCommands, monitorCommands, blockingCounts)
    return result


def _parse_elapsed_seconds(elapsed):
    """Parse a 'HH:MM:SS' style elapsed string into total seconds, or None if unparseable."""
    if not elapsed:
        return None
    try:
        parts = [int(p) for p in elapsed.strip().split(":")]
    except ValueError:
        return None
    if not parts:
        return None
    seconds = 0
    for p in parts:
        seconds = seconds * 60 + p
    return seconds


def _pid_summary(pid, blockingCommands, monitorCommands):
    """Return (user, cmd, args, elapsed, table) for a pid, using Blocker/MonitorPid data."""
    b = blockingCommands.get(pid)
    p = monitorCommands.get(pid)
    user = b.user if b else (p.user if p else "unknown")
    cmd = b.cmd if b else (p.cmd if p else "unknown")
    table = b.table if b else ""
    elapsed = "unknown"
    if p and p.elapsed:
        elapsed = p.elapsed
    elif b and b.elapsed:
        elapsed = b.elapsed
    args = ""
    if p and p.args:
        args = p.args
        if len(args) > 20:
            args = f"{args[:20]}..."
    return user, cmd, args, elapsed, table


def build_slack_tree_sections(blocking_tree, blockingCommands, monitorCommands, blockingCounts):
    """Render the blocking tree using box-drawing characters, one section per root blocker.

    Returns a list of (header, code_lines) tuples suitable for a Slack detailed notification,
    where header is a one-line summary of the root blocker and code_lines is the list of lines
    to render inside a code block (starting with the root's own command).
    """
    def render_children(subtree, prefix=""):
        lines = []
        items = list(subtree.items())
        for i, (pid, children) in enumerate(items):
            is_last = (i == len(items) - 1)
            connector = "└─ " if is_last else "├─ "
            user, cmd, args, elapsed, _table = _pid_summary(pid, blockingCommands, monitorCommands)
            text = f"{pid} {user}, elapsed {elapsed}, {cmd} {args}".rstrip()
            lines.append(f"{prefix}{connector}{text}")
            if children:
                extension = "    " if is_last else "│   "
                lines.extend(render_children(children, prefix + extension))
        return lines

    sections = []
    for pid, children in blocking_tree.items():
        user, cmd, args, elapsed, table = _pid_summary(pid, blockingCommands, monitorCommands)
        blocking_suffix = ""
        if pid in blockingCounts:
            ratio = "/".join(map(str, blockingCounts[pid]))
            total = sum(blockingCounts[pid])
            blocking_suffix = f" (blocks direct/indirect {ratio}: total {total})"
        header = f"{pid} {user} \u2014 {table}{blocking_suffix}, elapsed {elapsed}"
        code_lines = [f"cmd: {cmd} {args}".rstrip()]
        code_lines.extend(render_children(children))
        sections.append((header, code_lines))
    return sections


class P4Monitor(object):
    """See module doc string for details"""

    def __init__(self, *args, **kwargs):
        self.parse_args(__doc__, args)
        self.now = datetime.datetime.now()
        self.sdpinst_label = ""
        self.serverid_label = ""
        self.metrics_file = metrics_file
        self.server_info_lines = []
        if self.options.sdp_instance:
            self.sdpinst_label = 'sdpinst="%s"' % self.options.sdp_instance
            with open("/p4/%s/root/server.id" % self.options.sdp_instance, "r") as f:
                serverid = f.read().rstrip()
                self.serverid_label = 'serverid="%s"' % serverid
                self.metrics_file = get_metrics_file_name(self.options.sdp_instance, serverid)
            remove_legacy_metrics_file(self.options.metrics_root, self.logger)
            remove_stale_server_metrics_files(
                self.options.metrics_root, self.options.sdp_instance, serverid, self.logger)
        config = self._load_config()
        self.tcp_monitoring = config.get("tcp_monitoring", True)
        if not isinstance(self.tcp_monitoring, bool):
            raise ValueError("tcp_monitoring must be a YAML boolean (true or false)")
        self.tcp_monitoring_verbose = config.get("tcp_monitoring_verbose", False)
        if not isinstance(self.tcp_monitoring_verbose, bool):
            raise ValueError("tcp_monitoring_verbose must be a YAML boolean (true or false)")
        self.notifier = self._load_notifier(config)

    def extract_server_info_lines(self, infodata):
        """Extract key server identity lines from `p4 info -s` output."""
        serverid = ""
        services = ""
        for raw_line in infodata.splitlines():
            line = raw_line.strip()
            if line.startswith("ServerID:"):
                serverid = line
            elif line.startswith("Server services:"):
                services = line
        result = []
        if serverid:
            result.append(serverid)
        if services:
            result.append(services)
        return result

    def parse_args(self, doc, args):
        """Common parsing and setting up of args"""
        desc = textwrap.dedent(doc)
        parser = argparse.ArgumentParser(
            formatter_class=argparse.RawDescriptionHelpFormatter,
            description=desc,
            epilog="Copyright (c) 2020 Perforce Software, Inc."
        )
        self.add_parse_args(parser)
        self.options = parser.parse_args(args=args)
        self.init_logger()
        self.logger.debug("Command Line Options: %s\n" % self.options)

    def add_parse_args(self, parser, default_log_file=None, default_verbosity=None):
        """Default trigger arguments - common to all triggers
        :param default_verbosity:
        :param default_log_file:
        :param parser:
        """
        if not default_log_file:
            default_log_file = DEFAULT_LOG_FILE
        if not default_verbosity:
            default_verbosity = DEFAULT_VERBOSITY
        parser.add_argument('-p', '--p4port', default=None,
                            help="Perforce server port. Default: $P4PORT")
        parser.add_argument('-u', '--p4user', default=None, help="Perforce user. Default: $P4USER")
        parser.add_argument('-c', '--config', default=None,
                            help="YAML config file for notifications and other options.")
        parser.add_argument('-L', '--log', default=default_log_file, help="Default: " + default_log_file)
        parser.add_argument('-i', '--sdp-instance', help="SDP instance")
        parser.add_argument('-t', '--test-file', help="Test file (section of log file from monitor_locks.py)")
        parser.add_argument('--notify-test', action='store_true', default=False,
                           help="Force a notification, bypassing threshold and cooldown. "
                                 "Useful for verifying Slack/email/Teams/script config.")
        parser.add_argument('-m', '--metrics-root', default=metrics_root, help="Metrics directory to use. Default: " + metrics_root)
        parser.add_argument('-v', '--verbosity',
                            nargs='?',
                            const="INFO",
                            default=default_verbosity,
                            choices=('DEBUG', 'WARNING', 'INFO', 'ERROR', 'FATAL'),
                            help="Output verbosity level. Default is: " + default_verbosity)

    def init_logger(self, logger_name=None):
        if not logger_name:
            logger_name = LOGGER_NAME
        self.logger = logging.getLogger(logger_name)
        self.logger.setLevel(self.options.verbosity)
        logformat = '%(levelname)s %(asctime)s %(filename)s %(lineno)d: %(message)s'
        logging.basicConfig(format=logformat, filename=self.options.log, level=self.options.verbosity)
        formatter = logging.Formatter('%(message)s')
        ch = logging.StreamHandler(sys.stderr)
        ch.setLevel(self.options.verbosity)
        ch.setFormatter(formatter)
        self.logger.addHandler(ch)

    def _load_config(self):
        """Load the YAML file specified by --config, if any."""
        cfg_path = getattr(self.options, "config", None)
        if not cfg_path:
            return {}
        if not HAS_YAML:
            self.logger.warning("pyyaml not installed; cannot load config file %s", cfg_path)
            return {}
        try:
            with open(cfg_path, "r") as f:
                config = yaml.safe_load(f)
        except (OSError, yaml.YAMLError) as error:
            self.logger.warning("Could not load config file %s: %s", cfg_path, error)
            return {}
        if config is None:
            return {}
        if not isinstance(config, dict):
            raise ValueError("config file must contain a YAML mapping")
        return config

    def _load_notifier(self, config):
        """Create a notifier from the loaded configuration."""
        try:
            notif_cfg = config.get("notifications", {})
            if notif_cfg:
                resolve_notification_secret_env(notif_cfg, self.logger)
                self.logger.info("Loaded notification config from %s", self.options.config)
                return Notifier(notif_cfg, self.logger)
        except (AttributeError, TypeError, ValueError) as e:
            self.logger.warning("Could not load notification config from %s: %s", self.options.config, e)
        return None

    def run_cmd(self, cmd, get_output=True, timeout=5, stop_on_error=True):
        "Run cmd logging input and output"
        output = ""
        try:
            self.logger.debug("Running: %s" % cmd)
            if get_output:
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, shell=True)
                if python3:
                    output, _ = p.communicate(timeout=timeout)
                else:
                    output, _ = p.communicate()
                self.logger.debug("Output:\n%s" % output)
            else:
                if python3:
                    result = subprocess.check_call(cmd, stderr=subprocess.STDOUT, shell=True, timeout=timeout)
                else:
                    result = subprocess.check_call(cmd, stderr=subprocess.STDOUT, shell=True)
                self.logger.debug('Result: %d' % result)
        except subprocess.TimeoutExpired:
            self.logger.debug("Timeout Expired")
            return ""
        except subprocess.CalledProcessError as e:
            self.logger.debug("Output: %s" % e.output)
            if stop_on_error:
                msg = 'Failed cmd: %d %s' % (e.returncode, str(e))
                self.logger.debug(msg)
        except Exception as e:
            self.logger.debug("Output: %s" % output)
            if stop_on_error:
                msg = 'Failed cmd: %s' % str(e)
                self.logger.debug(msg)
        return output

    # Monitor data format:
    # 562|P4 Command Line Client|I perforce 00:01:01 monitor
    # Older logs contain: 2502 I fred 00:01:01 sync //...
    def parseMonitorData(self, mondata):
        reProc = re.compile(r"^\s*(\d+)(?:\|(.*?)\|\s*|\s+)(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*(.*)$")
        pids = {}
        for line in mondata.split("\n"):
            m = reProc.search(line)
            if m:
                pid = m.group(1)
                prog = (m.group(2) or "").strip() or "unknown"
                # runstate = m.group(3)
                user = m.group(4)
                elapsed = m.group(5)
                cmd = m.group(6)
                args = m.group(7)
                pids[pid] = MonitorPid(pid, user, cmd, args, elapsed, prog)
        return pids

    # Old versions of lslocks can't return json so we parse text
    # For now assume no spaces in file paths or this won't work!
    # COMMAND           PID   TYPE SIZE MODE  M START END PATH                       BLOCKER
    # (unknown)          -1 OFDLCK   0B WRITE 0     0   0 /etc/hosts
    # (unknown)          -1 OFDLCK   0B READ  0     0   0
    # p4d               107  FLOCK  16K READ* 0     0   0 /path/db.config            105
    # p4d               105  FLOCK  16K WRITE 0     0   0 /path/db.config
    # p4d               105  FLOCK  16K WRITE 0     0   0 /path/db.configh
    def parseTextLockInfo(self, lockdata):
        jlock = {'locks': []}
        for line in lockdata.split("\n"):
            parts = line.split()
            if len(parts) < 9:
                if line != "":
                    self.logger.warning("Warning (not enough fields) - failed to parse: %s" % line)
                continue
            if parts[0] == "COMMAND" or parts[3] == "START":
                continue
            lockinfo = {"command": parts[0], "pid": parts[1],
                        "type": parts[2], "size": parts[3],
                        "mode": parts[4], "m": parts[5],
                        "start": parts[6], "end": parts[7],
                        "path": parts[8], "blocker": None}
            if len(parts) == 10:
                lockinfo["blocker"] = parts[9]
            jlock['locks'].append(lockinfo)
        self.logger.debug("parsed TextLockInfo: %s" % str(jlock))
        return json.dumps(jlock)

    @staticmethod
    def truncate_table_name(table_name, max_sendq_suffix_chars=10, max_other_chars=30):
        """Shorten very long table names for readability in logs and Slack alerts.

        ``db.sendq.*`` names are shortened aggressively to keep the important
        prefix and a short suffix. Other table names are kept as-is unless they
        exceed a much larger threshold.
        """
        if not table_name:
            return ""

        prefix = "db.sendq."
        if table_name.startswith(prefix):
            suffix = table_name[len(prefix):]
            if len(suffix) > max_sendq_suffix_chars:
                return "%s%s..." % (prefix, suffix[:max_sendq_suffix_chars])
            return table_name

        if len(table_name) > max_other_chars:
            return "%s..." % table_name[:max_other_chars]
        return table_name

    def dbFileInPath(self, path):
        "Returns name of db file or empty string"
        parts = path.split("/")
        if not parts:
            return ""
        p = parts[-1]
        if p.startswith("db.") or p == "rdb.lbr" or p.startswith("storage"):
            return self.truncate_table_name(p)
        for p in ["/clients/", "/clientEntity/", "/meta/"]:
            if p in path:
                return self.truncate_table_name(p.replace("/", "") + "Lock")
        return ""

    # lslocks output in JSON format:
    # {"command": "p4d", "pid": "2502", "type": "FLOCK", "size": "17B",
    #   "mode": "READ", "m": "0", "start": "0", "end": "0",
    #   "path": "/p4/1/root/server.locks/clientEntity/10,d/robomerge-main-ts",
    #   "blocker": null}
    def findLocks(self, lockdata, mondata):
        "Finds appropriate locks by parsing data"
        pids = self.parseMonitorData(mondata)
        metrics = MonitorMetrics()
        metrics.monitorCommands = pids
        if lockdata in ["", "{}"]:
            self.logger.debug("Empty json for lockdata")
            return metrics
        try:
            jlock = json.loads(lockdata)
        except Exception as e:
            self.logger.warning("Warning - failed to load json: %s\n%s", str(e), lockdata)
            jlock = []
        if 'locks' not in jlock:
            return metrics
        for j in jlock['locks']:
            if "p4d" not in j["command"] or "path" not in j:
                continue
            if j["path"] and "clientEntity" in j["path"]:
                if j["mode"] == "READ":
                    metrics.clientEntityReadLocks += 1
                elif j["mode"] == "WRITE":
                    metrics.clientEntityWriteLocks += 1
            cmd = user = ""
            pid = str(j["pid"])
            # mode = j["mode"]
            path = j["path"]
            if pid in pids:
                mp = pids[pid]
                user = mp.user
                cmd = mp.cmd
            if path and "server.locks/meta" in path:
                if j["mode"] == "READ":
                    metrics.metaReadLocks += 1
                elif j["mode"] == "WRITE":
                    metrics.metaWriteLocks += 1
            dbPath = "unknown"
            if path:
                dbPath = self.dbFileInPath(path)
            if dbPath:
                if j["mode"] == "READ":
                    metrics.dbReadLocks += 1
                if j["mode"] == "WRITE":
                    metrics.dbWriteLocks += 1
            if j["blocker"]:
                buser, bcmd, bargs, belapsed = "unknown", "unknown", "unknown", "unknown"
                bpid = str(j["blocker"])
                if bpid in pids:
                    mp = pids[bpid]
                    buser = mp.user
                    bcmd = mp.cmd
                    bargs = mp.args
                    belapsed = mp.elapsed
                msg = "pid %s, user %s, cmd %s, table %s, blocked by pid %s, user %s, cmd %s, args %s" % (
                    pid, user, cmd, dbPath, bpid, buser, bcmd, bargs)
                if bpid not in metrics.blockingCommands:
                    metrics.blockingCommands[bpid] = Blocker(bpid, buser, bcmd, belapsed, dbPath)
                if pid not in metrics.blockingCommands[bpid].blockedPids:
                    metrics.blockedCommands += 1
                    metrics.blockingCommands[bpid].blockedPids.append(pid)
                    metrics.msgs.append(msg)
                else:
                    self.logger.debug(f"warning: duplicate record for pid {pid} blocked by {bpid}")
        return metrics

    def metricsHeader(self, name, help, type):
        lines = []
        lines.append("# HELP %s %s" % (name, help))
        lines.append("# TYPE %s %s" % (name, type))
        return lines

    def formatLabels(self, labels):
        if not labels:
            return ""
        result = ",".join([x for x in labels if x])
        if result:
            return "{%s}" % result
        return ""

    def formatMetrics(self, metrics):
        lines = []
        labels = [self.serverid_label, self.sdpinst_label]
        name = "p4_locks_db_read"
        lines.extend(self.metricsHeader(name, "Database read locks", "gauge"))
        lines.append("%s%s %s" % (name, self.formatLabels(labels), metrics.dbReadLocks))
        name = "p4_locks_db_write"
        lines.extend(self.metricsHeader(name, "Database write locks", "gauge"))
        lines.append("%s%s %s" % (name, self.formatLabels(labels), metrics.dbWriteLocks))
        name = "p4_locks_cliententity_read"
        lines.extend(self.metricsHeader(name, "clientEntity read locks", "gauge"))
        lines.append("%s%s %s" % (name, self.formatLabels(labels), metrics.clientEntityReadLocks))
        name = "p4_locks_cliententity_write"
        lines.extend(self.metricsHeader(name, "clientEntity write locks", "gauge"))
        lines.append("%s%s %s" % (name, self.formatLabels(labels), metrics.clientEntityWriteLocks))
        name = "p4_locks_meta_read"
        lines.extend(self.metricsHeader(name, "meta db read locks", "gauge"))
        lines.append("%s%s %s" % (name, self.formatLabels(labels), metrics.metaReadLocks))
        name = "p4_locks_meta_write"
        lines.extend(self.metricsHeader(name, "meta db write locks", "gauge"))
        lines.append("%s%s %s" % (name, self.formatLabels(labels), metrics.metaWriteLocks))
        name = "p4_locks_cmds_blocked"
        lines.extend(self.metricsHeader(name, "cmds blocked by locks", "gauge"))
        lines.append("%s%s %s" % (name, self.formatLabels(labels), metrics.blockedCommands))
        if metrics.tcp is not None:
            tcp_metrics = metrics.tcp
            tcp_values = [
                ("p4_tcp_collection_success", "Whether ss TCP collection succeeded", "gauge",
                 tcp_metrics.collection_success)
            ]
            if tcp_metrics.collection_success:
                tcp_values.extend([
                    ("p4_tcp_established_connections", "Established TCP connections to p4d", "gauge",
                     tcp_metrics.established_connections),
                    ("p4_tcp_send_queue_bytes", "Total TCP send queue bytes for p4d connections", "gauge",
                     tcp_metrics.send_queue_bytes),
                    ("p4_tcp_receive_queue_bytes", "Total TCP receive queue bytes for p4d connections", "gauge",
                     tcp_metrics.receive_queue_bytes),
                    ("p4_tcp_max_send_queue_bytes", "Largest TCP send queue for a p4d connection", "gauge",
                     tcp_metrics.max_send_queue_bytes),
                    ("p4_tcp_persist_connections", "TCP connections with a persist timer", "gauge",
                     tcp_metrics.persist_connections),
                    ("p4_tcp_rtt_mean_seconds", "Mean RTT of p4d TCP connections with RTT data", "gauge",
                     (tcp_metrics.rtt_total_ms / tcp_metrics.rtt_samples / 1000.0
                      if tcp_metrics.rtt_samples else 0)),
                    ("p4_tcp_rtt_max_seconds", "Maximum RTT of p4d TCP connections with RTT data", "gauge",
                     tcp_metrics.rtt_max_ms / 1000.0),
                    ("p4_tcp_rtt_samples", "Number of p4d TCP connections with RTT data", "gauge",
                     tcp_metrics.rtt_samples),
                    ("p4_tcp_retransmitting_connections", "TCP connections currently retransmitting", "gauge",
                     tcp_metrics.retransmitting_connections),
                ])
            for name, help_text, metric_type, value in tcp_values:
                lines.extend(self.metricsHeader(name, help_text, metric_type))
                lines.append("%s%s %s" % (name, self.formatLabels(labels), value))
            if tcp_metrics.collection_success and tcp_metrics.retransmissions_total is not None:
                name = "p4_tcp_retransmissions_total"
                lines.extend(self.metricsHeader(name, "TCP retransmissions observed since collection began",
                                                "counter"))
                lines.append("%s%s %s" % (
                    name, self.formatLabels(labels), tcp_metrics.retransmissions_total))
        return lines

    def writeMetrics(self, lines):
        fname = os.path.join(self.options.metrics_root, self.metrics_file)
        self.logger.debug("Writing to metrics file: %s", fname)
        self.logger.debug("Metrics: %s\n", "\n".join(lines))
        tmpfname = fname + ".tmp"
        with open(tmpfname, "w") as f:
            f.write("\n".join(lines))
            f.write("\n")
        os.chmod(tmpfname, 0o644)
        os.rename(tmpfname, fname)

    def formatLog(self, metrics):
        prefix = self.now.strftime("%Y-%m-%d %H:%M:%S")
        lines = []
        if not metrics.msgs:
            lines.append("%s no blocked commands" % prefix)
        else:
            for m in metrics.msgs:
                lines.append("%s %s" % (prefix, m))
        return lines

    def writeLog(self, lines):
        with open(self.options.log, "a") as f:
            f.write("\n".join(lines))
            f.write("\n")

    def collectTcpMetrics(self, p4port):
        """Collect and aggregate established sockets on the configured p4d port."""
        tcp_metrics = TcpMetrics()
        port = tcp_port_from_p4port(p4port)
        if port is None:
            self.logger.warning("Cannot collect TCP metrics: invalid P4PORT value %r", p4port)
            return tcp_metrics

        command = ["ss", "-H", "-tineop", "state", "established", "sport", "=", ":{}".format(port)]
        for privileged in (True, False):
            attempt = ["sudo", "-n"] + command if privileged else command
            self.logger.debug("Running: %s", " ".join(attempt))
            try:
                result = subprocess.run(attempt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        universal_newlines=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired) as error:
                if privileged:
                    self.logger.warning("Could not run ss with sudo: %s; retrying without sudo", error)
                    continue
                self.logger.warning("Could not collect TCP connections with ss: %s", error)
                return tcp_metrics
            if self.tcp_monitoring_verbose:
                self.logger.debug("Output:\n%s", result.stdout)
            if result.returncode:
                if privileged:
                    self.logger.warning("sudo ss failed (exit %d): %s; retrying without sudo",
                                        result.returncode, result.stderr.strip())
                    continue
                self.logger.warning("ss TCP collection failed (exit %d): %s",
                                    result.returncode, result.stderr.strip())
                return tcp_metrics
            break
        if result.stderr.strip():
            self.logger.warning("ss TCP collection reported: %s", result.stderr.strip())

        try:
            tcp_metrics = aggregate_tcp_metrics(parse_ss_output(result.stdout))
        except ValueError as error:
            self.logger.warning("Could not parse ss TCP output: %s", error)
            return TcpMetrics()

        state_file = os.path.join(
            self.options.metrics_root, self.metrics_file + ".tcp-state.json")
        update_tcp_retransmission_counter(tcp_metrics, state_file, self.logger)
        return tcp_metrics

    def formatTcpLog(self, tcp_metrics, monitor_commands):
        """Format ss socket details with the matching p4 monitor user and command."""
        prefix = self.now.strftime("%Y-%m-%d %H:%M:%S")
        lines = ["{} Summary TCP data".format(prefix)]
        if not tcp_metrics.collection_success:
            lines.append("{} TCP collection failed".format(prefix))
        for connection in tcp_metrics.connections:
            pid = connection["pid"]
            monitor_pid = monitor_commands.get(pid) if pid else None
            user = monitor_pid.user if monitor_pid else "unknown"
            command = monitor_pid.cmd if monitor_pid else "unknown"
            prog = monitor_pid.prog if monitor_pid else "unknown"
            lines.append(
                "{} TCP {} -> {} recvq={} sendq={} pid={} user={!r} cmd={!r} prog={!r} details={!r}".format(
                    prefix, connection["local"], connection["peer"], connection["recvq"],
                    connection["sendq"], pid or "unknown", user, command, prog, connection["details"]))
        lines.append("")
        return lines

    def formatTcpAnalysis(self, tcp_metrics, monitor_commands):
        """Log flagged sockets as investigation hints, not diagnoses."""
        if not tcp_metrics.collection_success:
            return []
        prefix = self.now.strftime("%Y-%m-%d %H:%M:%S")
        lines = ["{} Potential TCP problem connections (investigation hints, not diagnoses)".format(prefix)]
        for connection in tcp_metrics.connections:
            flags = connection.get("flags", [])
            if not flags:
                continue
            pid = connection["pid"]
            monitor_pid = monitor_commands.get(pid) if pid else None
            rtt = ("{:.3f}/{:.3f}ms".format(connection["rtt_ms"], connection["rttvar_ms"])
                   if connection["rtt_ms"] is not None else "n/a")
            lines.append(
                "{} TCP {} -> {} recvq={} sendq={} rtt={} retrans_current={} retrans_total={} "
                "delta={} timer={} pid={} user={!r} cmd={!r} prog={!r} [{}]".format(
                    prefix, connection["local"], connection["peer"], connection["recvq"],
                    connection["sendq"], rtt,
                    connection["retrans_current"] if connection["retrans_current"] is not None else "n/a",
                    connection["retrans_total"] if connection["retrans_total"] is not None else "n/a",
                    connection["retrans_delta"] if connection["retrans_delta"] is not None else "n/a",
                    connection["timer"] or "n/a", pid or "unknown",
                    monitor_pid.user if monitor_pid else "unknown",
                    monitor_pid.cmd if monitor_pid else "unknown",
                    monitor_pid.prog if monitor_pid else "unknown", "; ".join(flags)))
        if len(lines) == 1:
            if not self.tcp_monitoring_verbose:
                return []
            lines.append("{} No potential TCP problem connections detected".format(prefix))
        lines.append("")
        return lines

    def getLslocksVer(self, ver):
        # lslocks from util-linux 2.23.2
        try:
            return ver.split()[-1]
        except Exception:
            return "1.0"

    def findBlockers(self, metrics):
        lblockers = [metrics.blockingCommands[x] for x in metrics.blockingCommands]
        lblockers.sort(key=lambda x: x.elapsed)  # Newest first
        blines = []
        if lblockers:
            blines.append("Blocking commands by oldest, with count")
        # Check if blocked files have children, grand-children etc who are blocked!
        self.blocking_tree = build_blocking_tree(self.logger, metrics.blockingCommands)
        blockingCounts = count_blocking(self.blocking_tree)
        verbose_tree = tree_with_metadata(self.blocking_tree, metrics.blockingCommands, metrics.monitorCommands, blockingCounts)
        self.logger.debug("Blocking tree:\npid, user [table,] cmd, args\n" + json.dumps(verbose_tree, indent=4))
        tree_context = self.build_tree_context(metrics, blockingCounts)
        lblockers.sort(key=lambda x: x.elapsed, reverse=True)  # Oldest first
        for b in lblockers:
            if not b.pid in blockingCounts:
                continue
            blocking_str = f"{'/'.join(map(str, blockingCounts[b.pid]))}"
            bcount = sum(blockingCounts[b.pid])
            blines.append("blocking cmd: elapsed %s, pid %s, user %s, cmd %s, blocking directly/indirectly: %s, total %d" % (
                b.elapsed, b.pid, b.user, b.cmd, blocking_str, bcount))
        blines.append("blocking totals: %d" % (metrics.blockedCommands))
        return blines, verbose_tree, tree_context

    def build_tree_context(self, metrics, blockingCounts):
        """Build the context used for the Slack 'detailed' notification style.

        Includes rendered tree sections, detection time, and the elapsed runtime
        of the longest-running root blocker. Command elapsed time is not a lock
        acquisition time, so no lock-start timestamp is inferred from it.
        """
        sections = build_slack_tree_sections(
            self.blocking_tree, metrics.blockingCommands, metrics.monitorCommands, blockingCounts)
        root_blocker_keys = []
        for pid in self.blocking_tree:
            blocker = metrics.blockingCommands.get(pid)
            table = blocker.table if blocker else ""
            root_blocker_keys.append("{}|{}".format(pid, table))
        oldest_elapsed = None
        max_seconds = -1
        for pid in self.blocking_tree:
            b = metrics.blockingCommands.get(pid)
            secs = _parse_elapsed_seconds(b.elapsed if b else None)
            if secs is not None and secs > max_seconds:
                max_seconds = secs
                oldest_elapsed = b.elapsed
        return {
            "sections": sections,
            "root_blocker_keys": root_blocker_keys,
            "duration": oldest_elapsed,
            "detected_at": self.now,
            "tzname": time.strftime("%Z"),
        }

    def parseTestFile(self):
        # Parses test file and outputs result
        # DEBUG 2024-04-03 23:57:02,118 monitor_locks.py 137: Running: sudo lslocks -o +BLOCKER -J
        # DEBUG 2024-04-03 23:57:02,211 monitor_locks.py 144: Output:
        # {
        # "locks": [
        #     {"command":"snapd", "pid":1249, "type":"FLOCK", "size":null, "mode":"WRITE", "m":false, "start":0, "end":0, "path":"/var/lib/snapd/state.lock", "blocker":null},
        # }
        #
        # DEBUG 2024-04-03 23:57:02,211 monitor_locks.py 137: Running: /p4/1/bin/p4_1 -u p4sdp -p ssl:1667 -F "%id% %runstate% %user% %elapsed% %function% %args%" monitor show -al
        # DEBUG 2024-04-03 23:57:02,313 monitor_locks.py 144: Output:
        # 2030 B svc_master-1666 05:24:42 ldapsync -g -i 1800
        # 162476 I svc_p4d_fs_brk 00:00:01 IDLE none
        #
        # Real (DEBUG-level) log files also contain other "Running:"/"Output:" blocks
        # (e.g. "info -s") and self-produced debug dumps (e.g. the "Blocking tree:" JSON
        # dump), which are not lock/monitor data and must be ignored rather than
        # mistaken for the start of a new block just because a line happens to start
        # with "{" or "COMMAND".
        locklines = []
        monlines = []
        timestamp = ""
        isJSON = True
        last_running_cmd = ""
        # stage: 0 = idle/skipping, waiting for the lslocks Output: block
        #        1 = accumulating lock output
        #        2 = idle/skipping, waiting for the monitor show Output: block
        #        3 = accumulating monitor output
        stage = 0
        with open(self.options.test_file, "r") as f:
            for line in f:
                line = line.rstrip()
                if "Running:" in line:
                    last_running_cmd = line
                    continue
                if stage in (0, 2) and line.endswith("Output:"):
                    if stage == 0 and "+BLOCKER" in last_running_cmd:
                        stage = 1
                        locklines = []
                        isJSON = True
                    elif stage == 2 and "monitor show" in last_running_cmd:
                        stage = 3
                        monlines = []
                        timestamp = line[6:25] + " "
                    # else: output of some other command (e.g. "info -s"); ignore it
                    continue
                if stage == 1:
                    locklines.append(line)
                    if line.startswith("COMMAND"): # Non-JSON
                        isJSON = False
                    if isJSON and line == "}":
                        stage = 2
                    if not isJSON and "parsed TextLockInfo:" in line:
                        ind = line.index("{")
                        locklines = line[ind:].replace("'", '"')
                        locklines = locklines.replace(" None", " null")
                        stage = 2
                    if not isJSON and line == "":
                        stage = 2
                    continue
                if stage == 3:
                    if line == "":
                        self.process_entry(locklines, monlines, timestamp, isJSON)
                        locklines = []
                        monlines = []
                        stage = 0
                    else:
                        monlines.append(line)
                    continue
                # stage 0 or 2 with no matching Output: trigger: ignore the line
                # (e.g. content of an unrelated command's output, or a debug JSON dump)
        if monlines or locklines:
            self.process_entry(locklines, monlines, timestamp, isJSON)

    def process_entry(self, locklines, monlines, timestamp, isJSON):
        if isJSON:
            metrics = self.findLocks("\n".join(locklines), "\n".join(monlines))
        else:
            metrics = self.findLocks(locklines, "\n".join(monlines))
        self.writeLog(self.formatLog(metrics))
        blines, verbose_tree, tree_context = self.findBlockers(metrics)
        self.writeLog([timestamp + x for x in blines])
        self.writeMetrics(self.formatMetrics(metrics))
        if self.notifier:
            force = getattr(self.options, 'notify_test', False)
            self.notifier.maybe_notify(metrics.blockedCommands, blines, metrics.msgs,
                                       blocking_tree=verbose_tree, tree_context=tree_context, force=force,
                                       server_info_lines=self.server_info_lines)

    def run(self):
        """Runs script"""
        if self.options.test_file:
            self.parseTestFile()
            return
        p4cmd = "%s -u %s -p %s" % (os.environ["P4BIN"], os.environ["P4USER"], os.environ["P4PORT"])
        verdata = self.run_cmd("lslocks -V")
        locksver = self.getLslocksVer(verdata)
        lockcmd = "sudo lslocks -o +BLOCKER"    # Try sudo
        # If lslocks can't return JSON we parse it into JSON ourselves
        if locksver > "2.26":
            lockcmd += " -J"
            lockdata = self.run_cmd(lockcmd)
            if not lockdata:
                lockcmd = lockcmd.replace("sudo ", "")
                lockdata = self.run_cmd(lockcmd)
        else:
            lockdata = self.run_cmd(lockcmd)
            if not lockdata:
                lockcmd = lockcmd.replace("sudo ", "")
                lockdata = self.run_cmd(lockcmd)
            lockdata = self.parseTextLockInfo(lockdata)
        infodata = self.run_cmd('{0} info -s'.format(p4cmd))
        self.server_info_lines = self.extract_server_info_lines(infodata)
        mondata = self.run_cmd(
            '{0} -F "%id%|%prog%|%runstate% %user% %elapsed% %function% %args%" monitor show -ale'.format(p4cmd))
        metrics = self.findLocks(lockdata, mondata)
        if self.tcp_monitoring:
            metrics.tcp = self.collectTcpMetrics(os.environ.get("P4PORT"))
            if self.tcp_monitoring_verbose:
                self.writeLog(self.formatTcpLog(metrics.tcp, metrics.monitorCommands))
        self.writeLog(self.formatLog(metrics))
        timestamp = self.now.strftime("%Y-%m-%d %H:%M:%S ")
        blines, verbose_tree, tree_context = self.findBlockers(metrics)
        self.writeLog([timestamp + x for x in blines])
        if self.tcp_monitoring:
            tcp_analysis = self.formatTcpAnalysis(metrics.tcp, metrics.monitorCommands)
            if tcp_analysis:
                self.writeLog(tcp_analysis)
        self.writeMetrics(self.formatMetrics(metrics))
        if self.notifier:
            force = getattr(self.options, 'notify_test', False)
            self.notifier.maybe_notify(metrics.blockedCommands, blines, metrics.msgs,
                                       blocking_tree=verbose_tree, tree_context=tree_context,
                                       force=force, server_info_lines=self.server_info_lines)


if __name__ == '__main__':
    """ Main Program"""
    obj = P4Monitor(*sys.argv[1:])
    obj.run()
