"""LOGGER: an append-only, tamper-evident record of everything the desk does.

Every signal, source, decision, rejection, approval, tool call, proposed order and result is
written as one JSON line in audit/YYYY-MM-DD.jsonl (New York date). Each line carries the hash of
the line before it, so editing, deleting or reordering any earlier line breaks the chain, and
`python audit.py --verify` says where. The newest hash is also kept in state.json, so cutting lines
off the end shows up too. Nothing here can rewrite an earlier line: files are only opened to append.

Usage:
    python audit.py --verify          # check the whole chain
    python audit.py --tail 20         # print the last 20 entries
"""

import argparse
import glob
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import config

NY = ZoneInfo("America/New_York")
GENESIS = "0" * 16


def audit_dir():
    if config.AUDIT_DIR:
        return config.AUDIT_DIR
    return os.path.join(os.path.dirname(os.path.abspath(config.STATE_FILE)), "audit")


def _files(directory):
    return sorted(glob.glob(os.path.join(directory, "*.jsonl")))


def _digest(entry):
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
                          .encode()).hexdigest()[:16]


def _last_entry(directory):
    for path in reversed(_files(directory)):
        last = None
        with open(path) as f:
            for line in f:
                if line.strip():
                    last = line
        if last:
            return json.loads(last)
    return None


class AuditLog:
    def __init__(self, directory=None):
        self.dir = directory or audit_dir()
        os.makedirs(self.dir, exist_ok=True)
        last = _last_entry(self.dir)
        self.seq = last["seq"] if last else 0
        self.prev = last["hash"] if last else GENESIS
        self.tool_calls = []

    def record(self, kind, agent="logger", symbol=None, **data):
        """Append one entry and return it. `kind`: cycle, signal, plan, verdict, approval, rejection,
        alert, order, result, tool_calls, kill_switch, operator."""
        self.seq += 1
        entry = {"seq": self.seq, "t": round(time.time(), 3), "kind": kind, "agent": agent,
                 "symbol": symbol, "data": data, "prev": self.prev}
        entry["hash"] = _digest(entry)
        day = datetime.fromtimestamp(entry["t"], NY).date().isoformat()
        with open(os.path.join(self.dir, f"{day}.jsonl"), "a") as f:
            f.write(json.dumps(entry, separators=(",", ":"), default=str) + "\n")
        self.prev = entry["hash"]
        return entry

    def tool_call(self, method, args, ok, ms, error=None):
        call = [method, *[a for a in args if isinstance(a, (str, int, float))][:2], "ok" if ok else "error", ms]
        if error:
            call.append(str(error)[:160])
        self.tool_calls.append(call)

    def flush_tool_calls(self):
        """All broker calls of a cycle go in one compact entry: [method, args..., ok|error, ms]."""
        if self.tool_calls:
            self.record("tool_calls", calls=self.tool_calls)
            self.tool_calls = []

    @property
    def head(self):
        return {"seq": self.seq, "hash": self.prev}


class RecordingBroker:
    """Wraps the broker so every call the desk makes is written to the audit log."""

    def __init__(self, broker, log):
        self._broker, self._log = broker, log

    def __getattr__(self, name):
        target = getattr(self._broker, name)
        if not callable(target):
            return target

        def call(*args, **kwargs):
            start = time.perf_counter()
            try:
                result = target(*args, **kwargs)
            except Exception as e:
                self._log.tool_call(name, args, False, round((time.perf_counter() - start) * 1000), e)
                raise
            self._log.tool_call(name, args, True, round((time.perf_counter() - start) * 1000))
            return result
        return call


def verify(directory=None, head=None):
    """Checks the chain. Returns (ok, entries_checked, problem or None). `head` ({seq, hash}, from
    state.json) also catches lines cut off the end."""
    directory = directory or audit_dir()
    prev, seq, n = GENESIS, 0, 0
    for path in _files(directory):
        with open(path) as f:
            for lineno, line in enumerate(f, 1):
                if not line.strip():
                    continue
                where = f"{os.path.basename(path)} line {lineno}"
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    return False, n, f"{where}: not valid JSON"
                if entry.get("prev") != prev:
                    return False, n, f"{where}: doesn't follow the previous entry (removed or reordered lines)"
                if entry.get("seq") != seq + 1:
                    return False, n, f"{where}: sequence {entry.get('seq')} where {seq + 1} was expected"
                if _digest(entry) != entry.get("hash"):
                    return False, n, f"{where}: contents changed after it was written"
                prev, seq, n = entry["hash"], entry["seq"], n + 1
                if head and seq == head.get("seq") and prev != head.get("hash"):
                    return False, n, f"{where}: isn't the entry state.json recorded as number {seq}"
    # The log may run past state.json's head (a run that stopped before saving), never short of it.
    if head and seq < (head.get("seq") or 0):
        return False, n, (f"the log ends at entry {seq}, but state.json says entry {head.get('seq')} "
                          f"was written (lines missing from the end)")
    return True, n, None


def main():
    parser = argparse.ArgumentParser(description="Check or read the desk's audit log.")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--tail", type=int, default=0)
    args = parser.parse_args()
    if args.verify:
        head = None
        if os.path.exists(config.STATE_FILE):
            with open(config.STATE_FILE) as f:
                head = json.load(f).get("audit_head")
        ok, n, problem = verify(head=head)
        print(f"audit log OK: {n} entries, chain intact" if ok else f"AUDIT LOG BROKEN after {n} entries: {problem}")
        sys.exit(0 if ok else 1)
    if args.tail:
        lines = []
        for path in _files(audit_dir()):
            with open(path) as f:
                lines.extend(line for line in f if line.strip())
        for line in lines[-args.tail:]:
            print(line.rstrip())


if __name__ == "__main__":
    main()
