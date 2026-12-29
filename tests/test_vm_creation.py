"""The part of docker-stack-vm.sh that creates the VM, run with stand-ins for Proxmox's commands."""
import os
import pty
import re
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "docker-stack-vm.sh"), encoding="utf-8") as f:
    SCRIPT = f.read()


def cut(pattern):
    found = re.search(pattern, SCRIPT, re.M | re.S)
    assert found, "not found in docker-stack-vm.sh: %s" % pattern
    return found.group(1)


# Each stand-in writes its arguments to $CALLS. Like Proxmox's qm, this one stops on a
# hang-up even if the script that runs it ignores the signal. $SLOW takes two seconds.
QM = """#!/usr/bin/env python3
import os, signal, sys, time
def note(text):
    with open(os.environ["CALLS"], "a") as f:
        f.write(text + "\\n")
def stop(number, _):
    note(signal.Signals(number).name + " stopped qm " + sys.argv[1])
    sys.exit(1)
signal.signal(signal.SIGHUP, stop)
signal.signal(signal.SIGTERM, stop)
note("qm " + " ".join(sys.argv[1:]))
if sys.argv[1] == os.environ["SLOW"]:
    time.sleep(2)
if sys.argv[1] == "config" and os.environ["VOLUME"]:
    print("unused0: " + os.environ["VOLUME"])
if sys.argv[1] == os.environ["FAIL"]:
    sys.exit("no space left")
"""
OTHER = """#!/bin/bash
echo "${0##*/} $*" >>"$CALLS"
"""


class VmCreationTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.calls = os.path.join(self.dir, "calls")
        self.log = os.path.join(self.dir, "build.log")
        bin_dir = os.path.join(self.dir, "bin")
        os.mkdir(bin_dir)
        for name, text in (("qm", QM), ("pvesm", OTHER)):
            path = os.path.join(bin_dir, name)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(path, 0o755)
        self.env = dict(os.environ, PATH=bin_dir + ":" + os.environ["PATH"], CALLS=self.calls,
                        LOG_FILE=self.log, SLOW="none", FAIL="none",
                        VOLUME="store:vm-900-disk-1")

    def program(self, storage_type="lvmthin", machine=" -machine q35"):
        return "\n".join([
            cut(r"^(YW=.*?^THIN=[^\n]*\n)"),
            cut(r"^(set -Eeuo pipefail\n.*?)^TEMP_DIR=\$\(mktemp -d\)\n"),
            cut(r"^(function msg_info\(\) \{.*?)^function check_root"),
            "TEMP_DIR=$(mktemp -d); pushd $TEMP_DIR >/dev/null",
            "VMID=900 STORAGE=store STORAGE_TYPE=%s FILE=image.qcow2 HN=docker BRG=vmbr0" % storage_type,
            "MAC=made-up-mac VLAN= MTU= CPU_TYPE= CORE_COUNT=2 RAM_SIZE=4096 DISK_SIZE=30G",
            "INSTALL_DOCKGE=no START_VM=yes FORMAT=,efitype=4m MACHINE='%s'" % machine,
            cut(r"^(case \$STORAGE_TYPE in\n.*?)^if ! command -v virt-customize"),
            cut(r'^(msg_info "Creating the Docker VM.*)\Z'),
        ])

    def lines(self):
        with open(self.calls, encoding="utf-8") as f:
            return [line for line in f.read().splitlines() if re.match(r"qm|pvesm|SIG", line)]

    def run_program(self, **options):
        done = subprocess.run(["bash", "-c", self.program(**options)], env=self.env, text=True,
                              capture_output=True, timeout=30)
        return done, self.lines()

    def test_firmware_disk_comes_from_proxmox_template(self):
        for machine in ("", " -machine q35"):
            with self.subTest(machine=machine):
                self.start_over("none")
                done, calls = self.run_program(machine=machine)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertFalse([c for c in calls if c.startswith("pvesm alloc")], "an empty EFI disk")
                self.assertIn("qm set 900 -efidisk0 store:1,efitype=4m", calls)
                self.assertTrue(any("-scsi0 store:vm-900-disk-1,discard=on,ssd=1,size=30G" in c
                                    for c in calls), calls)
                self.assertEqual(calls[-1], "qm start 900")

    def test_disk_name_is_read_back(self):
        self.env["VOLUME"] = "store:vm-900-disk-4"      # an old volume was in the way
        done, calls = self.run_program()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(any("-scsi0 store:vm-900-disk-4," in c for c in calls), calls)

    def test_missing_disk_stops_the_build(self):
        self.env["VOLUME"] = ""
        done, calls = self.run_program()
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("qm start 900", calls)

    def test_directory_storage_keeps_qcow2(self):
        self.env["VOLUME"] = "store:900/vm-900-disk-1.qcow2"
        done, calls = self.run_program(storage_type="dir")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("qm set 900 -efidisk0 store:1,efitype=4m,format=qcow2", calls)
        self.assertTrue(any("-scsi0 store:900/vm-900-disk-1.qcow2,size=30G" in c for c in calls), calls)

    def test_output_reaches_terminal_and_log(self):
        done, _ = self.run_program()
        self.assertIn("Completed Successfully!", done.stdout)
        with open(self.log, encoding="utf-8") as f:
            self.assertIn("Completed Successfully!", f.read())
        self.assertEqual(os.stat(self.log).st_mode & 0o777, 0o600)

    def test_failure_still_removes_the_vm(self):
        self.env["FAIL"] = "importdisk"
        done, calls = self.run_program()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("[ERROR]", done.stdout)
        self.assertIn("no space left", done.stdout)
        self.assertEqual(calls[-1], "qm destroy 900")

    def test_lost_terminal_does_not_stop_the_build(self):
        for slow in ("importdisk", "start"):
            with self.subTest(during=slow):
                self.start_over(slow)
                pid, terminal = self.on_a_terminal()
                os.close(terminal)          # what a closed web shell does
                os.waitpid(pid, 0)
                self.wait_for("Completed Successfully!", self.log)
                self.assertEqual(self.lines()[-1], "qm start 900")

    def test_ctrl_c_stops_the_copy(self):
        self.start_over("importdisk")
        pid, terminal = self.on_a_terminal()
        began = time.time()
        os.write(terminal, b"\x03")
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 130)
        self.assertLess(time.time() - began, 1.5)
        os.close(terminal)
        self.assertEqual(self.lines()[-1], "SIGTERM stopped qm importdisk")

    def start_over(self, slow):
        self.env["SLOW"] = slow
        for path in (self.calls, self.log):
            if os.path.exists(path):
                os.remove(path)

    def on_a_terminal(self):
        """Runs the script from a shell that owns the terminal. When that shell dies of a
        hang-up, the kernel hangs up on everything it was running."""
        pid, terminal = pty.fork()
        if pid == 0:
            os.execvpe("bash", ["bash", "-c", 'bash -c "$PROGRAM"; exit $?'],
                       dict(self.env, PROGRAM=self.program()))
        self.wait_for("qm " + self.env["SLOW"], self.calls)
        return pid, terminal

    def wait_for(self, text, path):
        for _ in range(200):
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    if text in f.read():
                        return
            time.sleep(0.05)
        self.fail("never seen: %s, only %s" % (text, self.lines()))


if __name__ == "__main__":
    unittest.main()
