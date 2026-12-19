# Bash compatibility guards for generated and shipped remote entry points.
# Uses /bin/bash, isolated managed homes and mocked privileged commands; no box connections.
import io
import os
import re
import shutil
import tarfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from clean_support import ABOVE_FLOOR_KIB, CleanFixture
from gc_shell_support import alive, mock_gc
from rbox import admin, clean, config, ensure, fleet, job_records, jobs, pick, runner, scheduling, transfer
from rbox.clean import timer
from rbox.remote import Remote
from rbox.tasks import agent
from rbox.tasks.model import Record, Spec
from shell_support import install_timeout, run_script

KEY = "a" * 32
STAMP = "b" * 64


class ShellCompatibilityTests(CleanFixture):
    def setUp(self) -> None:
        super().setUp()
        for name in ("mkdir", "mktemp", "tar", "gzip", "git", "cp", "xargs", "touch", "dirname", "mv",
                     "timeout", "env", "cut", "od"):
            executable = shutil.which(name)
            if executable:
                (self.bin / name).symlink_to(executable)
        install_timeout(self.bin, self.env["PATH"])
        self.box = config.parse_box({"name": "box-a", "tools": {
            "rust": "stable", "foundry": "stable", "node": "22", "playwright": "latest"}})
        spec = Spec(KEY, "box-a", "builder", "demo", "c" * 40, ("/bin/bash", "-uc", "printf ran"),
                    (), 1, STAMP, 0, 1024 ** 3)
        self.record = Record(spec, "d" * 64, "PREPARING", token="fixture")

    def run_shell(self, script: str, *, data: bytes | None = None) -> runner.Result:
        result = runner.run(["/bin/bash", "-n"], data=script.encode(), env=self.env)
        self.assertEqual(result.code, 0, result.stderr)
        return run_script(script, options=('-eu',), data=data, env=self.env)

    def test_generated_and_shipped_entry_points_parse_with_system_bash(self) -> None:
        scripts = {"clean-" + level: clean.script("box-a", level=level, repo="demo")
                   for level in ("safe", "cache", "target")}
        scripts.update({
            "clean-named": clean.script("box-a", targets=("demo",)),
            "sync-receive": transfer.checkout("~/tree", self.record.spec.head, box=self.box, repo="demo"),
            "job-worker": jobs.worker(KEY, "~/tree", ["true"], repo="demo"),
            "task-agent": agent.script(self.record),
            "admission": scheduling.admission(self.box, "demo", "~/tree"),
            "acquire": scheduling.acquire(0, KEY, "demo"),
            "ensure-tools": ensure.script(self.box).decode(),
            "ensure-bootstrap": ensure.bootstrap(self.box, STAMP, True).decode(),
            "ensure-node-bootstrap": ensure.bootstrap(self.box, STAMP, True, node=True).decode(),
            "fleet-probe": fleet.PROBE_SCRIPT,
            "pick-probe": pick.PROBE_SCRIPT,
        })
        remote = Remote(self.box)
        with patch.object(jobs, "require", return_value=STAMP), patch.object(
            remote, "execute", return_value=runner.Result(0, KEY.encode())
        ) as execute, patch.object(jobs.uuid, "uuid4") as identifier, \
                patch.object(job_records, "remember_job"):
            identifier.return_value.hex = KEY
            jobs.start(remote, ["true"], repo="demo")
        self.assertEqual(execute.call_args.args[0], "bash -s")
        scripts["job-launch"] = execute.call_args.kwargs["data"].decode()
        for directory in (ensure.BOOTSTRAP, Path(clean.__file__).parent):
            for path in directory.rglob("*.sh"):
                source = path.read_text()
                scripts[str(path.relative_to(directory.parent))] = source
                for tag in ("RUSTUP", "FOUNDRY", "NODE", "PLAYWRIGHT"):
                    match = re.search(r"<<'" + tag + r"'\n(.*?)\n" + tag, source, re.S)
                    if match:
                        scripts[path.name + ":" + tag] = match[1]
        for name, script in scripts.items():
            with self.subTest(entry=name):
                result = runner.run(["/bin/bash", "-n"], data=script.encode(), env=self.env)
                self.assertEqual(result.code, 0, result.stderr)

    def test_clean_each_level_executes_with_empty_arrays_under_nounset(self) -> None:
        for level in ("safe", "cache", "target"):
            with self.subTest(level=level):
                result = self.run_shell(clean.script("box-a", level=level, repo="demo"))
                self.assertEqual(result.code, 0, result.stderr)
                self.assertIn(b"box-a freed", result.stdout)

    def test_named_clean_executes_with_empty_protection_and_selection_under_nounset(self) -> None:
        target = self.directory("target/demo")
        result = self.run_shell(clean.script("box-a", targets=("demo",)))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertFalse(target.exists())
        self.assertIn(b"removed target demo", result.stdout)

    def test_cleanup_helpers_handle_empty_path_and_selection_arrays_under_nounset(self) -> None:
        script = clean.script("box-a") + '''
safe_path "$root/"
test "$(normalize_path "$root/")" = "$root"
! was_selected "$root/work"
! is_protected "$root/work"
'''
        result = self.run_shell(script)
        self.assertEqual(result.code, 0, result.stderr)

    def test_admission_executes_cleanup_under_nounset(self) -> None:
        self.tool("df", '[[ "$1" != -Pi ]] || exit 1\n'
                  'n=$(cat "$HOME/probes" 2>/dev/null || echo 0)\n'
                  'n=$((n + 1)); echo "$n" > "$HOME/probes"\n'
                  f'free={ABOVE_FLOOR_KIB}; (( n >= 3 )) || free=1024\n'
                  'printf "Filesystem Blocks Used Available Capacity Mounted\\n'
                  'fixture 99999999 1 %s 1%% /\\n" "$free"')
        box = replace(self.box, scheduling=config.Scheduling(min_free_gib=10))
        result = self.run_shell(scheduling.admission(box, "demo", "~/tree"))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual((self.home / "probes").read_text(), "4\n")

    def payload(self, directory: Path) -> str:
        source = self.home / "source"
        source.mkdir()
        (source / "file").write_text("fixture\n")
        for arguments in (("init", "-q"), ("add", "."),
                          ("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "commit", "-qm", "fixture")):
            runner.run(["git", *arguments], cwd=source).check()
        head = runner.run(["git", "rev-parse", "HEAD"], cwd=source).check().stdout.decode().strip()
        directory.mkdir(parents=True)
        runner.run(["git", "bundle", "create", str(directory / "checkout.bundle"), "HEAD"],
                   cwd=source).check()
        for name in ("submodules", "deleted", "intent", "index.patch", "work.patch"):
            (directory / name).touch()
        return head

    def test_sync_payload_receive_and_apply_under_nounset(self) -> None:
        payload = self.home / "payload"
        head = self.payload(payload)
        # Pin the probe above the default floor; the host disk must not decide admission.
        self.tool("df", "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n"
                  f"fixture 99999999 1 {ABOVE_FLOOR_KIB} 1%% /\\n'\n")
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as output:
            for path in payload.iterdir():
                output.add(path, arcname=path.name)
        result = self.run_shell(transfer.checkout("~/tree", head, box=self.box, repo="demo"),
                                data=archive.getvalue())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual((self.home / "tree/file").read_text(), "fixture\n")
        self.assertEqual(list(self.root.glob("sync.*")), [])
        self.assertFalse((self.root / "holder").exists())

    def test_sync_receive_expiry_releases_payload_and_lock_under_nounset(self) -> None:
        os.mkfifo(self.home / "input")
        with patch.object(transfer, "SYNC_TIMEOUT", 0.1):
            script = transfer.checkout("~/tree", self.record.spec.head, repo="demo")
        result = self.run_shell('exec 7<>"$HOME/input"\nexec 0<&7\n' + script)
        self.assertEqual(result.code, 125, result.stderr)
        self.assertEqual(list(self.root.glob("sync.*")), [])
        self.assertFalse((self.root / "holder").exists())
        result = self.run_shell('exec 9>"$HOME/.rbox/lock"\n' + jobs.lock_script(0))
        self.assertEqual(result.code, 0, result.stderr)

    def test_empty_receive_rejected_without_coreutils_timeout(self) -> None:
        (self.bin / "timeout").unlink()
        result = self.run_shell(transfer.checkout("~/tree", self.record.spec.head, repo="demo"))
        self.assertEqual(result.code, 1)
        self.assertNotIn(b"Payload receive requires coreutils timeout", result.stderr)
        self.assertFalse((self.home / "tree").exists())

    def test_job_worker_executes_and_records_exit_under_nounset(self) -> None:
        job = self.job(int(KEY, 16))
        result = self.run_shell(jobs.worker(KEY, "~", ["printf", "ran"], repo="demo"))
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"ran")
        self.assertEqual((job / "exit").read_text(), "0\n")

    def test_task_agent_executes_received_payload_under_nounset(self) -> None:
        self.job(int(KEY, 16))
        head = self.payload(self.root / "inbox/objects" / KEY / "input")
        (self.root / "stamp").write_text(STAMP)
        record = replace(self.record, spec=replace(self.record.spec, head=head))
        with patch.object(agent, "callback", side_effect=lambda operation, _: "task_callback " + operation):
            script = agent.script(record)
        callbacks = 'task_callback() { printf "%s\\n" "$*" >> "$HOME/callbacks"; }\n'
        result = self.run_shell(callbacks + script)
        self.assertEqual(result.code, 0, result.stderr)
        self.assertEqual(result.stdout, b"ran")
        self.assertEqual((self.root / "task-work" / KEY / "file").read_text(), "fixture\n")
        events = (self.home / "callbacks").read_text().splitlines()
        self.assertEqual([event.split()[0] for event in events],
                         ["register", "guard", "start", "running", "finish"])
        self.assertEqual(events[-1], "finish 0 1 0")

    def test_ensure_bootstrap_executes_base_with_mocked_privileged_commands(self) -> None:
        mock_gc(self)
        self.tool("dpkg-query", "printf 'install ok installed'\n")
        self.tool("apt-get", "exit 99\n")
        self.tool("getconf", "printf '262144\\n'\n")
        units, library = (self.home / name for name in ("units", "lib"))
        units.mkdir()
        box = replace(self.box, tools={}, packages=())
        with patch.multiple(timer, SYSTEMD_UNITS=str(units), LIBRARY=str(library)), \
                patch.object(admin, "SYSTEM_PATH", str(self.bin)):
            result = self.run_shell(ensure.bootstrap(box, STAMP, True).decode())
        self.assertEqual(result.code, 0, result.stderr)
        self.assertIn(b"ensure complete\n", result.stdout)
        self.assertEqual((self.root / "stamp").read_text(), STAMP + "\n")
        self.assertFalse((self.home / "systemctl-calls").exists())
        self.assertEqual(list(units.iterdir()), [])
        self.assertTrue((self.root / "gc-loop.sh").is_file())
        self.assertTrue(alive(self))
