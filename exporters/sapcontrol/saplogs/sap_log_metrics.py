>>#!/usr/bin/env python3
"""
sap_log_metrics - turns SAP/Oracle log files into Prometheus metrics (node_exporter textfile format).

  1. BR*Tools backup logs   (BRBACKUP in sapbackup, BRARCHIVE in saparch): last return code, age, errors, recent failures
  2. Update work process traces (dev_w*): new ORA-, VB_UPDATE, 'Update terminated' and ROLLBACK lines (counters)

Read-only: it only reads log files and writes ONE .prom file into the textfile directory that Alloy reads.
Python 3.6+, standard library only. Run it every minute from the systemd timer.

  python3 sap_log_metrics.py --sid SRE --print        # show the metrics, write nothing
  python3 sap_log_metrics.py --sid SRE --print --debug   # also show how each log was understood

The log formats were not available while this was written, so the patterns below are assumptions based on the
usual BR*Tools messages. Use --debug against your real logs and change the patterns if a log is shown as 'unparsed'.
"""
import argparse
import glob
import json
import os
import re
import sys
import time

VERSION = "0.1.0"

# --- how an overall BR*Tools run result is recognised (first match wins, worst result first) ---
RC_PHRASES = [
    (re.compile(r"terminated with errors", re.I), 2),
    (re.compile(r"terminated with warnings", re.I), 1),
    (re.compile(r"terminated successfully", re.I), 0),
]
RC_NUMBER = re.compile(r"return code[:\s=]+(\d+)", re.I)     # fallback: the last 'return code N' in the log
BR_ERROR = re.compile(r"\bBR\d{4}E\b")
BR_WARNING = re.compile(r"\bBR\d{4}W\b")

# --- update work process trace patterns (name -> regex) ---
UPDATE_PATTERNS = [
    ("ora_error", re.compile(r"ORA-\d{5}")),
    ("vb_update", re.compile(r"VB_UPDATE")),
    ("update_terminated", re.compile(r"Update terminated")),
    ("rollback", re.compile(r"ROLLBACK")),
]
MAX_READ = 5 * 1024 * 1024          # never read more than 5 MB of one log


class Registry(object):
    def __init__(self):
        self.meta, self.order, self.samples = {}, [], {}

    def add(self, name, value, labels=None, help_="", mtype="gauge"):
        if value is None:
            return
        if name not in self.meta:
            self.meta[name] = (help_, mtype)
            self.order.append(name)
            self.samples[name] = []
        self.samples[name].append((labels or {}, value))

    @staticmethod
    def _esc(v):
        return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')

    def render(self):
        out = []
        for name in self.order:
            help_, mtype = self.meta[name]
            out.append("# HELP %s %s" % (name, help_ or name))
            out.append("# TYPE %s %s" % (name, mtype))
            for labels, value in self.samples[name]:
                lab = ",".join('%s="%s"' % (k, self._esc(v)) for k, v in sorted(labels.items()))
                out.append("%s%s %s" % (name, "{%s}" % lab if lab else "", repr(float(value))))
        return "\n".join(out) + "\n"


def read_tail(path, cap=MAX_READ):
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if size > cap:
            fh.seek(size - cap)
        return fh.read().decode("utf-8", "replace")


def parse_rc(text):
    """Return (rc, how). rc is an int or None."""
    for rx, rc in RC_PHRASES:
        if rx.search(text):
            return rc, "phrase"
    nums = RC_NUMBER.findall(text)
    if nums:
        return int(nums[-1]), "return_code"
    return None, "none"


# ------------------------------------------------------------------ backups
def collect_backup(reg, function, directory, pattern, sid, last_runs, debug):
    ok = os.path.isdir(directory)
    reg.add("sap_log_source_ok", 1 if ok else 0, {"source": function},
            "1 if the log directory exists and can be read")
    if not ok:
        return
    skip = set(["back%s.log" % sid, "arch%s.log" % sid])
    files = [f for f in glob.glob(os.path.join(directory, pattern))
             if os.path.isfile(f) and os.path.basename(f) not in skip]
    files.sort(key=lambda f: os.path.getmtime(f), reverse=True)
    if not files:
        reg.add("sap_log_parse_ok", 0, {"source": function}, "1 if at least one recent log result could be recognised")
        return
    recent = files[:last_runs]
    failed = warn = unparsed = 0
    last_done = None            # newest log whose result is recognised (a run still in progress is skipped)
    for path in recent:
        text = read_tail(path)
        rc, how = parse_rc(text)
        errors, warnings = len(BR_ERROR.findall(text)), len(BR_WARNING.findall(text))
        if debug:
            sys.stderr.write("[%s] %s rc=%s via %s errors=%d warnings=%d\n" % (function, os.path.basename(path), rc, how, errors, warnings))
        if rc is None:
            unparsed += 1
            continue
        if rc >= 2:
            failed += 1
        elif rc == 1:
            warn += 1
        if last_done is None:
            last_done = (path, rc, how, errors, warnings)
    lab = {"function": function}
    reg.add("sap_backup_recent_runs", len(recent), lab, "Number of newest logs examined")
    reg.add("sap_backup_recent_failed_runs", failed, lab, "Examined runs with return code 2 or more")
    reg.add("sap_backup_recent_warning_runs", warn, lab, "Examined runs with return code 1")
    reg.add("sap_backup_unparsed_logs", unparsed, lab, "Examined logs whose result could not be recognised (or runs in progress)")
    reg.add("sap_log_parse_ok", 1 if last_done else 0, {"source": function},
            "1 if at least one recent log result could be recognised")
    if last_done is None:
        return
    path, rc, how, errors, warnings = last_done
    reg.add("sap_backup_last_return_code", rc, dict(lab, source=how),
            "Return code of the newest finished BR*Tools run: 0 ok, 1 warnings, 2 or more error")
    reg.add("sap_backup_last_run_timestamp_seconds", os.path.getmtime(path), lab, "Modification time of the newest finished run's log")
    reg.add("sap_backup_last_log_errors", errors, lab, "BR....E messages in that log")
    reg.add("sap_backup_last_log_warnings", warnings, lab, "BR....W messages in that log")
    reg.add("sap_backup_last_log_info", 1, dict(lab, file=os.path.basename(path)), "Name of that log (value is always 1)")


