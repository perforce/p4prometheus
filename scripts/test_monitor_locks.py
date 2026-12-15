#!/usr/bin/env python3
# # -*- encoding: UTF8 -*-
# Test harness for monitor_locks.py

from __future__ import print_function

import sys
import unittest
import os
import json
import datetime
import logging
import tempfile
from unittest import mock

curr_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(curr_dir))

import monitor_locks
from monitor_locks import (P4Monitor, Notifier, build_slack_tree_sections, get_metrics_file_name,
                           remove_legacy_metrics_file, remove_stale_server_metrics_files,
                           resolve_notification_secret_env, MonitorMetrics, MonitorPid,
                           aggregate_tcp_metrics, parse_ss_output, tcp_port_from_p4port,
                           update_tcp_retransmission_counter)

# os.environ["LOGS"] = "."
# LOGGER_NAME = "testMonitorMetrics"
# LOG_FILE = "log-testMonitorMetrics.log"


class TestMonitorMetrics(unittest.TestCase):
    # def __init__(self, methodName='runTest'):
    #     super(TestMonitorMetrics, self).__init__(LOGGER_NAME, LOG_FILE, methodName=methodName)

    def setUp(self):
        pass

    def tearDown(self):
        pass

    @unittest.skipUnless(monitor_locks.HAS_YAML, "PyYAML is required for config tests")
    def testTcpMonitoringConfiguration(self):
        with tempfile.TemporaryDirectory() as test_dir:
            config_file = os.path.join(test_dir, "config.yaml")
            for content, expected, verbose in (
                    ("", True, False), ("tcp_monitoring: true\n", True, False),
                    ("tcp_monitoring: false\n", False, False),
                    ("tcp_monitoring_verbose: true\n", True, True),
                    ("tcp_monitoring_verbose: false\n", True, False)):
                with self.subTest(content=content):
                    with open(config_file, "w") as file_handle:
                        file_handle.write(content + "notifications:\n  min_blocked_commands: 17\n")
                    obj = P4Monitor("--config", config_file)
                    self.assertIs(obj.tcp_monitoring, expected)
                    self.assertIs(obj.tcp_monitoring_verbose, verbose)
                    self.assertEqual(17, obj.notifier.min_blocked)
            for key in ("tcp_monitoring", "tcp_monitoring_verbose"):
                with self.subTest(invalid=key):
                    with open(config_file, "w") as file_handle:
                        file_handle.write('{}: "false"\n'.format(key))
                    with self.assertRaisesRegex(ValueError, key + " must be a YAML boolean"):
                        P4Monitor("--config", config_file)
        self.assertTrue(P4Monitor().tcp_monitoring)
        self.assertFalse(P4Monitor().tcp_monitoring_verbose)

    @unittest.skipUnless(monitor_locks.HAS_YAML, "PyYAML is required for config tests")
    def testDisabledTcpMonitoringKeepsLockCollection(self):
        with tempfile.TemporaryDirectory() as test_dir:
            config_file = os.path.join(test_dir, "config.yaml")
            with open(config_file, "w") as file_handle:
                file_handle.write("tcp_monitoring: false\ntcp_monitoring_verbose: true\n")
            obj = P4Monitor("--config", config_file, "--metrics-root", test_dir)
            obj.notifier = mock.Mock()
            state_file = os.path.join(test_dir, obj.metrics_file + ".tcp-state.json")
            with open(state_file, "w") as file_handle:
                file_handle.write("saved state")
            with mock.patch.dict(os.environ, {"P4BIN": "p4", "P4USER": "p4sdp", "P4PORT": "1666"}):
                with mock.patch.object(obj, "run_cmd", side_effect=[
                    "lslocks from util-linux 2.40", "{}", "", "420 R fred 00:00:10 sync //..."
                ]), mock.patch.object(obj, "collectTcpMetrics") as collect_tcp, \
                        mock.patch.object(obj, "writeLog") as write_log, \
                        mock.patch.object(obj, "writeMetrics") as write_metrics:
                    obj.run()

            collect_tcp.assert_not_called()
            log_lines = [line for call in write_log.call_args_list for line in call[0][0]]
            self.assertFalse(any("TCP" in line for line in log_lines))
            metric_lines = write_metrics.call_args[0][0]
            self.assertTrue(any(line.startswith("p4_locks_cmds_blocked") for line in metric_lines))
            self.assertFalse(any("p4_tcp_" in line for line in metric_lines))
            obj.notifier.maybe_notify.assert_called_once()
            with open(state_file) as file_handle:
                self.assertEqual("saved state", file_handle.read())

    def testSdpMetricsFileNameAndLegacyCleanup(self):
        self.assertEqual("locks-1-p4d_edge_hq.prom", get_metrics_file_name("1", "p4d_edge_hq"))
        self.assertEqual("locks.prom", get_metrics_file_name(None, ""))

        with tempfile.TemporaryDirectory() as metrics_dir:
            legacy_file = os.path.join(metrics_dir, "locks.prom")
            with open(legacy_file, "w") as file_handle:
                file_handle.write("legacy metrics\n")

            logger = mock.Mock()
            remove_legacy_metrics_file(metrics_dir, logger)

            self.assertFalse(os.path.exists(legacy_file))
            logger.info.assert_called_once_with("Removed legacy metrics file: %s", legacy_file)

    def testStaleSdpMetricsFileCleanup(self):
        with tempfile.TemporaryDirectory() as metrics_dir:
            current_file = os.path.join(metrics_dir, "locks-1-p4d_edge_hq.prom")
            stale_file = os.path.join(metrics_dir, "locks-1-p4d_edge_old.prom")
            other_instance_file = os.path.join(metrics_dir, "locks-2-p4d_edge_other.prom")
            for filename in (current_file, stale_file, other_instance_file):
                with open(filename, "w") as file_handle:
                    file_handle.write("metrics\n")

            remove_stale_server_metrics_files(metrics_dir, "1", "p4d_edge_hq", mock.Mock())

            self.assertTrue(os.path.exists(current_file))
            self.assertFalse(os.path.exists(stale_file))
            self.assertTrue(os.path.exists(other_instance_file))

    def testParseAndAggregateSsOutput(self):
        output = """0 588 10.0.0.1:1666 10.0.0.2:45678 timer:(persist,1.416ms,0) uid:1000 ino:123 sk:abcd users:(("p4d",pid=420,fd=6))
         cubic rtt:61.783/0.078 bytes_retrans:728 segs_out:370 retrans:0/15
0 0 10.0.0.1:1666 10.0.0.3:45679 uid:1000 ino:124 sk:ef01 users:(("p4d_1",pid=421,fd=7))
         cubic rtt:200/1 retrans:1/5
"""
        self.assertEqual(1666, tcp_port_from_p4port("ssl:perforce.example:1666"))
        self.assertEqual(1666, tcp_port_from_p4port("1666"))
        self.assertIsNone(tcp_port_from_p4port("rsh:p4d"))

        records = parse_ss_output(output)
        metrics = aggregate_tcp_metrics(records)
        self.assertEqual(1, metrics.collection_success)
        self.assertEqual(2, metrics.established_connections)
        self.assertEqual(588, metrics.send_queue_bytes)
        self.assertEqual(0, metrics.receive_queue_bytes)
        self.assertEqual(588, metrics.max_send_queue_bytes)
        self.assertEqual(1, metrics.persist_connections)
        self.assertEqual(2, metrics.rtt_samples)
        self.assertAlmostEqual(0.1308915, metrics.rtt_total_ms / metrics.rtt_samples / 1000)
        self.assertAlmostEqual(0.2, metrics.rtt_max_ms / 1000)
        self.assertEqual(1, metrics.retransmitting_connections)
        self.assertEqual("420", records[0]["pid"])
        self.assertEqual("421", records[1]["pid"])

    def testTcpMetricsAndMonitorLogEnrichment(self):
        obj = P4Monitor()
        obj.serverid_label = 'serverid="p4d_edge"'
        obj.sdpinst_label = 'sdpinst="1"'
        metrics = aggregate_tcp_metrics(parse_ss_output(
            '0 500 10.0.0.1:1666 10.0.0.2:45678 sk:abcd users:(("p4d",pid=420,fd=6))\n'
            '  cubic rtt:50/1 retrans:0/3\n'
            '0 0 10.0.0.1:1666 10.0.0.3:45679 sk:ef01 users:(("p4d",pid=999,fd=7))\n'))
        metrics.retransmissions_total = 3
        metric_state = MonitorMetrics()
        metric_state.tcp = metrics
        monitor_commands = {
            "420": MonitorPid("420", "fred", "sync", "//...", "00:00:10", "P4 Command Line Client")
        }

        metric_lines = [line for line in obj.formatMetrics(metric_state)
                        if line.startswith("p4_tcp_")]
        self.assertIn('p4_tcp_established_connections{serverid="p4d_edge",sdpinst="1"} 2',
                      metric_lines)
        self.assertIn('p4_tcp_retransmissions_total{serverid="p4d_edge",sdpinst="1"} 3',
                      metric_lines)
        self.assertFalse(any("peer=" in line or "pid=" in line for line in metric_lines))

        log_lines = obj.formatTcpLog(metrics, monitor_commands)
        self.assertTrue(log_lines[0].endswith("Summary TCP data"))
        self.assertIn("pid=420 user='fred' cmd='sync' prog='P4 Command Line Client'", log_lines[1])
        self.assertIn("pid=999 user='unknown' cmd='unknown' prog='unknown'", log_lines[2])
        self.assertEqual("", log_lines[-1])

    def testTcpRetransmissionCounterPersistsSocketDeltas(self):
        with tempfile.TemporaryDirectory() as state_dir:
            state_file = os.path.join(state_dir, "tcp-state.json")

            def sample(retrans_total):
                output = ("0 0 10.0.0.1:1666 10.0.0.2:45678 sk:abcd\n"
                          "  retrans:0/{}\n".format(retrans_total))
                metrics = aggregate_tcp_metrics(parse_ss_output(output))
                update_tcp_retransmission_counter(metrics, state_file, logging.getLogger("test"))
                return metrics.retransmissions_total

            self.assertEqual(0, sample(7))
            self.assertEqual(3, sample(10))
            self.assertEqual(3, sample(2))
            self.assertEqual(5, sample(4))

    def testTcpAnalysisAcrossRunsAndLegacyState(self):
        obj = P4Monitor()
        with tempfile.TemporaryDirectory() as state_dir:
            state_file = os.path.join(state_dir, "tcp-state.json")
            key = "abcd|10.0.0.1:1666|10.0.0.2:45678"
            with open(state_file, "w") as file_handle:
                json.dump({"total": 12, "sockets": {key: 5}}, file_handle)

            def sample(retrans, sendq, rtt, cookie="abcd", timer=""):
                output = (
                    '0 {} 10.0.0.1:1666 10.0.0.2:45678 sk:{} {} '
                    'users:(("p4d",pid=420,fd=6))\n'
                    '  rtt:{}/1 retrans:0/{}\n'
                ).format(sendq, cookie, timer, rtt, retrans)
                metrics = aggregate_tcp_metrics(parse_ss_output(output))
                update_tcp_retransmission_counter(metrics, state_file, obj.logger)
                return metrics

            first = sample(6, 1048576, 150)
            self.assertEqual(13, first.retransmissions_total)
            self.assertEqual(["retrans+1"], first.connections[0]["flags"])
            second = sample(9, 1048576, 150, timer="timer:(persist,1sec,0)")
            self.assertEqual(16, second.retransmissions_total)
            self.assertEqual(
                ["retrans+3", "persist (peer receive window closed)",
                 "sendq sustained", "high RTT sustained"],
                second.connections[0]["flags"])
            log_lines = obj.formatTcpAnalysis(
                second, {"420": MonitorPid("420", "fred", "sync", "", "00:00:10")})
            self.assertIn("delta=3", log_lines[1])
            self.assertIn("rtt=150.000/1.000ms", log_lines[1])
            self.assertIn("user='fred' cmd='sync'", log_lines[1])
            self.assertIn("sendq sustained; high RTT sustained", log_lines[1])
            self.assertEqual("", log_lines[-1])

            changed_socket = sample(30, 1048576, 150, cookie="ef01")
            self.assertEqual(16, changed_socket.retransmissions_total)
            self.assertEqual([], changed_socket.connections[0]["flags"])
            self.assertEqual([], obj.formatTcpAnalysis(changed_socket, {}))
            obj.tcp_monitoring_verbose = True
            self.assertIn("No potential TCP problem connections", obj.formatTcpAnalysis(
                changed_socket, {})[1])

    def testTcpAnalysisWithoutRetransmissionData(self):
        with tempfile.TemporaryDirectory() as state_dir:
            state_file = os.path.join(state_dir, "tcp-state.json")
            output = ('0 1048576 10.0.0.1:1666 10.0.0.2:45678 sk:abcd\n'
                      '  rtt:150/1\n')
            for _ in range(2):
                metrics = aggregate_tcp_metrics(parse_ss_output(output))
                update_tcp_retransmission_counter(metrics, state_file, logging.getLogger("test"))
            self.assertEqual(["sendq sustained", "high RTT sustained"],
                             metrics.connections[0]["flags"])
            self.assertIsNone(metrics.connections[0]["retrans_delta"])

    def testTcpAnalysisPersistWithoutCookie(self):
        obj = P4Monitor()
        with tempfile.TemporaryDirectory() as state_dir:
            metrics = aggregate_tcp_metrics(parse_ss_output(
                '0 1048576 10.0.0.1:1666 10.0.0.2:45678 timer:(persist,1sec,0)\n'
                '  rtt:150/1 retrans:0/7\n'))
            for _ in range(2):
                update_tcp_retransmission_counter(
                    metrics, os.path.join(state_dir, "state"), obj.logger)
            self.assertEqual(["persist (peer receive window closed)"], metrics.connections[0]["flags"])
            self.assertIsNone(metrics.connections[0]["retrans_delta"])
            self.assertIn("delta=n/a", obj.formatTcpAnalysis(metrics, {})[1])

    def testRunWritesTcpSummaryBeforeAnalysis(self):
        obj = P4Monitor()
        obj.tcp_monitoring_verbose = True
        tcp_metrics = aggregate_tcp_metrics(parse_ss_output(
            '0 0 10.0.0.1:1666 10.0.0.2:45678 timer:(persist,1sec,0) '
            'users:(("p4d",pid=420,fd=6))\n'))
        with tempfile.TemporaryDirectory() as state_dir:
            update_tcp_retransmission_counter(tcp_metrics, os.path.join(state_dir, "state"),
                                              obj.logger)
            with mock.patch.dict(os.environ, {"P4BIN": "p4", "P4USER": "p4sdp", "P4PORT": "1666"}):
                with mock.patch.object(obj, "run_cmd", side_effect=[
                    "lslocks from util-linux 2.40", "{}", "",
                    "420|P4 Command Line Client|R fred 00:00:10 sync //..."
                ]) as run_cmd, mock.patch.object(obj, "collectTcpMetrics", return_value=tcp_metrics), \
                        mock.patch.object(obj, "findBlockers", return_value=(["blocking totals: 0"], {}, {})), \
                        mock.patch.object(obj, "writeLog") as write_log, \
                        mock.patch.object(obj, "writeMetrics"):
                    obj.run()

            logs = [call[0][0] for call in write_log.call_args_list]
            self.assertTrue(logs[0][0].endswith("Summary TCP data"))
            self.assertIn("user='fred' cmd='sync' prog='P4 Command Line Client'", logs[0][1])
            self.assertEqual("", logs[0][-1])
            self.assertIn("blocking totals: 0", logs[-2][0])
            self.assertIn("Potential TCP problem connections", logs[-1][0])
            self.assertIn("persist (peer receive window closed)", logs[-1][1])
            self.assertIn("prog='P4 Command Line Client'", logs[-1][1])
            self.assertIn('"%id%|%prog%|%runstate% %user% %elapsed% %function% %args%" monitor show -ale',
                          run_cmd.call_args_list[-1][0][0])

    def testRunLogsOnlyTcpProblemsByDefault(self):
        obj = P4Monitor()
        tcp_metrics = aggregate_tcp_metrics(parse_ss_output(
            '0 0 10.0.0.1:1666 10.0.0.2:45678 timer:(persist,1sec,0) '
            'users:(("p4d",pid=420,fd=6))\n'
            '0 0 10.0.0.1:1666 10.0.0.3:45679 sk:abcd\n'))
        with tempfile.TemporaryDirectory() as state_dir:
            update_tcp_retransmission_counter(tcp_metrics, os.path.join(state_dir, "state"),
                                              obj.logger)
            with mock.patch.dict(os.environ, {"P4BIN": "p4", "P4USER": "p4sdp", "P4PORT": "1666"}):
                with mock.patch.object(obj, "run_cmd", side_effect=[
                    "lslocks from util-linux 2.40", "{}", "",
                    "420|P4 Command Line Client|R fred 00:00:10 sync //..."
                ]), mock.patch.object(obj, "collectTcpMetrics", return_value=tcp_metrics), \
                        mock.patch.object(obj, "writeLog") as write_log, \
                        mock.patch.object(obj, "writeMetrics") as write_metrics:
                    obj.run()

            logs = [line for call in write_log.call_args_list for line in call[0][0]]
            self.assertFalse(any("Summary TCP data" in line for line in logs))
            self.assertTrue(any("persist (peer receive window closed)" in line and "user='fred'" in line
                                for line in logs))
            self.assertFalse(any("10.0.0.3:45679" in line for line in logs))
            self.assertIn("p4_tcp_established_connections 2", write_metrics.call_args[0][0])

    def testTcpCollectionCommandAndFailureMetrics(self):
        output = '0 0 10.0.0.1:1666 10.0.0.2:45678 sk:abcd\n  cubic rtt:50/1\n'
        with tempfile.TemporaryDirectory() as metrics_dir:
            obj = P4Monitor()
            obj.options.metrics_root = metrics_dir
            completed = mock.Mock(returncode=0, stdout=output, stderr="")
            with mock.patch.object(monitor_locks.subprocess, "run",
                                   return_value=completed) as run:
                with self.assertLogs(obj.logger, level="DEBUG") as logs:
                    metrics = obj.collectTcpMetrics("ssl:perforce.example:1666")

            self.assertEqual(1, metrics.collection_success)
            self.assertEqual(1, metrics.established_connections)
            self.assertEqual(":1666", run.call_args[0][0][-1])
            self.assertEqual(["sudo", "-n", "ss"], run.call_args[0][0][:3])
            self.assertEqual(1, run.call_count)
            self.assertTrue(any("Running: sudo -n ss -H -tineop state established sport = :1666" in line
                                for line in logs.output))
            self.assertFalse(any("Output:\n" + output in line for line in logs.output))
            state_file = os.path.join(metrics_dir, obj.metrics_file + ".tcp-state.json")
            self.assertTrue(os.path.exists(state_file))
            self.assertEqual(0o600, os.stat(state_file).st_mode & 0o777)

            failed = mock.Mock(returncode=1, stdout="partial output\n", stderr="ss unavailable")
            with mock.patch.object(monitor_locks.subprocess, "run", return_value=failed):
                with self.assertLogs(obj.logger, level="DEBUG") as logs:
                    failed_metrics = obj.collectTcpMetrics("1666")
            self.assertFalse(any("Output:\npartial output\n" in line for line in logs.output))
            self.assertTrue(any("ss TCP collection failed" in line for line in logs.output))
            self.assertTrue(any("retrying without sudo" in line for line in logs.output))
            obj.tcp_monitoring_verbose = True
            with mock.patch.object(monitor_locks.subprocess, "run", return_value=completed):
                with self.assertLogs(obj.logger, level="DEBUG") as logs:
                    obj.collectTcpMetrics("1666")
            self.assertTrue(any("Output:\n" + output in line for line in logs.output))
            metric_state = MonitorMetrics()
            metric_state.tcp = failed_metrics
            tcp_lines = [line for line in obj.formatMetrics(metric_state)
                         if line.startswith("p4_tcp_") and not line.startswith("#")]
            self.assertEqual(["p4_tcp_collection_success 0"], tcp_lines)

    def testTcpCollectionFallsBackWithoutSudo(self):
        output = '0 0 10.0.0.1:1666 10.0.0.2:45678 sk:abcd\n'
        failed = mock.Mock(returncode=1, stdout="", stderr="password required")
        completed = mock.Mock(returncode=0, stdout=output, stderr="")
        failures = [
            failed,
            FileNotFoundError("sudo not found"),
            monitor_locks.subprocess.TimeoutExpired("sudo", 10),
        ]
        with tempfile.TemporaryDirectory() as metrics_dir:
            obj = P4Monitor()
            obj.options.metrics_root = metrics_dir
            for failure in failures:
                with self.subTest(failure=failure):
                    with mock.patch.object(monitor_locks.subprocess, "run",
                                           side_effect=[failure, completed]) as run:
                        with self.assertLogs(obj.logger, level="DEBUG") as logs:
                            metrics = obj.collectTcpMetrics("1666")
                    self.assertEqual(1, metrics.collection_success)
                    self.assertEqual(1, metrics.established_connections)
                    self.assertEqual(["sudo", "-n", "ss"], run.call_args_list[0][0][0][:3])
                    self.assertEqual("ss", run.call_args_list[1][0][0][0])
                    self.assertTrue(any("retrying without sudo" in line for line in logs.output))
                    self.assertTrue(any("Running: ss -H -tineop" in line for line in logs.output))

    def testFindLocks(self):
        """Check parsing of lockdata"""
        lockdata = """{ "locks": [
                {"command": "lvmetad", "pid": "1458", "type": "POSIX", "size": "5B", "mode": "WRITE", "m": "0", "start": "0", "end": "0", "path": "/run/lvmetad.pid", "blocker": null},
                {"command": "p4d", "pid": "2502", "type": "FLOCK", "size": "17B", "mode": "READ", "m": "0", "start": "0", "end": "0", "path": "/p4/1/root/server.locks/clientEntity/10,d/robomerge-main-ts", "blocker": null},
                {"command": "p4d", "pid": "2502", "type": "FLOCK", "size": "17B", "mode": "READ", "m": "0", "start": "0", "end": "0", "path": "/p4/1/root/server.locks/meta/db", "blocker": null},
                {"command": "p4d"   , "pid": "2502", "type": "FLOCK", "size": "17B", "mode": "READ", "m": "0", "start": "0", "end": "0", "path": "/p4/1/root/db.have", "blocker": null}
            ]}
            """
        mondata = """     562 I perforce 00:01:01 monitor
          2502 I fred 00:01:01 sync //...
        """
        obj = P4Monitor()
        m = obj.findLocks("", "")
        self.assertEqual(0, m.dbReadLocks)
        self.assertEqual(0, m.dbWriteLocks)
        self.assertEqual(0, m.clientEntityReadLocks)
        self.assertEqual(0, m.clientEntityWriteLocks)
        self.assertEqual(0, m.metaReadLocks)
        self.assertEqual(0, m.metaWriteLocks)
        self.assertEqual(0, m.blockedCommands)
        self.assertEqual(0, len(m.msgs))

        m = obj.findLocks(lockdata, mondata)
        self.assertEqual(3, m.dbReadLocks)
        self.assertEqual(0, m.dbWriteLocks)
        self.assertEqual(1, m.clientEntityReadLocks)
        self.assertEqual(0, m.clientEntityWriteLocks)
        self.assertEqual(1, m.metaReadLocks)
        self.assertEqual(0, m.metaWriteLocks)
        self.assertEqual(0, m.blockedCommands)
        self.assertEqual(0, len(m.msgs))

    def testNotificationSecretsFromEnvironment(self):
        config = {
            "slack": {
                "webhook_url_env": "P4MONITOR_TEST_SLACK_WEBHOOK",
                "bot_token_env": "P4MONITOR_TEST_SLACK_TOKEN",
            },
            "teams": {"webhook_url_env": "P4MONITOR_TEST_TEAMS_WEBHOOK"},
            "email": {"password_env": "P4MONITOR_TEST_SMTP_PASSWORD"},
        }
        logger = mock.Mock()
        environment = {
            "P4MONITOR_TEST_SLACK_WEBHOOK": "https://slack.example/webhook",
            "P4MONITOR_TEST_SLACK_TOKEN": "xoxb-test-token",
            "P4MONITOR_TEST_TEAMS_WEBHOOK": "https://teams.example/webhook",
            "P4MONITOR_TEST_SMTP_PASSWORD": "smtp-password",
        }

        with mock.patch.dict(os.environ, environment, clear=False):
            resolve_notification_secret_env(config, logger)

        self.assertEqual("https://slack.example/webhook", config["slack"]["webhook_url"])
        self.assertEqual("xoxb-test-token", config["slack"]["bot_token"])
        self.assertEqual("https://teams.example/webhook", config["teams"]["webhook_url"])
        self.assertEqual("smtp-password", config["email"]["password"])
        logger.warning.assert_not_called()

    def testNotificationSecretMissingEnvironmentWarning(self):
        config = {"slack": {"bot_token_env": "P4MONITOR_TEST_MISSING_TOKEN"}}
        logger = mock.Mock()

        with mock.patch.dict(os.environ, {}, clear=True):
            resolve_notification_secret_env(config, logger)

        self.assertNotIn("bot_token", config["slack"])
        logger.warning.assert_called_once_with(
            "Notification %s is configured to use unset environment variable %s",
            "slack", "P4MONITOR_TEST_MISSING_TOKEN")

    def testNotificationSecretResolutionDebugLogRedactsValue(self):
        config = {"slack": {"webhook_url_env": "P4MONITOR_TEST_WEBHOOK"}}
        logger = mock.Mock()
        secret_value = "https://hooks.slack.example/secret"

        with mock.patch.dict(os.environ, {"P4MONITOR_TEST_WEBHOOK": secret_value}, clear=False):
            resolve_notification_secret_env(config, logger)

        logger.debug.assert_called_once_with(
            "Notification %s resolved %s from environment variable %s",
            "slack", "webhook_url", "P4MONITOR_TEST_WEBHOOK")
        self.assertNotIn(secret_value, str(logger.debug.call_args))

    def testNotificationDispatchDebugLogListsAttemptedChannel(self):
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            state_file = tmp.name
        self.addCleanup(lambda: os.path.exists(state_file) and os.remove(state_file))

        logger = mock.Mock()
        notifier = Notifier({
            "state_file": state_file,
            "script": {"enabled": True, "command": "dummy"},
        }, logger)
        notifier._send_script = mock.Mock()

        notifier.maybe_notify(0, [], [], {}, force=True)

        logger.debug.assert_any_call(
            "Notification dispatch: blocked=%d force=%s enabled_channels=%s",
            0, True, "script")
        logger.debug.assert_any_call("Attempting %s notification", "script")
        notifier._send_script.assert_called_once()

    def testNoLocks(self):
        """Check parsing of lockdata when no results returned"""
        lockdata = """{}"""
        mondata = """     562 I perforce 00:01:01 monitor
          2502 I fred 00:01:01 sync //...
        """
        obj = P4Monitor()
        m = obj.findLocks("", "")
        self.assertEqual(0, m.dbReadLocks)
        self.assertEqual(0, m.dbWriteLocks)
        self.assertEqual(0, m.clientEntityReadLocks)
        self.assertEqual(0, m.clientEntityWriteLocks)
        self.assertEqual(0, m.metaReadLocks)
        self.assertEqual(0, m.metaWriteLocks)
        self.assertEqual(0, m.blockedCommands)
        self.assertEqual(0, len(m.msgs))

        m = obj.findLocks(lockdata, mondata)
        self.assertEqual(0, m.dbReadLocks)
        self.assertEqual(0, m.dbWriteLocks)
        self.assertEqual(0, m.clientEntityReadLocks)
        self.assertEqual(0, m.clientEntityWriteLocks)
        self.assertEqual(0, m.metaReadLocks)
        self.assertEqual(0, m.metaWriteLocks)
        self.assertEqual(0, m.blockedCommands)
        self.assertEqual(0, len(m.msgs))

    def testTextLslocksParse(self):
        """Check parsing of textual form"""
        lockdata = """COMMAND           PID   TYPE SIZE MODE  M START END PATH                       BLOCKER
(unknown)          -1 OFDLCK   0B WRITE 0     0   0 /etc/hosts
(unknown)          -1 OFDLCK   0B READ  0     0   0
p4d               107  FLOCK  16K READ* 0     0   0 /path/db.config            105
p4d               105  FLOCK  16K WRITE 0     0   0 /path/db.config
p4d               105  FLOCK  16K WRITE 0     0   0 /path/db.configh
"""
        obj = P4Monitor()
        jlock = obj.parseTextLockInfo(lockdata)
        expected = {"locks": [
                {"command": "(unknown)", "pid": "-1", "type": "OFDLCK", "size": "0B",
                    "mode": "WRITE", "m": "0", "start": "0", "end": "0", "path": "/etc/hosts",
                    "blocker": None},
                {"command": "p4d", "pid": "107", "type": "FLOCK", "size": "16K",
                    "mode": "READ*", "m": "0", "start": "0", "end": "0", "path": "/path/db.config",
                    "blocker": "105"},
                {"command": "p4d", "pid": "105", "type": "FLOCK", "size": "16K",
                    "mode": "WRITE", "m": "0", "start": "0", "end": "0", "path": "/path/db.config",
                    "blocker": None},
                {"command": "p4d", "pid": "105", "type": "FLOCK", "size": "16K",
                    "mode": "WRITE", "m": "0", "start": "0", "end": "0", "path": "/path/db.configh",
                    "blocker": None},
            ]}
        self.maxDiff = None
        self.assertDictEqual(expected, json.loads(jlock))

    def testFindBlockers(self):
        """Check parsing of lockdata"""
        lockdata = """{ "locks": [
                {"command": "p4d", "pid": "2502", "type": "FLOCK", "size": "17B", "mode": "READ", "m": "0", "start": "0", "end": "0", "path": "/p4/1/root/db.have", "blocker": "166"},
                {"command": "p4d", "pid": "2503", "type": "FLOCK", "size": "17B", "mode": "READ", "m": "0", "start": "0", "end": "0", "path": "/p4/1/root/db.have", "blocker": "166"},
                {"command": "p4d", "pid": "2502", "type": "FLOCK", "size": "17B", "mode": "READ", "m": "0", "start": "0", "end": "0", "path": "/p4/1/root/db.have", "blocker": null}
            ]}
            """
        mondata = """     562 I perforce 00:01:01 monitor
          2502 I fred 00:01:01 sync //...
          2503 I susan 00:01:01 sync //...
          166 I jim 00:01:01 sync -f //...
        """
        obj = P4Monitor()
        m = obj.findLocks(lockdata, mondata)
        self.assertEqual(3, m.dbReadLocks)
        self.assertEqual(0, m.dbWriteLocks)
        self.assertEqual(0, m.clientEntityReadLocks)
        self.assertEqual(0, m.clientEntityWriteLocks)
        self.assertEqual(0, m.metaReadLocks)
        self.assertEqual(0, m.metaWriteLocks)
        self.assertEqual(2, m.blockedCommands)
        self.assertEqual(2, len(m.msgs))
        self.assertEqual("pid 2502, user fred, cmd sync, table db.have, blocked by pid 166, user jim, cmd sync, args -f //...", m.msgs[0])
        self.assertEqual("pid 2503, user susan, cmd sync, table db.have, blocked by pid 166, user jim, cmd sync, args -f //...", m.msgs[1])

        lines = [x for x in obj.formatMetrics(m) if not x.startswith("#")]
        exp = """p4_locks_db_read 3
                 p4_locks_db_write 0
                 p4_locks_cliententity_read 0
                 p4_locks_cliententity_write 0
                 p4_locks_meta_read 0
                 p4_locks_meta_write 0
                 p4_locks_cmds_blocked 2""".split("\n")
        exp_lines = [x.strip() for x in exp]
        exp_lines.sort()
        lines.sort()
        self.maxDiff = None
        self.assertEqual(exp_lines, lines)

    def testFindBlockers2(self):
        """Check parsing of lockdata"""
        lockdata = """{
   "locks": [
      {"command":"master", "pid":2023, "type":"FLOCK", "size":"33B", "mode":"WRITE", "m":false, "start":0, "end":0, "path":"/var/spool/postfix/pid/master.pid", "blocker":null},
      {"command":"p4d_1", "pid":910, "type":"FLOCK", "size":"14.6G", "mode":"WRITE*", "m":false, "start":0, "end":0, "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":92079},
      {"command":"p4d_1", "pid":92079, "type":"FLOCK", "size":"14.6G", "mode":"WRITE", "m":false, "start":0, "end":0, "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":null},
      {"command":"p4d_1", "pid":921, "type":"FLOCK", "size":null, "mode":"READ", "m":false, "start":0, "end":0, "path":"/hxmetadata/p4/1/db1/server.locks/meta/db", "blocker":null}
   ]
}"""
        mondata = """ 2033 B svc_master-1666 633:31:21 ldapsync -g -i 1800
 7009 I svc_p4d_fs_brk 00:00:34 IDLE none
12857 I svc_p4d_edge_CL1 00:02:32 IDLE none
925 R jteam      00:00:09 transmit -b8
92061 R ecagent    00:00:07 sync //...
922 R ecagent    00:00:06 transmit -t92061 -b8 -s524288
923 R jteam      00:00:06 sync ...
92079 R jteam      00:00:06 sync ...
924 R jteam      00:00:06 sync ...
921 R jteam      00:00:04 sync ...
910 R jteam      00:00:02 transmit -t92074 -b8 -s524288
92264 I swarm      00:00:00 IDLE none
609936 I svc_p4d_ha_chi 23:30:43 IDLE none"""
        obj = P4Monitor()
        m = obj.findLocks(lockdata, mondata)
        self.assertEqual(1, m.dbReadLocks)
        self.assertEqual(1, m.dbWriteLocks)
        self.assertEqual(0, m.clientEntityReadLocks)
        self.assertEqual(0, m.clientEntityWriteLocks)
        self.assertEqual(1, m.metaReadLocks)
        self.assertEqual(0, m.metaWriteLocks)
        self.assertEqual(1, m.blockedCommands)
        self.assertEqual(1, len(m.msgs))
        self.assertEqual("pid 910, user jteam, cmd transmit, table db.sendq, blocked by pid 92079, user jteam, cmd sync, args ...", m.msgs[0])

        lines = [x for x in obj.formatMetrics(m) if not x.startswith("#")]
        exp = """p4_locks_db_read 1
                 p4_locks_db_write 1
                 p4_locks_cliententity_read 0
                 p4_locks_cliententity_write 0
                 p4_locks_meta_read 1
                 p4_locks_meta_write 0
                 p4_locks_cmds_blocked 1""".split("\n")
        exp_lines = [x.strip() for x in exp]
        exp_lines.sort()
        lines.sort()
        self.maxDiff = None
        self.assertEqual(exp_lines, lines)

    def testTruncatesLongSendqTableNames(self):
        """Long db.sendq names should be shortened in messages and Slack sections."""
        long_name = "db.sendq.jenkins-swarm-jenkins-docker-68-docker-development-modules-development_Changes.0"
        self.assertEqual("db.sendq.jenkins-sw...", P4Monitor.truncate_table_name(long_name))
        self.assertEqual("db.have", P4Monitor.truncate_table_name("db.have"))
        self.assertEqual(
            "this_table_name_is_very_long_b...",
            P4Monitor.truncate_table_name("this_table_name_is_very_long_but_not_db_sendq")
        )

        obj = P4Monitor()
        value = obj.dbFileInPath("/hxmetadata/p4/1/db1/" + long_name)
        self.assertEqual("db.sendq.jenkins-sw...", value)

    def testFindBlockers3(self):
        """Check analysis of blockers"""
        lockdata = """{
   "locks": [
      {"command":"p4d_1", "pid":910, "mode":"WRITE*", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":920},
      {"command":"p4d_1", "pid":920, "mode":"WRITE", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":921},
      {"command":"p4d_1", "pid":921, "mode":"READ", "path":"/hxmetadata/p4/1/db1/server.locks/meta/db", "blocker":900},
      {"command":"p4d_1", "pid":900, "mode":"READ", "path":"/hxmetadata/p4/1/db1/server.locks/meta/db", "blocker":null}
   ]
}"""
        mondata = """925 R jteam      00:00:09 transmit -b8
922 R ecagent    00:00:06 transmit -t92061 -b8 -s524288
923 R jteam      00:00:06 sync ...
920 R jteam      00:00:06 sync ...
924 R jteam      00:00:06 sync ...
921 R jteam      00:00:04 sync ...
900 R jteam      00:00:04 sync ...
910 R jteam      00:00:02 transmit -b8"""
        obj = P4Monitor()
        metrics = obj.findLocks(lockdata, mondata)
        self.assertEqual(3, len(metrics.msgs))
        self.assertEqual(r"pid 910, user jteam, cmd transmit, table db.sendq, blocked by pid 920, user jteam, cmd sync, args ...",
                         metrics.msgs[0])
        self.assertEqual(r"pid 920, user jteam, cmd sync, table db.sendq, blocked by pid 921, user jteam, cmd sync, args ...",
                         metrics.msgs[1])
        self.assertEqual(r"pid 921, user jteam, cmd sync, table metaLock, blocked by pid 900, user jteam, cmd sync, args ...",
                         metrics.msgs[2])
        blines, _, _ = obj.findBlockers(metrics)
        print(json.dumps(obj.blocking_tree, indent=4))
        self.assertEqual(3, len(blines))
        self.assertEqual("Blocking commands by oldest, with count", blines[0])
        self.assertRegex(blines[1], ".+ pid 900, .* blocking directly/indirectly: 1/1/1, total 3")
        self.assertEqual("blocking totals: 3", blines[2])

        lockdata = """{
   "locks": [
      {"command":"p4d_1", "pid":910, "mode":"WRITE*", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":920},
      {"command":"p4d_1", "pid":920, "mode":"WRITE", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":null},
      {"command":"p4d_1", "pid":921, "mode":"READ", "path":"/hxmetadata/p4/1/db1/server.locks/meta/db", "blocker":900},
      {"command":"p4d_1", "pid":900, "mode":"READ", "path":"/hxmetadata/p4/1/db1/server.locks/meta/db", "blocker":null}
   ]
}"""
        obj = P4Monitor()
        metrics = obj.findLocks(lockdata, mondata)
        self.assertEqual(2, len(metrics.msgs))
        blines, _, _ = obj.findBlockers(metrics)
        # Pretty print the blocking tree
        print(json.dumps(obj.blocking_tree, indent=4))
        self.assertEqual(4, len(blines))
        self.assertEqual("Blocking commands by oldest, with count", blines[0])
        self.assertRegex(blines[1], ".+ pid 920, .* blocking directly/indirectly: 1, total 1")
        self.assertRegex(blines[2], ".+ pid 900, .* blocking directly/indirectly: 1, total 1")
        self.assertEqual("blocking totals: 2", blines[3])

    def testRecursiveBlockers(self):
        """Check analysis of blockers when A is blocked by B is blocked by A!"""
        lockdata = """{
   "locks": [
      {"command":"p4d_1", "pid":910, "mode":"WRITE*", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":920},
      {"command":"p4d_1", "pid":900, "mode":"WRITE*", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":920},
      {"command":"p4d_1", "pid":920, "mode":"WRITE", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":910}
   ]
}"""
        mondata = """925 R jteam      00:00:09 transmit -b8
920 R jteam      00:00:06 sync ...
900 R jteam      00:00:04 sync ...
910 R jteam      00:00:02 transmit -b8"""
        obj = P4Monitor()
        metrics = obj.findLocks(lockdata, mondata)
        self.assertEqual(3, len(metrics.msgs))
        blines, _, _ = obj.findBlockers(metrics)
        print(json.dumps(obj.blocking_tree, indent=4))
        self.assertEqual(3, len(blines))
        self.assertEqual("Blocking commands by oldest, with count", blines[0])
        self.assertRegex(blines[1], ".+ pid 920, .* blocking directly/indirectly: 2/1, total 3")
        self.assertEqual("blocking totals: 3", blines[2])

    def testFindBlockersNoPath(self):
        """Check parsing of lockdata"""
        lockdata = """{
   "locks": [
      {"command": "crond", "pid": "1313", "type": "FLOCK", "size": "5B", "mode": "WRITE", "m": "0", "start": "0", "end": "0", "path": "/run/crond.pid", "blocker": null},
      {"command": "p4d_1_bin", "pid": "6142", "type": "FLOCK", "size": null, "mode": "WRITE*", "m": "0", "start": "0", "end": "0", "path": null, "blocker": "3727"},
      {"command": "p4d_1_bin", "pid": "6144", "type": "FLOCK", "size": null, "mode": "WRITE*", "m": "0", "start": "0", "end": "0", "path": null, "blocker": "3727"},
      {"command": "p4d_1_bin", "pid": "3727", "type": "FLOCK", "size": null, "mode": "WRITE", "m": "0", "start": "0", "end": "0", "path": null, "blocker": null},
      {"command": "lsmd", "pid": "913", "type": "FLOCK", "size": "0B", "mode": "WRITE", "m": "0", "start": "0", "end": "0", "path": "/run/lsm/ipc/.lsmd-ipc-lock", "blocker": null}
   ]
}"""
        # Note pseudonimised reconcile commands
        mondata = r""" 3727 R fred 00:11:09 reconcile -f -m -c default a:\Project_files\Content\__ExternalActo..._Houses\FE7X5.uasset
 4620 I swarm      00:09:00 IDLE none
 4846 I swarm      00:07:59 IDLE none
 6142 R fred 00:04:22 reconcile -f -m -c default a:\Project_files\Content\__ExternalActo..._Houses\FE7X6.uasset
 6144 R fred 00:04:24 reconcile -f -m -c default a:\Project_files\Content\__ExternalActo..._Houses\0018T.uasset
 7048 I svc_p4d_edge_uswest2 00:00:00 IDLE none
 7535 R perforce   00:00:00 monitor show -al"""
        obj = P4Monitor()
        m = obj.findLocks(lockdata, mondata)
        self.assertEqual(0, m.dbReadLocks)
        self.assertEqual(1, m.dbWriteLocks)
        self.assertEqual(0, m.clientEntityReadLocks)
        self.assertEqual(0, m.clientEntityWriteLocks)
        self.assertEqual(0, m.metaReadLocks)
        self.assertEqual(0, m.metaWriteLocks)
        self.assertEqual(2, m.blockedCommands)
        self.assertEqual(2, len(m.msgs))
        self.maxDiff = None
        self.assertEqual(r"pid 6142, user fred, cmd reconcile, table unknown, blocked by pid 3727, user fred, cmd reconcile, args -f -m -c default a:\Project_files\Content\__ExternalActo..._Houses\FE7X5.uasset",
                         m.msgs[0])
        self.assertEqual(r"pid 6144, user fred, cmd reconcile, table unknown, blocked by pid 3727, user fred, cmd reconcile, args -f -m -c default a:\Project_files\Content\__ExternalActo..._Houses\FE7X5.uasset",
                         m.msgs[1])

        lines = [x for x in obj.formatMetrics(m) if not x.startswith("#")]
        exp = """p4_locks_db_read 0
                 p4_locks_db_write 1
                 p4_locks_cliententity_read 0
                 p4_locks_cliententity_write 0
                 p4_locks_meta_read 0
                 p4_locks_meta_write 0
                 p4_locks_cmds_blocked 2""".split("\n")
        exp_lines = [x.strip() for x in exp]
        exp_lines.sort()
        lines.sort()
        self.maxDiff = None
        self.assertEqual(exp_lines, lines)

    def testExtractServerInfoLines(self):
        """Extract ServerID and Server services from p4 info output."""
        obj = P4Monitor()
        infodata = """User name: perforce
Client name: my-client
ServerID: p4d_edge_CL1
Server services: edge-server
Server root: /p4/1/root
"""
        self.assertEqual(
            ["ServerID: p4d_edge_CL1", "Server services: edge-server"],
            obj.extract_server_info_lines(infodata)
        )

    def testNotificationIncludesServerInfoFirst(self):
        """Notification text should start with server identity lines."""
        notifier = Notifier({}, logging.getLogger("test_monitor_metrics"))
        message = notifier._format_chat_message(
            blocked_count=2,
            blocking_tree={"123": {}},
            max_lines=0,
            teams_style=False,
            include_intro=False,
            server_info_lines=["ServerID: p4d_edge_CL1", "Server services: edge-server"],
        )
        lines = message.splitlines()
        self.assertEqual("ServerID: p4d_edge_CL1", lines[0])
        self.assertEqual("Server services: edge-server", lines[1])
        self.assertIn("Blocking threshold exceeded - total commands showing as blocked: 2", message)

    def testSlackDetailedTreeSections(self):
        """The 'detailed' Slack style renders each root blocker as a header plus a box-drawing tree."""
        lockdata = """{
   "locks": [
      {"command":"p4d_1", "pid":910, "mode":"WRITE*", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":920},
      {"command":"p4d_1", "pid":920, "mode":"WRITE", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":null}
   ]
}"""
        mondata = """920 R teddkim    00:02:59 change -i
910 R teddkim    00:02:51 fstat -Olhp //PUBG/Solar_D..."""
        obj = P4Monitor()
        metrics = obj.findLocks(lockdata, mondata)
        blines, verbose_tree, tree_context = obj.findBlockers(metrics)
        sections = tree_context["sections"]
        self.assertEqual(1, len(sections))
        header, code_lines = sections[0]
        self.assertIn("920 teddkim", header)
        self.assertIn("blocks direct/indirect 1: total 1", header)
        self.assertEqual("cmd: change -i", code_lines[0])
        self.assertEqual("└─ 910 teddkim, elapsed 00:02:51, fstat -Olhp //PUBG/Solar_D...", code_lines[1])
        self.assertEqual(tree_context["duration"], "00:02:59")

        notifier = Notifier({}, logging.getLogger("test_monitor_metrics"))
        message = notifier._format_slack_detailed_message(
            1, tree_context,
            server_info_lines=["ServerID: p4d_edge_idc", "Server services: edge-server"])
        self.assertIn("ServerID        : p4d_edge_idc", message)
        self.assertIn("Longest Blocker Elapsed : 00:02:59  (:warning: ONGOING)", message)
        self.assertIn("Blocking threshold exceeded \u2014 total blocked commands: 1", message)
        self.assertIn("*Blocking Tree (full, untruncated)*", message)
        self.assertIn("```\ncmd: change -i", message)

    def testSlackDetailedChunksSplitLargeTreeAcrossBlocks(self):
        """A blocking tree too big for one Slack block should be split across several
        chunks (each within the block text limit) instead of being truncated."""
        notifier = Notifier({}, logging.getLogger("test_monitor_metrics"))
        big_code_lines = ["├─ {} someuser, elapsed 00:00:{:02d}, fstat -Olhp //some/long/path/to/a/file{}...".format(
            1000 + i, i % 60, i) for i in range(200)]
        tree_context = {
            "sections": [("910 someuser \u2014 clientEntityLock (blocks direct/indirect 200: total 200), elapsed 00:10:00",
                         big_code_lines)],
            "duration": "00:10:00",
            "lock_start": None,
            "detected_at": None,
            "tzname": "",
        }
        limit = 500  # small limit to force splitting without needing huge fixtures
        chunks = notifier._format_slack_detailed_chunks(1, tree_context, limit=limit)
        self.assertGreater(len(chunks), 2, "expected the large tree to be split into multiple chunks")
        for chunk in chunks:
            self.assertLessEqual(len(chunk), limit + 100)
        self.assertNotIn("truncated for Slack length limit", "\n".join(chunks))
        # All 200 lines must still be present somewhere across the chunks.
        joined = "\n".join(chunks)
        for i in (0, 100, 199):
            self.assertIn("someuser, elapsed 00:00:{:02d}, fstat -Olhp //some/long/path/to/a/file{}...".format(
                i % 60, i), joined)

    def testSlackBotPostsAlertOnly(self):
        """Bot mode posts the alert and saves its timestamp for a later reply."""
        notifier = Notifier({}, logging.getLogger("test_monitor_metrics"))
        requests = []

        def fake_api_request(token, payload):
            requests.append((token, payload))
            return {"ok": True, "ts": "123.456"} if len(requests) == 1 else {"ok": True}

        notifier._slack_api_request = fake_api_request
        notifier._send_slack("alert body", {
            "mode": "bot",
            "bot_token": "xoxb-test",
            "channel_id": "C123",
        })

        self.assertEqual(1, len(requests))
        self.assertEqual("xoxb-test", requests[0][0])
        self.assertEqual("C123", requests[0][1]["channel"])
    # When a later run finds fewer blocked commands, bot mode replies in the
    # original alert thread with the updated blocking tree.

    def testParseTestFileIgnoresExtraOutputBlocks(self):
        """parseTestFile() must skip unrelated Running:/Output: blocks (e.g. "info -s")
        and self-produced debug JSON dumps (e.g. "Blocking tree:"), and only treat the
        block following a "monitor show" command as monitor data."""
        log_text = """DEBUG 2026-01-01 00:00:00,000 monitor_locks.py 1: Running: sudo lslocks -o +BLOCKER -J
    DEBUG 2026-01-01 00:00:00,001 monitor_locks.py 2: Output:
{
   "locks": [
      {"command":"p4d_1", "pid":910, "mode":"WRITE*", "path":"/hxmetadata/p4/1/db1/db.sendq", "blocker":920}
   ]
}

DEBUG 2026-01-01 00:00:00,002 monitor_locks.py 3: Running: /p4/1/bin/p4_1 -u p4admin -p ssl:1666 info -s
DEBUG 2026-01-01 00:00:00,003 monitor_locks.py 4: Output:
ServerID: p4d_edge_idc
Server services: edge-server

DEBUG 2026-01-01 00:00:00,004 monitor_locks.py 5: Blocking tree:
pid, user [table,] cmd, args
{
    "920": {
        "910": {}
    }
}
DEBUG 2026-01-01 00:00:00,005 monitor_locks.py 6: Running: /p4/1/bin/p4_1 -u p4admin -p ssl:1666 -F "%id% %runstate% %user% %elapsed% %function% %args%" monitor show -al
DEBUG 2026-01-01 00:00:00,006 monitor_locks.py 7: Output:
920 R teddkim    00:02:59 change -i
910 R teddkim    00:02:51 fstat -Olhp //PUBG/Solar_D...

"""
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".log") as tmp:
            tmp.write(log_text)
            test_file = tmp.name
        self.addCleanup(lambda: os.path.exists(test_file) and os.remove(test_file))

        obj = P4Monitor()
        obj.options.test_file = test_file
        calls = []
        obj.process_entry = lambda locklines, monlines, timestamp, isJSON: calls.append(
            (locklines, monlines, timestamp, isJSON))

        obj.parseTestFile()

        self.assertEqual(1, len(calls), "expected exactly one parsed entry")
        locklines, monlines, timestamp, isJSON = calls[0]
        self.assertTrue(isJSON)
        self.assertIn('"pid":910', "\n".join(locklines))
        self.assertEqual(["920 R teddkim    00:02:59 change -i",
                          "910 R teddkim    00:02:51 fstat -Olhp //PUBG/Solar_D..."], monlines)

    def testParseTestFileOldAndExtendedMonitorOutput(self):
        cases = [
            ("920 R teddkim 00:02:59 change -i", "-al", "unknown"),
            ("920|P4 Command Line Client|R teddkim 00:02:59 change -i",
             "-ale", "P4 Command Line Client"),
            ("920||R teddkim 00:02:59 change -i", "-ale", "unknown"),
        ]
        with tempfile.TemporaryDirectory() as test_dir:
            for monline, options, expected_prog in cases:
                with self.subTest(monline=monline):
                    path = os.path.join(test_dir, "monitor.log")
                    with open(path, "w") as file_handle:
                        file_handle.write(
                            "DEBUG Running: sudo lslocks -o +BLOCKER -J\n"
                            "DEBUG 2026-01-01 00:00:00,000 Output:\n"
                            '{{"locks": []\n}}\n\n'
                            "DEBUG Running: p4 monitor show {}\n"
                            "DEBUG 2026-01-01 00:00:00,001 Output:\n{}\n\n".format(options, monline))
                    obj = P4Monitor()
                    obj.options.test_file = path
                    entries = []
                    obj.process_entry = lambda locklines, monlines, timestamp, isJSON: entries.append(
                        obj.findLocks("\n".join(locklines), "\n".join(monlines)))
                    obj.parseTestFile()
                    self.assertEqual(1, len(entries))
                    process = entries[0].monitorCommands["920"]
                    self.assertEqual(expected_prog, process.prog)
                    self.assertEqual(("teddkim", "00:02:59", "change", "-i"),
                                     (process.user, process.elapsed, process.cmd, process.args))

    def testNotifierSkipsDuplicateNotification(self):
        """Notifier should not resend exactly the same notification content."""
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            state_file = tmp.name
        self.addCleanup(lambda: os.path.exists(state_file) and os.remove(state_file))

        cfg = {
            "min_blocked_commands": 1,
            "cooldown_seconds": 0,
            "state_file": state_file,
            "script": {"enabled": True, "command": "dummy"},
        }
        notifier = Notifier(cfg, logging.getLogger("test_monitor_metrics"))
        sent_payloads = []

        def fake_send_script(payload, channel_cfg):
            sent_payloads.append((payload, channel_cfg))

        notifier._send_script = fake_send_script

        kwargs = {
            "blocked_count": 2,
            "blines": ["blocking totals: 2"],
            "detail_msgs": ["detail1"],
            "blocking_tree": {"123 user cmd": {}},
            "server_info_lines": ["ServerID: p4d_edge_CL1", "Server services: edge-server"],
        }

        notifier.maybe_notify(**kwargs)
        notifier.maybe_notify(**kwargs)
        self.assertEqual(1, len(sent_payloads))

        # Change payload: should send again.
        kwargs["blocked_count"] = 3
        kwargs["blines"] = ["blocking totals: 3"]
        notifier.maybe_notify(**kwargs)
        self.assertEqual(2, len(sent_payloads))

    def testSlackBotNotificationDecisionMatrix(self):
        """Bot alerts honor threshold/cooldown and reply only to later reductions."""
        cases = [
            ("initial below threshold", None, "", 4, 1000, 0, None, False),
            ("initial reaches threshold", None, "", 5, 1000, 1, "parent", False),
            ("equal during cooldown", 5, "123.456", 5, 1100, 0, None, False),
            ("higher during cooldown", 5, "123.456", 7, 1100, 0, None, False),
            ("equal after cooldown", 5, "123.456", 5, 1301, 1, "parent", False),
            ("higher after cooldown", 5, "123.456", 7, 1301, 1, "parent", False),
            ("lower replies during cooldown", 5, "123.456", 3, 1100, 1, "reply", False),
            ("lower without thread", 5, "", 3, 1100, 0, None, False),
            ("failed lower reply retains thread", 5, "123.456", 3, 1100, 1, "reply", True),
        ]
        for (name, previous_count, previous_ts, blocked_count, now, request_count,
             request_type, fail_reply) in cases:
            with self.subTest(name=name), tempfile.NamedTemporaryFile(delete=False) as tmp:
                state_file = tmp.name
            self.addCleanup(lambda path=state_file: os.path.exists(path) and os.remove(path))
            notifier = Notifier({
                "min_blocked_commands": 5,
                "cooldown_seconds": 300,
                "state_file": state_file,
                "slack": {
                    "enabled": True,
                    "mode": "bot",
                    "bot_token": "xoxb-test",
                    "channel_id": "C123",
                },
            }, logging.getLogger("test_monitor_metrics"))
            if previous_count is not None:
                notifier._save_state(1000, "previous", previous_count, previous_ts)

            requests = []

            def fake_api_request(token, payload):
                requests.append(payload)
                if "thread_ts" in payload and fail_reply:
                    return None
                return {"ok": True, "ts": "987.654"} if "thread_ts" not in payload else {"ok": True}

            notifier._slack_api_request = fake_api_request
            with mock.patch("monitor_locks.time.time", return_value=now):
                notifier.maybe_notify(
                    blocked_count, ["blocking totals: {}".format(blocked_count)], [], {"2001": {}})

            self.assertEqual(request_count, len(requests))
            if request_type == "parent":
                self.assertNotIn("thread_ts", requests[0])
            elif request_type == "reply":
                self.assertEqual(previous_ts, requests[0]["thread_ts"])
            if fail_reply:
                with open(state_file, "r") as state_handle:
                    self.assertEqual(previous_ts, json.load(state_handle)["last_slack_ts"])

    def testNonBotNotificationDecisionMatrix(self):
        """Non-bot channels apply threshold, cooldown, and duplicate suppression."""
        cases = [
            ("below threshold", None, 4, 1000, "payload", 0),
            ("active cooldown", 1000, 5, 1100, "payload", 0),
            ("expired cooldown changed payload", 1000, 6, 1301, "changed", 1),
            ("expired cooldown duplicate payload", 1000, 5, 1301, "payload", 0),
        ]
        for name, previous_time, blocked_count, now, signature, expected_sends in cases:
            with self.subTest(name=name), tempfile.NamedTemporaryFile(delete=False) as tmp:
                state_file = tmp.name
            self.addCleanup(lambda path=state_file: os.path.exists(path) and os.remove(path))
            notifier = Notifier({
                "min_blocked_commands": 5,
                "cooldown_seconds": 300,
                "state_file": state_file,
                "script": {"enabled": True, "command": "dummy"},
            }, logging.getLogger("test_monitor_metrics"))
            if previous_time is not None:
                previous_signature = notifier._payload_signature(
                    5, ["blocking totals: 5"], [], {"2001": {}}, None)
                if signature == "changed":
                    previous_signature = "previous"
                notifier._save_state(previous_time, previous_signature, 5)

            sent_payloads = []
            notifier._send_script = lambda payload, cfg: sent_payloads.append(payload)
            blines = ["blocking totals: {}".format(blocked_count)]
            detail_msgs = [] if signature == "payload" else ["changed"]
            with mock.patch("monitor_locks.time.time", return_value=now):
                notifier.maybe_notify(blocked_count, blines, detail_msgs, {"2001": {}})
            self.assertEqual(expected_sends, len(sent_payloads))

    def testBlockerObservationTimesPersistAcrossRuns(self):
        """Active root blockers retain first-seen time while stale entries are pruned."""
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            state_file = tmp.name
        self.addCleanup(lambda: os.path.exists(state_file) and os.remove(state_file))
        config = {
            "min_blocked_commands": 5,
            "state_file": state_file,
        }
        first_context = {
            "root_blocker_keys": ["100|db.have", "200|db.user"],
            "sections": [],
            "detected_at": datetime.datetime(2026, 9, 10, 17, 9),
            "tzname": "KST",
        }
        with mock.patch("monitor_locks.time.time", return_value=1000):
            Notifier(config, logging.getLogger("test_monitor_metrics")).maybe_notify(
                2, [], [], {}, tree_context=first_context)

        second_context = {
            "root_blocker_keys": ["100|db.have"],
            "sections": [],
            "detected_at": datetime.datetime(2026, 9, 10, 17, 10),
            "tzname": "KST",
        }
        with mock.patch("monitor_locks.time.time", return_value=1060):
            notifier = Notifier(config, logging.getLogger("test_monitor_metrics"))
            notifier.maybe_notify(1, [], [], {}, tree_context=second_context)

        self.assertEqual(datetime.datetime.fromtimestamp(1000), second_context["first_observed_at"])
        self.assertEqual(60, second_context["observed_duration_seconds"])
        rendered = "\n".join(notifier._format_slack_detailed_chunks(1, second_context))
        self.assertIn("First Blocking Observed : {} (KST)".format(
            datetime.datetime.fromtimestamp(1000).strftime("%Y-%m-%d %H:%M:%S")), rendered)
        self.assertIn("Observed Blocking For   : 00:01:00", rendered)
        with open(state_file, "r") as state_handle:
            self.assertEqual({"100|db.have": 1000}, json.load(state_handle)["blocker_first_seen"])

    def testSlackBotRepliesWhenBlocksAreReduced(self):
        """A later lower block count replies in the original Slack alert thread."""
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            state_file = tmp.name
        self.addCleanup(lambda: os.path.exists(state_file) and os.remove(state_file))

        notifier = Notifier({
            "min_blocked_commands": 5,
            "cooldown_seconds": 0,
            "state_file": state_file,
            "slack": {
                "enabled": True,
                "mode": "bot",
                "bot_token": "xoxb-test",
                "channel_id": "C123",
            },
        }, logging.getLogger("test_monitor_metrics"))
        requests = []

        def fake_api_request(token, payload):
            requests.append(payload)
            return {"ok": True, "ts": "123.456"} if len(requests) == 1 else {"ok": True}

        notifier._slack_api_request = fake_api_request
        notifier.maybe_notify(5, ["blocking totals: 5"], [], {"2001": {"2002": {}}})
        notifier.maybe_notify(3, ["blocking totals: 3"], [], {"2001": {"2002": {}, "2003": {}}})

        self.assertEqual(2, len(requests))
        self.assertEqual("123.456", requests[1]["thread_ts"])
        self.assertIn("Blocks reduced", requests[1]["text"])
        self.assertIn('"2003"', requests[1]["text"])
        with open(state_file, "r") as state_handle:
            self.assertEqual("", json.load(state_handle)["last_slack_ts"])

        notifier.maybe_notify(6, ["blocking totals: 6"], [], {"2001": {"2002": {}}})
        self.assertEqual(3, len(requests))
        self.assertNotIn("thread_ts", requests[2])

        notifier.maybe_notify(6, ["blocking totals: 6"], [], {"2001": {"2002": {}}})
        self.assertEqual(4, len(requests))
        self.assertNotIn("thread_ts", requests[3])

    def testSlackDetailedReductionReplyIncludesDetectionTimeAndTree(self):
        """Detailed Slack replies retain the alert tree and identify the reply time."""
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            state_file = tmp.name
        self.addCleanup(lambda: os.path.exists(state_file) and os.remove(state_file))

        notifier = Notifier({
            "min_blocked_commands": 5,
            "cooldown_seconds": 0,
            "state_file": state_file,
            "slack": {
                "enabled": True,
                "mode": "bot",
                "style": "detailed",
                "bot_token": "xoxb-test",
                "channel_id": "C123",
            },
        }, logging.getLogger("test_monitor_metrics"))
        requests = []

        def fake_api_request(token, payload):
            requests.append(payload)
            return {"ok": True, "ts": "123.456"} if len(requests) == 1 else {"ok": True}

        notifier._slack_api_request = fake_api_request
        original_context = {
            "sections": [("2001 root", ["cmd: job -i"])],
            "duration": "00:00:05",
            "detected_at": datetime.datetime(2026, 9, 4, 7, 42, 6),
            "tzname": "PDT",
        }
        reply_context = dict(original_context, detected_at=datetime.datetime(2026, 9, 4, 7, 42, 10))
        notifier.maybe_notify(5, ["blocking totals: 5"], [], {"2001": {}}, tree_context=original_context)
        notifier.maybe_notify(3, ["blocking totals: 3"], [], {"2001": {}}, tree_context=reply_context)

        self.assertEqual(2, len(requests))
        self.assertEqual("123.456", requests[1]["thread_ts"])
        self.assertEqual("Blocks reduced", requests[1]["text"])
        reply_text = "\n".join(block["text"]["text"] for block in requests[1]["blocks"]
                       if block["type"] == "section")
        self.assertIn("Blocks reduced", reply_text)
        self.assertIn("Reply Detected At : 2026-09-04 07:42:10 (PDT)", reply_text)
        self.assertIn("Longest Blocker Elapsed : 00:00:05  (:warning: ONGOING)", reply_text)
        self.assertIn("*[1] 2001 root*", reply_text)

if __name__ == '__main__':
    unittest.main()
