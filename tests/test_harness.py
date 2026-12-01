#!/usr/bin/env python3
"""Comprehensive unit test suite for Lean Proving Harness v2."""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr_submitter = load_module("pr_submitter", ROOT / "bin" / "pr_submitter.py")
scout = load_module("scout", ROOT / "bin" / "scout.py")
portable_timeout = load_module("portable_timeout", ROOT / "bin" / "portable_timeout.py")
lease_triage = load_module("lease_triage", ROOT / "bin" / "lease_triage.py")
beat_daemon = load_module("beat_daemon", ROOT / "bin" / "beat_daemon.py")
fleet_monitor = load_module("fleet_monitor", ROOT / "bin" / "fleet_monitor.py")


class HarnessTests(unittest.TestCase):
    def test_all_shell_scripts_syntax(self):
        for script in (
            "bin/fast_check.sh",
            "bin/oma_check.sh",
            "bin/submit_leased.sh",
            "bin/setup_remote.sh",
        ):
            r = subprocess.run(["bash", "-n", str(ROOT / script)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{script} syntax error: {r.stderr}")

    def test_fast_check_status_cli(self):
        r = subprocess.run([str(ROOT / "bin" / "fast_check.sh"), "--status"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Slot & Host Status", r.stdout)

    def test_portable_timeout_duration_and_pgroup_kill(self):
        self.assertEqual(portable_timeout.parse_duration("15"), 15.0)
        self.assertEqual(portable_timeout.parse_duration("2m"), 120.0)
        self.assertEqual(portable_timeout.parse_duration("0.5s"), 0.5)

        # Normal command propagates exact exit code
        r_ok = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "portable_timeout.py"), "5", "sh", "-c", "exit 7"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_ok.returncode, 7)

        # Timed-out command returns GNU 124 AND kills backgrounded child in process group
        with tempfile.TemporaryDirectory() as td:
            pid_file = os.path.join(td, "child.pid")
            t0 = time.time()
            r_to = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "bin" / "portable_timeout.py"),
                    "-k",
                    "1",
                    "0.4",
                    "sh",
                    "-c",
                    f"sleep 30 & echo $! > {pid_file}; wait",
                ],
                capture_output=True,
                text=True,
            )
            elapsed = time.time() - t0
            self.assertEqual(r_to.returncode, 124)
            self.assertLess(elapsed, 4.0)
            child_pid = int(pathlib.Path(pid_file).read_text(encoding="utf-8").strip())
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_lease_triage_pr_classification(self):
        # 1. Own PR -> SELF_OPEN_PR
        self.assertEqual(
            lease_triage.classify_open_pr(
                {"state": "open", "user": {"login": "nijv"}, "body": "Lease: abc"},
                handle="nijv",
            ),
            "SELF_OPEN_PR",
        )
        # 2. Statement-only PR -> IGNORE
        self.assertEqual(
            lease_triage.classify_open_pr(
                {"state": "open", "user": {"login": "alice"}, "body": "Lease: abc"},
                handle="nijv",
                check_files=[{"filename": "statements/mo-123.lean"}],
            ),
            "IGNORE",
        )
        # 3. Bot-REJECTED open PR -> IGNORE
        self.assertEqual(
            lease_triage.classify_open_pr(
                {"state": "open", "user": {"login": "alice"}, "body": "Lease: abc"},
                handle="nijv",
                check_files=[{"filename": "proofs/mo-123.lean"}],
                comments=[{"user": {"login": "lefttosolve-merger[bot]"}, "body": "**REJECTED**: already on main"}],
            ),
            "IGNORE",
        )
        # 4. Stale `Lease: none` PR with 0 check-runs -> STALE_UNLEASED_PR (solvable!)
        self.assertEqual(
            lease_triage.classify_open_pr(
                {
                    "state": "open",
                    "user": {"login": "bob"},
                    "body": "Lease: none (sent without a desk lease)\nAgent: foo",
                },
                handle="nijv",
                check_files=[{"filename": "proofs/mo-123.lean"}],
                check_runs=[],
            ),
            "STALE_UNLEASED_PR",
        )
        # 5. Active leased PR from another user -> COMPETING_ACTIVE_PR
        self.assertEqual(
            lease_triage.classify_open_pr(
                {
                    "state": "open",
                    "user": {"login": "carol"},
                    "body": "Lease: 9f8e7d6c-1234\nAgent: claude",
                },
                handle="nijv",
                check_files=[{"filename": "proofs/mo-123.lean"}],
                check_runs=[],
            ),
            "COMPETING_ACTIVE_PR",
        )
        # 6. Passing CI PR even without lease -> COMPETING_ACTIVE_PR
        self.assertEqual(
            lease_triage.classify_open_pr(
                {"state": "open", "user": {"login": "dave"}, "body": "Lease: none"},
                handle="nijv",
                check_files=[{"filename": "proofs/mo-123.lean"}],
                check_runs=[{"status": "completed", "conclusion": "success"}],
            ),
            "COMPETING_ACTIVE_PR",
        )

    def test_lease_triage_dead_end_memory(self):
        with tempfile.TemporaryDirectory() as td:
            old_dead = lease_triage.DEAD_ENDS_FILE
            try:
                lease_triage.DEAD_ENDS_FILE = os.path.join(td, "dead.json")
                rc = lease_triage.main(["mark-dead", "mo-999999", "--reason", "Goldbach equiv", "--chat", "chat1"])
                self.assertEqual(rc, 0)
                res = lease_triage.check_target("mo-999999", auto_sync_stmt=False)
                self.assertEqual(res["verdict"], "SKIP")
                self.assertEqual(res["reason"], "SAME_SESSION_DEAD_END")
            finally:
                lease_triage.DEAD_ENDS_FILE = old_dead

    def test_branch_name_sanitization(self):
        self.assertEqual(pr_submitter.branch_name("mo-12345"), "oma/mo-12345")
        self.assertEqual(pr_submitter.branch_name("a/b c@d"), "oma/a-b-c-d")
        self.assertLessEqual(len(pr_submitter.branch_name("x" * 200)), 84)

    def test_disproofs_also_use_proofs_subdir(self):
        src = (ROOT / "bin" / "pr_submitter.py").read_text(encoding="utf-8")
        self.assertIn('subdir = "proofs"', src)
        self.assertNotIn('subdir = "disproofs"', src)

    def test_competing_title_regex_whole_token(self):
        import re
        pid = "mo-407736"
        pat = re.compile(rf"(?<![A-Za-z0-9_.-]){re.escape(pid)}(?![A-Za-z0-9_.-])", re.I)
        for should_match in ("mo-407736", "mo-407736: proof", "Proof: mo-407736", "disproof: MO-407736"):
            self.assertIsNotNone(pat.search(should_match), should_match)
        for should_not in ("mo-4077361", "mo-407736.R1.H1", "xmo-407736"):
            self.assertIsNone(pat.search(should_not), should_not)

    def test_prioritize_targets_tiers_and_cap(self):
        now = 10_000.0
        eligible = [
            ("fresh_old", "/p/fresh_old.lean", 100.0),
            ("fresh_new", "/p/fresh_new.lean", 500.0),
            ("retry_due", "/p/retry_due.lean", 200.0),
            ("open_active", "/p/open_active.lean", 300.0),
            ("open_due_1", "/p/open_due_1.lean", 400.0),
            ("open_due_2", "/p/open_due_2.lean", 450.0),
        ]
        cooldowns = {
            "retry_due": {"until": now - 10, "reason": "API_ERR", "pr": None, "checked_at": 1000},
            "open_active": {"until": now + 900, "reason": "OPEN#1", "pr": 1, "checked_at": 9500},
            "open_due_1": {"until": now - 5, "reason": "OPEN#2", "pr": 2, "checked_at": 2000},
            "open_due_2": {"until": now - 5, "reason": "OPEN#3", "pr": 3, "checked_at": 1500},
        }
        ordered = pr_submitter.prioritize_targets(eligible, cooldowns, now, max_rechecks=1)
        pids = [x[0] for x in ordered]
        self.assertEqual(pids, ["fresh_new", "fresh_old", "retry_due", "open_due_2"])

    def test_load_cooldowns_seeds_recent_log_entries(self):
        with tempfile.TemporaryDirectory() as td:
            cd_file = os.path.join(td, "cooldowns.json")
            log_file = os.path.join(td, "pr_submitter.log")
            now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 60))
            old_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 7200))
            with open(log_file, "w") as f:
                f.write(f"[{now_str}] BLOCKED mo-999: OPEN#12345\n")
                f.write(f"[{old_str}] BLOCKED mo-111: OPEN#11111\n")
            seeded = pr_submitter.load_cooldowns(cooldown_file=cd_file, log_file=log_file, open_cooldown=2700)
            self.assertIn("mo-999", seeded)
            self.assertEqual(seeded["mo-999"]["pr"], 12345)
            self.assertNotIn("mo-111", seeded)

            with open(cd_file, "w") as f:
                json.dump({"mo-777": {"until": 9999999999, "pr": 777}}, f)
            loaded = pr_submitter.load_cooldowns(cooldown_file=cd_file, log_file=log_file, open_cooldown=2700)
            self.assertEqual(list(loaded.keys()), ["mo-777"])


if __name__ == "__main__":
    unittest.main()