# ------------------------------------------------------------------ update traces
def load_state(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (IOError, OSError, ValueError):
        return {"files": {}, "totals": {}}


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def collect_updates(reg, work_glob, wps, state, debug):
    files = []
    for path in glob.glob(work_glob):
        m = re.match(r"^dev_w(\d+)$", os.path.basename(path))
        if m and os.path.isfile(path) and (not wps or m.group(1) in wps):
            files.append((m.group(1), path))
    reg.add("sap_log_source_ok", 1 if files else 0, {"source": "update_traces"},
            "1 if the log directory exists and can be read")
    for wp, path in sorted(files):
        st = os.stat(path)
        info = state["files"].get(path, {})
        offset = info.get("offset", 0)
        if info.get("inode") != st.st_ino or st.st_size < offset:
            offset = 0                      # new or rotated file: read it from the start
        with open(path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(MAX_READ)
        text = data.decode("utf-8", "replace")
        new_offset = offset + len(data)
        tot = state["totals"].setdefault(wp, {})
        for line in text.splitlines():
            for name, rx in UPDATE_PATTERNS:
                if rx.search(line):
                    tot[name] = tot.get(name, 0) + 1
        state["files"][path] = {"inode": st.st_ino, "offset": new_offset}
        if debug:
            sys.stderr.write("[update] dev_w%s read %d bytes, totals %s\n" % (wp, len(data), tot))
    for wp, tot in sorted(state["totals"].items()):
        for name, _ in UPDATE_PATTERNS:
            reg.add("sap_update_trace_matches_total", tot.get(name, 0), {"wp": wp, "pattern": name},
                    "Lines matching the pattern in the work process trace since the collector started", "counter")


# ------------------------------------------------------------------ main
def build(args):
    t0 = time.time()
    reg = Registry()
    sid = args.sid
    collect_backup(reg, "brbackup", args.sapbackup_dir or "/oracle/%s/sapbackup" % sid, args.backup_glob, sid, args.last_runs, args.debug)
    collect_backup(reg, "brarchive", args.saparch_dir or "/oracle/%s/saparch" % sid, args.arch_glob, sid, args.last_runs, args.debug)
    state = load_state(args.state) if not args.no_state else {"files": {}, "totals": {}}
    wps = set(x.strip() for x in args.update_wps.split(",") if x.strip())
    collect_updates(reg, args.work_glob or "/usr/sap/%s/*/work/dev_w*" % sid, wps, state, args.debug)
    if not args.no_state:
        save_state(args.state, state)
    reg.add("sap_log_collector_duration_seconds", time.time() - t0, {}, "Time the collector needed")
    reg.add("sap_log_collector_last_success_timestamp_seconds", time.time(), {}, "Time of the last completed run")
    reg.add("sap_log_collector_info", 1, {"version": VERSION, "sid": sid}, "Collector version (value is always 1)")
    return reg.render()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="SAP and Oracle log files to Prometheus textfile metrics")
    p.add_argument("--sid", default=os.environ.get("SAPLOG_SID", "SRE"))
    p.add_argument("--sapbackup-dir", default=os.environ.get("SAPLOG_SAPBACKUP_DIR", ""))
    p.add_argument("--saparch-dir", default=os.environ.get("SAPLOG_SAPARCH_DIR", ""))
    p.add_argument("--backup-glob", default=os.environ.get("SAPLOG_BACKUP_GLOB", "*.a*"), help="detail logs of BRBACKUP")
    p.add_argument("--arch-glob", default=os.environ.get("SAPLOG_ARCH_GLOB", "*.s*"), help="detail logs of BRARCHIVE")
    p.add_argument("--last-runs", type=int, default=int(os.environ.get("SAPLOG_LAST_RUNS", "25")))
    p.add_argument("--work-glob", default=os.environ.get("SAPLOG_WORK_GLOB", ""))
    p.add_argument("--update-wps", default=os.environ.get("SAPLOG_UPDATE_WPS", ""),
                   help="comma list of work process numbers of UPD/UP2; empty = all dev_w* traces")
    p.add_argument("--textfile-dir", default=os.environ.get("SAPLOG_TEXTFILE_DIR", "/var/lib/node_exporter/textfile"))
    p.add_argument("--state", default=os.environ.get("SAPLOG_STATE", "/var/lib/sap-log-metrics/state.json"))
    p.add_argument("--no-state", action="store_true")
    p.add_argument("--print", action="store_true", help="print the metrics and do not write the file")
    p.add_argument("--debug", action="store_true")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    text = build(args)
    if args.print:
        sys.stdout.write(text)
        return 0
    os.makedirs(args.textfile_dir, exist_ok=True)
    target = os.path.join(args.textfile_dir, "sap_logs.prom")
    tmp = target + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)             # atomic: Alloy never sees half a file
    return 0


if __name__ == "__main__":
    sys.exit(main())
