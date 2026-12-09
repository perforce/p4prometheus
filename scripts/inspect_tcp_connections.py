#!/usr/bin/env python3
"""Sample Linux ss output for possible connection problems; not a health check."""

import argparse
import datetime
import re
import subprocess
import sys
import time


HEADER = re.compile(r"^\s*(?:ESTAB\s+)?(\d+)\s+(\d+)\s+(\S+)\s+(\S+)(?:\s+(.*))?$")
COOKIE = re.compile(r"(?:^|\s)sk:([^\s]+)")
RTT = re.compile(r"(?:^|\s)rtt:([\d.]+)/([\d.]+)")
RETRANS = re.compile(r"(?:^|\s)retrans:(\d+)/(\d+)")
TIMER = re.compile(r"timer:\(([^)]*)\)")
PROCESS = re.compile(r'users:\(\(.*?\)\)')


def parse_ss(output):
    """Parse ss -H -tineop state established records, including detail lines."""
    records = []
    current = None
    for line in output.splitlines():
        if not line.strip():
            continue
        match = HEADER.match(line)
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
        cookie = COOKIE.search(details)
        rtt = RTT.search(details)
        retrans = RETRANS.search(details)
        timer = TIMER.search(details)
        process = PROCESS.search(details)
        record["cookie"] = cookie.group(1) if cookie else None
        record["rtt"] = float(rtt.group(1)) if rtt else None
        record["rttvar"] = float(rtt.group(2)) if rtt else None
        record["retrans_current"] = int(retrans.group(1)) if retrans else 0
        record["retrans_total"] = int(retrans.group(2)) if retrans else 0
        record["timer"] = timer.group(1) if timer else None
        record["process"] = process.group(0) if process else None
    return records


def analyze(records, previous, sendq_threshold, rtt_threshold):
    """Compare only sockets with the same kernel cookie and endpoints."""
    current = {}
    results = []
    for record in records:
        cookie = record["cookie"]
        key = (record["local"], record["peer"], cookie) if cookie else None
        old = previous.get(key) if key else None
        delta = None
        if old is not None and record["retrans_total"] is not None and old["retrans_total"] is not None:
            change = record["retrans_total"] - old["retrans_total"]
            if change >= 0:
                delta = change
        flags = []
        if delta is not None and delta > 0:
            flags.append("retrans+{}".format(delta))
        if record["timer"] and record["timer"].startswith("persist,"):
            flags.append("persist (peer receive window closed)")
        if old is not None and record["sendq"] >= sendq_threshold and old["sendq"] >= sendq_threshold:
            flags.append("sendq sustained")
        if (old is not None and record["rtt"] is not None and old["rtt"] is not None
                and record["rtt"] >= rtt_threshold and old["rtt"] >= rtt_threshold):
            flags.append("high RTT sustained")
        results.append((record, delta, flags))
        if key:
            current[key] = record
    return results, current


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return number


def positive_float(value):
    number = float(value)
    if not 0 < number < float("inf"):
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return number


def run_ss(command):
    """Run ss with sudo when possible, then retry without sudo."""
    for privileged in (True, False):
        attempt = ["sudo", "-n"] + command if privileged else command
        try:
            result = subprocess.run(attempt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    universal_newlines=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as error:
            if privileged:
                print("sudo ss unavailable: {}; retrying without sudo".format(error), file=sys.stderr)
                continue
            raise
        if result.returncode:
            error = result.stderr.strip() or "exit {}".format(result.returncode)
            if privileged:
                print("sudo ss failed: {}; retrying without sudo".format(error), file=sys.stderr)
                continue
            raise subprocess.CalledProcessError(result.returncode, command,
                                                output=result.stdout, stderr=result.stderr)
        return result
    raise RuntimeError("ss command unexpectedly exhausted sudo and fallback attempts")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=positive_int, default=1666, help="local server port (default: 1666)")
    parser.add_argument("--interval", type=positive_float, default=10, help="seconds between samples (default: 10)")
    parser.add_argument("--count", type=positive_int, default=3, help="number of samples (default: 3)")
    parser.add_argument("--sendq-bytes", type=positive_int, default=1048576,
                        help="send queue threshold in bytes, over two samples (default: 1048576)")
    parser.add_argument("--rtt-ms", type=positive_float, default=150,
                        help="RTT threshold in milliseconds, over two samples (default: 150)")
    args = parser.parse_args()
    if args.port > 65535:
        parser.error("--port must be at most 65535")

    previous = {}
    command = ["ss", "-H", "-tineop", "state", "established", "sport", "=", ":{}".format(args.port)]
    print("n/a means unavailable RTT/timer data or no comparable previous sample; retrans=0 means no retransmissions reported.")
    for sample in range(args.count):
        if sample:
            time.sleep(args.interval)
        try:
            result = run_ss(command)
            if result.stderr:
                print("ss: " + result.stderr.strip(), file=sys.stderr)
            records = parse_ss(result.stdout)
        except (OSError, subprocess.CalledProcessError, ValueError) as error:
            if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                print("ss: " + error.stderr.strip(), file=sys.stderr)
            print("Unable to sample TCP connections: {}".format(error), file=sys.stderr)
            return 1
        results, previous = analyze(records, previous, args.sendq_bytes, args.rtt_ms)
        print("\n{}: {} established connections (local port {})".format(
            datetime.datetime.now().astimezone().isoformat(timespec="seconds"), len(records), args.port), flush=True)
        for record, delta, flags in results:
            rtt = "{:.3f}/{:.3f}ms".format(record["rtt"], record["rttvar"]) if record["rtt"] is not None else "n/a"
            print("{} -> {} recvq={} sendq={} rtt={} retrans_current={} retrans_total={} delta={} timer={} {}{}".format(
                record["local"], record["peer"], record["recvq"], record["sendq"], rtt,
                record["retrans_current"] if record["retrans_current"] is not None else "n/a",
                record["retrans_total"] if record["retrans_total"] is not None else "n/a",
                delta if delta is not None else "n/a", record["timer"] or "n/a",
                record["process"] or "", " [" + "; ".join(flags) + "]" if flags else ""), flush=True)
        if records and any(record["cookie"] is None for record in records):
            print("Warning: socket cookie unavailable; affected connections cannot be compared between samples.",
                  file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
