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
                        "text": "Listed hello.txt",
                        "reason": None,
                    },
                }
                proc.communicate.return_value = (json.dumps(event) + "\n", "")
                return proc

            with (
                patch("server.resolve_muse_executable", return_value=r"C:\fake\muse.cmd"),
                patch("server.preflight_check", return_value=(repo.resolve(), True, "", None)),
                patch("server.collect_git_summary", return_value=("", "")),
                patch("server.subprocess.Popen", side_effect=fake_popen),
            ):
                result = _call(
                    prompt="Check hello.txt",
                    cwd=str(repo),
                    max_steps=999,  # should clamp to 100
                    timeout_seconds=5,  # should clamp to 30
                )

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["final_message"], "Listed hello.txt")
            self.assertTrue(captured["pf_exists_during_run"])
            self.assertFalse(os.path.exists(str(captured["pf_path"])))
            self.assertIn("Check hello.txt", str(captured["pf_contents"]))
            self.assertIn("Scope constraint:", str(captured["pf_contents"]))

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
