import contextlib
import io
import subprocess
import unittest
from unittest import mock

import inspect_tcp_connections
from inspect_tcp_connections import analyze, parse_ss


class TestInspectTCPConnections(unittest.TestCase):
    def test_parse_multiline_records(self):
        output = """\
0 2760987 192.0.2.1:1666 192.0.2.2:35193 timer:(persist,1.416ms,0) uid:0 ino:123 sk:abcd
         sack cubic rtt:61.783/0.078 bytes_retrans:72885086 segs_out:37080853 retrans:0/49999
0 0 [2001:db8::1]:1666 [2001:db8::2]:33058 timer:(keepalive,2min21sec,0) sk:ef01
         ts sack cubic rtt:0.673/0.004 segs_out:189814
"""
        first, second = parse_ss(output)
        self.assertEqual(first["sendq"], 2760987)
        self.assertEqual(first["timer"], "persist,1.416ms,0")
        self.assertEqual(first["retrans_total"], 49999)
        self.assertEqual(first["rtt"], 61.783)
        self.assertEqual(first["cookie"], "abcd")
        self.assertEqual(second["peer"], "[2001:db8::2]:33058")
        self.assertEqual(second["retrans_current"], 0)
        self.assertEqual(second["retrans_total"], 0)

    def test_compare_and_reused_socket(self):
        def sample(cookie, sendq, retrans, rtt=200):
            return parse_ss(
                f"0 {sendq} 192.0.2.1:1666 192.0.2.2:1234 sk:{cookie}\n"
                f"  cubic rtt:{rtt}/1 retrans:0/{retrans}\n"
            )

        first, previous = analyze(sample("a", 2000, 10), {}, 1000, 150)
        self.assertIsNone(first[0][1])
        self.assertEqual(first[0][2], [])
        second, previous = analyze(sample("a", 3000, 13), previous, 1000, 150)
        self.assertEqual(second[0][1], 3)
        self.assertEqual(second[0][2], ["retrans+3", "sendq sustained", "high RTT sustained"])
        replacement, _ = analyze(sample("b", 3000, 20), previous, 1000, 150)
        self.assertIsNone(replacement[0][1])
        self.assertEqual(replacement[0][2], [])

    def test_unavailable_fields_and_persist(self):
        records = parse_ss("0 10 192.0.2.1:1666 192.0.2.2:1234 timer:(persist,1sec,0)\n")
        results, previous = analyze(records, {}, 1, 150)
        self.assertEqual(results[0][2], ["persist (peer receive window closed)"])
        self.assertIsNone(results[0][1])
        self.assertEqual(previous, {})

    def test_unrecognized_output_is_an_error(self):
        with self.assertRaises(ValueError):
            parse_ss("unexpected output\n")

    def test_subprocess_arguments_support_python_36(self):
        completed = subprocess.CompletedProcess(args=["ss"], returncode=0, stdout="", stderr="")
        with mock.patch.object(inspect_tcp_connections.subprocess, "run", return_value=completed) as run:
            with mock.patch.object(inspect_tcp_connections.sys, "argv",
                                   ["inspect_tcp_connections.py", "--count", "1"]):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(inspect_tcp_connections.main(), 0)

        args, kwargs = run.call_args
        self.assertIn("stdout", kwargs)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.PIPE)
        self.assertTrue(kwargs["universal_newlines"])
        self.assertNotIn("capture_output", kwargs)
        self.assertNotIn("text", kwargs)

    def test_run_ss_retries_without_sudo(self):
        sudo_failure = subprocess.CompletedProcess(
            args=["sudo", "-n", "ss"], returncode=1, stdout="", stderr="a password is required")
        success = subprocess.CompletedProcess(args=["ss"], returncode=0, stdout="", stderr="")
        with mock.patch.object(inspect_tcp_connections.subprocess, "run",
                               side_effect=[sudo_failure, success]) as run:
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                result = inspect_tcp_connections.run_ss(["ss", "-H"])

        self.assertEqual(result, success)
        self.assertEqual(run.call_args_list[0][0][0][:2], ["sudo", "-n"])
        self.assertEqual(run.call_args_list[1][0][0], ["ss", "-H"])
        self.assertIn("retrying without sudo", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
