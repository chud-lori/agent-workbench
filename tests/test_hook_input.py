import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

LIB = Path(__file__).resolve().parents[1] / "harness" / "hooks" / "lib" / "hook-input.sh"


def error_log_for(state_dir: Path) -> tuple[str, bool]:
    script = f'source "{LIB}"; printf %s "$HOOK_ERROR_LOG"; echo ran 2>>"$HOOK_ERROR_LOG" >&2'
    env = {**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(state_dir)}
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, check=False)
    return done.stdout, "ran" in Path(done.stdout).read_text() if done.stdout != "/dev/null" else True


class HookErrorLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        for path in self.root.rglob("*"):
            path.chmod(stat.S_IRWXU)
        self.tmp.cleanup()

    def test_a_writable_state_dir_gets_the_log_file(self) -> None:
        log, ran = error_log_for(self.root)
        self.assertEqual(log, str(self.root / "hook-errors.log"))
        self.assertTrue(ran)

    def test_a_log_that_cannot_be_opened_falls_back_so_the_command_still_runs(self) -> None:
        unwritable_file = self.root / "ro-file"
        unwritable_file.mkdir()
        (unwritable_file / "hook-errors.log").write_text("")
        (unwritable_file / "hook-errors.log").chmod(0o444)
        unwritable_dir = self.root / "ro-dir"
        unwritable_dir.mkdir()
        unwritable_dir.chmod(0o555)
        for state in (self.root / "missing", unwritable_file, unwritable_dir):
            with self.subTest(state=state.name):
                self.assertEqual(error_log_for(state)[0], "/dev/null")


if __name__ == "__main__":
    unittest.main()
