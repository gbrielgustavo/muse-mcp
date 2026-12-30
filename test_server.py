"""Unit tests for muse-mcp server using mocked subprocess calls."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import server


def make_git_repo(base: Path, dirty: bool = False) -> Path:
    repo = base / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "hello.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.txt"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
    if dirty:
        (repo / "hello.txt").write_text("modified\n", encoding="utf-8")
    return repo


def _call(*args, **kwargs) -> dict:
    raw = server.run_muse_task(*args, **kwargs)
    assert isinstance(raw, str)
    return json.loads(raw)


class TestMuseMCPServer(unittest.TestCase):
    def test_missing_cwd_blocked(self) -> None:
        result = _call("List files", r"C:\does\not\exist\muse_test_xyz")
        self.assertEqual(result["status"], "blocked_preflight")
        self.assertIsNone(result["exit_code"])
        self.assertIn("does not exist", result["error_tail"])

    def test_non_git_folder_warns_and_proceeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = MagicMock()
            proc.returncode = 0
            event = {
                "payload_type": "run.terminal.completed",
                "payload": {
                    "kind": "run_terminal",
                    "terminal": "completed",
                    "text": "Done without git",
                    "reason": None,
                },
            }
            proc.communicate.return_value = (json.dumps(event) + "\n", "")

            fake_git = subprocess.CompletedProcess(
                args=["git", "rev-parse", "--show-toplevel"],
                returncode=128,
                stdout="",
                stderr="fatal: not a git repository",
            )
            with (
                patch("server.run_git", return_value=fake_git),
                patch("server.resolve_muse_executable", return_value=r"C:\fake\muse.cmd"),
                patch("server.subprocess.Popen", return_value=proc),
            ):
                result = _call("List files", tmp)

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["final_message"], "Done without git")
            self.assertEqual(result["git_status_short"], "")
            self.assertEqual(result["git_diff_stat"], "")
            self.assertIn("not a Git repository", result["warning"])

    def test_dirty_git_tree_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_git_repo(Path(tmp), dirty=True)
            result = _call("List files", str(repo))
            self.assertEqual(result["status"], "blocked_preflight")
            self.assertIsNone(result["exit_code"])
            self.assertIn("dirty", result["error_tail"].lower())

    def test_dirty_git_tree_allowed_with_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_git_repo(Path(tmp), dirty=True)
            repo_path, is_git, warning, err = server.preflight_check(
                str(repo), allow_dirty=True
            )
            self.assertIsNone(err)
            self.assertTrue(is_git)
            self.assertEqual(repo_path, repo.resolve())
            self.assertIn("allow_dirty=True", warning)

    def test_allow_concurrent_writes_bypasses_per_cwd_lock_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            lock_dir = repo / "locks"
            proc = MagicMock()
            proc.returncode = 0
            event = {
                "payload_type": "run.terminal.completed",
                "payload": {
                    "kind": "run_terminal",
                    "terminal": "completed",
                    "text": "Done",
                    "reason": None,
                },
            }
            proc.communicate.return_value = (json.dumps(event) + "\n", "")

            with (
                patch("server.LOCK_DIR", lock_dir),
                patch("server.resolve_muse_executable", return_value=r"C:\fake\muse.cmd"),
                patch(
                    "server.preflight_check",
                    return_value=(repo, True, "Git working tree is dirty; proceeding because allow_dirty=True.", None),
                ),
                patch("server.collect_git_summary", return_value=("M a.py", "")),
                patch("server.subprocess.Popen", return_value=proc),
            ):
                with server.acquire_run_guards(repo, read_only=False) as err1:
                    self.assertIsNone(err1)
                    with server.acquire_run_guards(
                        repo, read_only=False, allow_concurrent_writes=True
                    ) as err2:
                        self.assertIsNone(err2)
                    result = _call(
                        "Edit b.py",
                        str(repo),
                        allow_dirty=True,
                        allow_concurrent_writes=True,
                    )

            self.assertEqual(result["status"], "ok")
            self.assertIn("allow_dirty=True", result["warning"])
            self.assertIn("allow_concurrent_writes=True", result["warning"])

    def test_max_steps_and_timeout_clamping(self) -> None:
        self.assertEqual(server.clamp_int(0, 30, 100), 30)
        self.assertEqual(server.clamp_int(-5, 30, 100), 30)
        self.assertEqual(server.clamp_int(9, 30, 100), 30)
        self.assertEqual(server.clamp_int(250, 30, 100), 100)
        self.assertEqual(server.clamp_int(45, 30, 100), 45)
        self.assertEqual(server.clamp_int(5, 600, 1800), 600)
        self.assertEqual(server.clamp_int(300, 600, 1800), 600)
        self.assertEqual(server.clamp_int(9999, 600, 1800), 1800)

    def test_prompt_temp_file_creation_locked_flags_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_git_repo(Path(tmp))
            captured: dict[str, object] = {}

            def fake_popen(cmd, **kwargs):
                cmd_str = cmd if isinstance(cmd, str) else " ".join(cmd)
                captured["cmd_str"] = cmd_str
                captured["kwargs"] = kwargs

                # Extract --prompt-file path from command
                if isinstance(cmd, list):
                    pf_path = cmd[cmd.index("--prompt-file") + 1]
                else:
                    # Parse from quoted cmd.exe string
                    marker = "--prompt-file "
                    rest = cmd.split(marker, 1)[1]
                    if rest.startswith('"'):
                        pf_path = rest[1:].split('"', 1)[0]
                    else:
                        pf_path = rest.split(" ", 1)[0]

                captured["pf_path"] = pf_path
                captured["pf_exists_during_run"] = os.path.exists(pf_path)
                captured["pf_contents"] = Path(pf_path).read_text(encoding="utf-8")

                proc = MagicMock()
                proc.returncode = 0
                event = {
                    "payload_type": "run.terminal.completed",
                    "payload": {
                        "kind": "run_terminal",
                        "terminal": "completed",
                        "text": "Listed hello.txt\n```json\n{\"commands_run\":[{\"cmd\":\"ls\",\"exit\":0,\"summary\":\"ok\"}],\"edited_after_last_test\":false,\"unverified\":[]}\n```",
                        "reason": None,
                    },
                }
                proc.communicate.return_value = (json.dumps(event) + "\n", "")
                return proc

            with (
                patch("server.LOCK_DIR", Path(tmp) / "locks"),
                patch("server.resolve_muse_executable", return_value=r"C:\fake\muse.cmd"),
                patch("server.preflight_check", return_value=(repo.resolve(), True, "", None)),
                patch("server.collect_git_details", return_value=("", "", [], "")),
                patch("server.subprocess.Popen", side_effect=fake_popen),
            ):
                result = _call(
                    prompt="Check hello.txt",
                    cwd=str(repo),
                    max_steps=999,  # should clamp to 100
                    timeout_seconds=5,  # should clamp to 600
                )

            self.assertEqual(result["status"], "ok")
            self.assertIsNone(result["error_kind"])
            self.assertEqual(result["exit_code"], 0)
            self.assertIsInstance(result["duration_seconds"], (int, float))
            self.assertIsNotNone(result["parsed_summary"])
            self.assertEqual(result["parsed_summary"]["edited_after_last_test"], False)
            self.assertTrue(captured["pf_exists_during_run"])
            self.assertFalse(os.path.exists(str(captured["pf_path"])))
            pf_contents = str(captured["pf_contents"])
            self.assertIn("Check hello.txt", pf_contents)
            self.assertIn("Scope constraint:", pf_contents)
            self.assertIn("Verification rule:", pf_contents)
            self.assertIn("DATABASE_URL", pf_contents)
            self.assertIn("Detected local toolchains:", pf_contents)

            cmd_str = str(captured["cmd_str"])
            self.assertIn("--model muse-ember-1.1", cmd_str)
            self.assertIn("--reasoning-effort max", cmd_str)
            self.assertIn("--contributor-mode off", cmd_str)
            self.assertIn("--disable-sandbox", cmd_str)
            self.assertIn("--disable-approval", cmd_str)
            self.assertIn("--trust-workspace", cmd_str)
            self.assertIn("--no-session-log", cmd_str)
            self.assertIn("--max-model-steps 100", cmd_str)
            self.assertIn("--json", cmd_str)

            kwargs = captured["kwargs"]
            assert isinstance(kwargs, dict)
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)

    def test_jsonl_filtering_strips_noise_and_truncates(self) -> None:
        noisy_lines = [
            "muse: workspace root: C:\\repo (cwd default)",
            json.dumps(
                {
                    "payload_type": "task.lifecycle.output",
                    "payload": {"kind": "task_lifecycle", "text": "NOISY INTERMEDIATE"},
                }
            ),
            json.dumps(
                {
                    "payload_type": "tool.result",
                    "payload": {"kind": "tool_result", "output": "MASSIVE TOOL OUTPUT"},
                }
            ),
            json.dumps(
                {
                    "payload_type": "run.usage",
                    "payload": {"kind": "run_usage", "input_tokens": 99999},
                }
            ),
            json.dumps(
                {
                    "payload_type": "run.terminal.completed",
                    "payload": {
                        "kind": "run_terminal",
                        "terminal": "completed",
                        "text": "A" * (server.MAX_FINAL_MESSAGE_CHARS + 1000),
                        "reason": None,
                    },
                }
            ),
        ]
        final_msg, err_text, failed = server.parse_muse_jsonl("\n".join(noisy_lines))
        self.assertFalse(failed)
        self.assertEqual(err_text, "")
        self.assertNotIn("NOISY INTERMEDIATE", final_msg)
        self.assertNotIn("MASSIVE TOOL OUTPUT", final_msg)
        capped = server.truncate_head(final_msg, server.MAX_FINAL_MESSAGE_CHARS)
        self.assertIn("[truncated:", capped)
        self.assertLess(len(capped), server.MAX_FINAL_MESSAGE_CHARS + 100)

    def test_timeout_kills_process_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_git_repo(Path(tmp))
            proc = MagicMock()
            proc.pid = 42424
            proc.communicate.side_effect = [
                subprocess.TimeoutExpired(cmd="muse", timeout=30),
                ("", "some stderr tail"),
            ]

            with (
                patch("server.resolve_muse_executable", return_value=r"C:\fake\muse.cmd"),
                patch("server.preflight_check", return_value=(repo.resolve(), True, "", None)),
                patch("server.collect_git_summary", return_value=("", "")),
                patch("server.subprocess.Popen", return_value=proc),
                patch("server.kill_process_tree") as mock_kill,
            ):
                result = _call("Long task", str(repo), timeout_seconds=30)

            mock_kill.assert_called_once_with(42424)
            self.assertEqual(result["status"], "timeout")
            self.assertIsNone(result["exit_code"])
            self.assertIn("timed out after 600s", result["error_tail"].lower())
            self.assertIn("some stderr tail", result["error_tail"])

    def test_terminal_error_event_sets_error_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_git_repo(Path(tmp))
            proc = MagicMock()
            proc.returncode = 1
            event = {
                "payload_type": "run.terminal.failed",
                "payload": {
                    "kind": "run_terminal",
                    "terminal": "failed",
                    "text": "",
                    "reason": "max_steps_exceeded",
                },
            }
            proc.communicate.return_value = (json.dumps(event) + "\n", "stderr detail")

            with (
                patch("server.resolve_muse_executable", return_value=r"C:\fake\muse.cmd"),
                patch("server.preflight_check", return_value=(repo.resolve(), True, "", None)),
                patch("server.collect_git_summary", return_value=("", "")),
                patch("server.subprocess.Popen", return_value=proc),
            ):
                result = _call("Fail task", str(repo))

            self.assertEqual(result["status"], "error")
            self.assertEqual(result["exit_code"], 1)
            self.assertIn("max_steps_exceeded", result["error_tail"])
            self.assertIn("stderr detail", result["error_tail"])

    def test_read_only_and_images_flags_forwarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            img = repo / "shot.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            captured: dict[str, str] = {}

            def fake_popen(cmd, **kwargs):
                captured["cmd"] = cmd if isinstance(cmd, str) else " ".join(cmd)
                proc = MagicMock()
                proc.returncode = 0
                event = {
                    "payload_type": "run.terminal.completed",
                    "payload": {
                        "kind": "run_terminal",
                        "terminal": "completed",
                        "text": "Reviewed image",
                        "reason": None,
                    },
                }
                proc.communicate.return_value = (json.dumps(event) + "\n", "")
                return proc

            with (
                patch("server.resolve_muse_executable", return_value=r"C:\fake\muse.cmd"),
                patch("server.preflight_check", return_value=(repo.resolve(), False, "", None)),
                patch("server.subprocess.Popen", side_effect=fake_popen),
            ):
                result = _call(
                    prompt="Describe shot.png",
                    cwd=str(repo),
                    read_only=True,
                    images=[str(img)],
                )

            self.assertEqual(result["status"], "ok")
            self.assertIn("--disable-write", captured["cmd"])
            self.assertIn("--image", captured["cmd"])
            self.assertIn("shot.png", captured["cmd"])

    def test_missing_image_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "server.preflight_check", return_value=(Path(tmp).resolve(), False, "", None)
            ):
                result = _call(
                    prompt="Check image",
                    cwd=tmp,
                    images=[str(Path(tmp) / "missing.png")],
                )
            self.assertEqual(result["status"], "blocked_preflight")
            self.assertIn("does not exist", result["error_tail"])

    def test_per_cwd_write_lock_blocks_second_writer_but_allows_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            with server.acquire_run_guards(repo, read_only=False) as err1:
                self.assertIsNone(err1)
                with server.acquire_run_guards(repo, read_only=False) as err2:
                    self.assertIsNotNone(err2)
                    self.assertIn("already running", str(err2))
                with server.acquire_run_guards(repo, read_only=True) as err3:
                    self.assertIsNone(err3)

    def test_parsed_summary_valid_missing_malformed(self) -> None:
        valid = (
            "All done.\n"
            "```json\n"
            '{"commands_run":[{"cmd":"pytest","exit":0,"summary":"passed"}],"edited_after_last_test":false,"unverified":["e2e"]}\n'
            "```"
        )
        parsed, warn = server.parse_muse_summary_block(valid)
        self.assertEqual(warn, "")
        assert parsed is not None
        self.assertEqual(parsed["unverified"], ["e2e"])
        self.assertFalse(parsed["edited_after_last_test"])

        missing, warn_missing = server.parse_muse_summary_block("Just plain text.")
        self.assertIsNone(missing)
        self.assertIn("missing", warn_missing.lower())

        malformed, warn_bad = server.parse_muse_summary_block("```json\n{not valid json\n```")
        self.assertIsNone(malformed)
        self.assertIn("malformed", warn_bad.lower())

        wrong_keys, warn_keys = server.parse_muse_summary_block('```json\n{"foo": "bar"}\n```')
        self.assertIsNone(wrong_keys)
        self.assertIn("missing expected keys", warn_keys.lower())

    def test_usage_telemetry_extracted_from_jsonl(self) -> None:
        lines = [
            json.dumps(
                {
                    "payload_type": "run.usage",
                    "payload": {
                        "kind": "run_usage",
                        "models": [
                            {
                                "model": "muse-ember-1.1",
                                "input_tokens": 12345,
                                "cached_tokens": 5000,
                                "output_tokens": 321,
                                "reasoning_tokens": 100,
                            }
                        ],
                        "calls": 2,
                        "completed_calls": 2,
                        "failed_calls": 0,
                        "allowance": {
                            "window": {"used_percent": 12, "resets_at_ms": 1798060278000},
                            "weekly": {"used_percent": 3, "resets_at_ms": 1798416000000},
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "payload_type": "run.terminal.completed",
                    "payload": {"kind": "run_terminal", "terminal": "completed", "text": "ok"},
                }
            ),
        ]
        msg, err, failed, usage = server.parse_muse_jsonl_detailed("\n".join(lines))
        self.assertEqual(msg, "ok")
        self.assertEqual(err, "")
        self.assertFalse(failed)
        assert usage is not None
        self.assertEqual(usage["input_tokens"], 12345)
        self.assertEqual(usage["allowance"]["window_used_percent"], 12)
        self.assertIsNotNone(usage["allowance"]["window_resets_at"])

    def test_changed_files_and_numstat_parsing(self) -> None:
        porcelain = " M src/app.py\n?? tests/test_new.py\nR  old.py -> new.py\n"
        changed = server._parse_changed_files(porcelain)
        self.assertEqual(
            changed,
            [
                {"path": "src/app.py", "change": "M"},
                {"path": "tests/test_new.py", "change": "??"},
                {"path": "new.py", "change": "R"},
            ],
        )
        many = "\n".join(f"{i}\t0\tfile_{i}.py" for i in range(60))
        capped = server._cap_lines(many, 50)
        self.assertIn("truncated: 10 more lines omitted", capped)

    def test_429_cooldown_fast_fail_expiry_and_manual_clear(self) -> None:
        import datetime as dt

        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            with patch("server.LOCK_DIR", lock_dir):
                reset_text = "HTTP 429 Too Many Requests: quota exceeded, resets at 2027-01-04T00:00:00Z"
                self.assertTrue(server.is_rate_limit_error(reset_text))
                parsed_reset = server.parse_rate_limit_reset_at(reset_text)
                self.assertEqual(parsed_reset, "2027-01-04T00:00:00Z")

                server.record_rate_limit_cooldown(parsed_reset, reset_text)
                active_reset, reason = server.check_rate_limit_cooldown(
                    now=dt.datetime(2027, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
                )
                self.assertEqual(active_reset, "2027-01-04T00:00:00Z")
                self.assertIn("429", reason)

                # Fast-fail before spawning subprocess
                with (
                    patch("server._utcnow", return_value=dt.datetime(2027, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)),
                    patch("server.subprocess.Popen") as mock_popen,
                ):
                    result = _call("Do work", str(tmp))
                    mock_popen.assert_not_called()
                    self.assertEqual(result["status"], "rate_limited")
                    self.assertEqual(result["error_kind"], "rate_limit_429")
                    self.assertEqual(result["rate_limit_reset_at"], "2027-01-04T00:00:00Z")

                # Expired cooldown clears automatically
                expired_reset, _ = server.check_rate_limit_cooldown(
                    now=dt.datetime(2027, 1, 4, 0, 0, 1, tzinfo=dt.timezone.utc)
                )
                self.assertIsNone(expired_reset)
                self.assertFalse((lock_dir / server.RATE_LIMIT_FILE_NAME).exists())

                # Manual clear works
                server.record_rate_limit_cooldown("2027-01-10T00:00:00Z", "429")
                (lock_dir / server.RATE_LIMIT_FILE_NAME).unlink()
                cleared_reset, _ = server.check_rate_limit_cooldown(
                    now=dt.datetime(2027, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
                )
                self.assertIsNone(cleared_reset)

    def test_toolchain_detection_fallback(self) -> None:
        with patch("server.shutil.which", side_effect=lambda name: f"/bin/{name}" if name in ("go", "python") else None):
            summary = server.detect_local_toolchains(force_refresh=True)
            self.assertIn("present=[go, python]", summary)
            self.assertIn("gcc (go test -race / CGO unavailable)", summary)
            self.assertIn("flutter", summary)

        with patch("server.shutil.which", side_effect=OSError("boom")):
            fallback = server.detect_local_toolchains(force_refresh=True)
            self.assertIn("unavailable", fallback)

    def test_global_concurrency_cap_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            lock_dir = repo / "locks"
            handles = []
            with patch("server.LOCK_DIR", lock_dir):
                try:
                    for idx in range(server.MAX_CONCURRENT_RUNS):
                        fh = server._try_acquire_file_lock(lock_dir / f"slot_{idx}.lock")
                        self.assertIsNotNone(fh)
                        handles.append(fh)
                    with server.acquire_run_guards(repo, read_only=True) as err:
                        self.assertIsNotNone(err)
                        self.assertIn("Maximum concurrent Muse runs", str(err))
                finally:
                    for fh in handles:
                        server._release_file_lock(fh)


if __name__ == "__main__":
    unittest.main()
