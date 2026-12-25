"""Tests of docker-stack-vm.sh without Proxmox, Docker or Dockhand.

The first-boot script is cut out of its heredoc and run with bash against a fake
Dockhand API, with `docker`, `systemctl` and `df` replaced by stubs. The wizard's
notification URL function is cut out and run the same way.

Needs bash, curl and python3."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "docker-stack-vm.sh"), encoding="utf-8") as f:
    SCRIPT = f.read()

EVENTS = ["batch_update_success", "auto_update_success", "auto_update_failed",
          "auto_update_blocked", "container_unhealthy", "container_oom",
          "disk_space_warning", "newer_version_available", "vulnerability_critical"]
# The cases in the switch of sendToAppriseUrl, Dockhand v1.0.62.
SCHEMES = ("discord discords slack slacks mmost mmosts tgram gotify gotifys ntfy ntfys "
           "bark barks signal signals apprise apprises pushover pover mqtt mqtts json "
           "jsons workflows zabbix zabbixs").split()
# A made-up value: nothing is ever sent to it.
HOOK = "discord://1234/not-a-real-token"


def cut(pattern):
    found = re.search(pattern, SCRIPT, re.M | re.S)
    assert found, "not found in docker-stack-vm.sh: %s" % pattern
    return found.group(1)


def first_boot_script():
    return cut(r"""^cat <<'EOF' >"\$TEMP_DIR/initial-startup\.sh"\n(.*?)^EOF\n""")


class Dockhand:
    """The parts of Dockhand's API that first boot uses, with its status codes."""

    def __init__(self):
        self.environments, self.channels, self.links = [], [], []
        self.users, self.calls = [], []
        self.auth = False
        self.disk = {"enabled": True, "mode": "percentage", "threshold": 80, "thresholdGb": 50}
        self.semver = {"enabled": False}
        self.fail = {}                  # "METHOD /path" -> status to answer instead
        self.hang = set()               # "METHOD /path" that never answers in time
        self.ignore_disk_limit = False  # answer success but keep the old values

    def handle(self, method, path, body):
        self.calls.append("%s %s" % (method, path))
        if self.auth:
            return 401, {"error": "Authentication required"}
        if "%s %s" % (method, path) in self.hang:
            time.sleep(4)
            return 500, {"error": "too late"}
        forced = self.fail.get("%s %s" % (method, path))
        if forced:
            return forced, {"error": "forced"}
        if path == "/environments":
            if method == "POST":
                self.environments.append(dict(body, id=len(self.environments) + 1))
                return 200, self.environments[-1]
            return 200, self.environments
        if path == "/settings/general" or path == "/environments/1/update-check":
            return 200, {"success": True}
        if path == "/environments/1/disk-warning":
            if method == "POST" and not self.ignore_disk_limit:
                self.disk.update(body)
            return 200, self.disk if method == "GET" else {"success": True}
        if path == "/settings/semver":
            self.semver = body
            return 200, {"success": True}
        if path == "/notifications":
            if method == "POST":
                self.channels.append(dict(body, id=len(self.channels) + 7))
                return 200, self.channels[-1]
            return 200, self.channels
        if path == "/environments/1/notifications":
            if method == "GET":
                return 200, self.links
            if any(x["notificationId"] == body["notificationId"] for x in self.links):
                return 409, {"error": "already configured"}
            self.links.append(body)
            return 200, body
        m = re.match(r"/environments/1/notifications/(\d+)$", path)
        if m and method == "PUT":
            for link in self.links:
                if link["notificationId"] == int(m.group(1)):
                    link.update(body)
                    return 200, link
            return 404, {"error": "not found"}
        if path == "/stacks/scan":
            return 200, {"discovered": []}
        if path == "/users":
            if method == "POST":
                self.users.append(body)
                return 200, body
            return 200, self.users
        if path == "/auth/settings":
            if method == "PUT":
                self.auth = body["authEnabled"]
            return 200, {"authEnabled": self.auth}
        return 404, {"error": "no such route"}


def serve(fake):
    class Handler(BaseHTTPRequestHandler):
        def do_any(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            path = self.path[len("/api"):]
            if path == "/auth/settings" and self.command == "GET":
                status, reply = 200, {}
            else:
                status, reply = fake.handle(self.command, path, json.loads(raw) if raw else None)
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_any

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@unittest.skipUnless(shutil.which("bash") and shutil.which("curl"), "needs bash and curl")
class FirstBootTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.fake = Dockhand()
        server = serve(self.fake)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        for sub in ("opt/dockhand", "opt/dockhand_secrets", "opt/stacks", "bin"):
            os.makedirs(os.path.join(self.dir, sub))
        self.write("opt/dockhand/firstboot.env", "VM_HOSTNAME=docker\nTIMEZONE=Etc/UTC\n")
        self.stub("docker", 'echo "DOCKHAND_BIND=${DOCKHAND_BIND:-} $*" >>"%s/docker.log"' % self.dir)
        self.stub("systemctl", 'echo "$*" >>"%s/systemctl.log"' % self.dir)
        self.disk_gib(29)

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def read(self, name):
        try:
            with open(os.path.join(self.dir, name)) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def stub(self, name, body):
        self.write("bin/" + name, "#!/bin/sh\n%s\n" % body)
        os.chmod(os.path.join(self.dir, "bin", name), 0o755)

    def disk_gib(self, size):
        kib = size * 1048576 + 500000       # df rounds down to whole GiB
        self.stub("df", "printf 'Filesystem 1024-blocks Used Available Capacity Mounted\\n"
                        "/dev/sda1 %d 1 1 1%%%% /\\n'" % kib)

    def boot(self, url=HOOK, script=None):
        self.write("opt/dockhand_secrets/admin_password", "correct horse battery")
        self.write("opt/dockhand_secrets/notification_url", url)
        script = script or first_boot_script()
        for old, new in (("/opt/", self.dir + "/opt/"),
                         ("127.0.0.1:3000", "127.0.0.1:%d" % self.port)):
            self.assertIn(old, script)
            script = script.replace(old, new)
        self.write("initial-startup.sh", script)
        self.write("docker.log", "")        # this boot's calls only
        env = dict(os.environ, PATH=os.path.join(self.dir, "bin") + os.pathsep + os.environ["PATH"],
                   no_proxy="127.0.0.1")
        return subprocess.run(["bash", os.path.join(self.dir, "initial-startup.sh")],
                              env=env, capture_output=True, text=True, timeout=60)

    def assert_locked_and_published(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.fake.auth)
        self.assertEqual([u["username"] for u in self.fake.users], ["admin"])
        # Loopback first, then on the network.
        self.assertEqual(self.read("docker.log").split("\n")[:2],
                         ["DOCKHAND_BIND=127.0.0.1 compose up -d", "DOCKHAND_BIND= compose up -d"])
        self.assertEqual(self.read("opt/dockhand_secrets/notification_url"), "")

    def assert_alerts(self):
        self.assertEqual(self.fake.links,
                         [{"notificationId": 7, "enabled": True, "eventTypes": EVENTS}])
        self.assertEqual([c["config"]["urls"] for c in self.fake.channels], [[HOOK]])

    def test_fresh_run_with_url(self):
        result = self.boot()
        self.assert_locked_and_published(result)
        self.assert_alerts()
        self.assertEqual((self.fake.disk["mode"], self.fake.disk["thresholdGb"]), ("absolute", 20))
        self.assertEqual(self.fake.semver, {"enabled": True, "maxBump": "major",
                                            "matchFlavor": True, "includePrerelease": False})
        self.assertNotIn("not-a-real-token", result.stdout + result.stderr)
        self.assertNotIn("WARNING", result.stdout)

    def test_no_url(self):
        result = self.boot(url="")
        self.assert_locked_and_published(result)
        self.assertEqual((self.fake.channels, self.fake.links), ([], []))
        # Disk limit and version check don't depend on a channel.
        self.assertEqual(self.fake.disk["mode"], "absolute")
        self.assertTrue(self.fake.semver["enabled"])

    def test_rerun_after_success_changes_nothing(self):
        self.assert_locked_and_published(self.boot())
        del self.fake.calls[:]
        result = self.boot()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("skipping seeding", result.stdout)
        self.assertEqual({c.split()[0] for c in self.fake.calls}, {"GET"})

    def test_interrupted_between_channel_and_subscription(self):
        # The script dies where the subscription would be sent.
        broken = first_boot_script()
        line = '  reply=$(api GET "/environments/$ENV_ID/notifications") || return 1\n'
        self.assertIn(line, broken)
        result = self.boot(script=broken.replace(line, "  exit 9\n"))
        self.assertEqual(result.returncode, 9)
        self.assertEqual((len(self.fake.channels), self.fake.links, self.fake.auth), (1, [], False))
        self.assert_locked_and_published(self.boot())
        self.assert_alerts()

    def test_interrupted_after_subscription_updates_it(self):
        self.fake.fail["PUT /auth/settings"] = 500
        self.assertNotEqual(self.boot().returncode, 0)
        self.assertFalse(self.fake.auth)
        self.fake.links[0]["eventTypes"] = ["auto_update_success"]  # as an older script left it
        self.fake.fail.clear()
        del self.fake.calls[:]
        self.assert_locked_and_published(self.boot())
        self.assert_alerts()
        self.assertIn("PUT /environments/1/notifications/7", self.fake.calls)
        self.assertNotIn("POST /environments/1/notifications", self.fake.calls)
        self.assertNotIn("POST /notifications", self.fake.calls)

    def test_failed_optional_steps_do_not_stop_the_lock_down(self):
        for call in ("POST /environments/1/disk-warning", "GET /environments/1/disk-warning",
                     "POST /settings/semver", "GET /notifications", "POST /notifications",
                     "GET /environments/1/notifications", "POST /environments/1/notifications"):
            with self.subTest(call):
                self.setUp()
                self.fake.fail[call] = 500
                result = self.boot()
                self.assert_locked_and_published(result)
                self.assertIn("WARNING", result.stdout)
                if call == "POST /environments/1/notifications":
                    # The channel exists by now; what is missing is attaching it.
                    self.assertEqual(len(self.fake.channels), 1)
                    self.assertIn("environment's Notifications tab", result.stdout)
                # The other optional steps still ran.
                if "disk-warning" not in call:
                    self.assertEqual(self.fake.disk["mode"], "absolute")
                if "semver" not in call:
                    self.assertTrue(self.fake.semver["enabled"])
                if "notifications" not in call:
                    self.assert_alerts()

    def test_hung_optional_step_times_out(self):
        self.fake.hang.add("POST /environments/1/disk-warning")
        script = first_boot_script()
        self.assertIn("--max-time 120", script)
        result = self.boot(script=script.replace("--max-time 120", "--max-time 1"))
        self.assert_locked_and_published(result)
        self.assertIn("could not set the disk warning", result.stdout)
        self.assert_alerts()

    def test_url_with_a_space_reaches_the_channel_unchanged(self):
        url = "ntfys://ntfy.example.com/updates?title=My Alerts"
        self.assert_locked_and_published(self.boot(url=url))
        self.assertEqual([c["config"]["urls"] for c in self.fake.channels], [[url]])

    def test_failed_channel_list_creates_no_duplicate(self):
        self.fake.channels.append({"id": 7, "name": "Update results"})
        self.fake.fail["GET /notifications"] = 500
        self.assert_locked_and_published(self.boot())
        self.assertEqual(len(self.fake.channels), 1)

    def test_ignored_disk_limit_is_reported(self):
        self.fake.ignore_disk_limit = True
        result = self.boot()
        self.assert_locked_and_published(result)
        self.assertIn("could not set the disk warning", result.stdout)

    def test_required_step_failure_stays_on_loopback(self):
        self.fake.fail["POST /users"] = 500
        self.assertNotEqual(self.boot().returncode, 0)
        self.assertEqual(self.read("docker.log"), "DOCKHAND_BIND=127.0.0.1 compose up -d\n")

    def test_disk_limit_follows_the_disk(self):
        for size, limit in ((1, 1), (29, 20), (197, 137), (1968, 1377), (7452, 5216)):
            with self.subTest(size=size):
                self.setUp()
                self.disk_gib(size)
                self.assert_locked_and_published(self.boot())
                self.assertEqual(self.fake.disk["thresholdGb"], limit)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class CpuTypeTests(unittest.TestCase):
    """The VM's CPU type. Dockhand's image does not run on Proxmox's kvm64."""
    V2 = "cx16 lahf_lm popcnt sse4_1 sse4_2 ssse3"

    def check(self, flags):
        with tempfile.NamedTemporaryFile("w", suffix="cpuinfo") as f:
            f.write("processor\t: 0\nflags\t\t: fpu %s lm\n" % flags)
            f.flush()
            body = cut(r"^(function cpu_check\(\) \{\n.*?^\}\n)").replace("/proc/cpuinfo", f.name)
            return subprocess.run(
                ["bash", "-Eeuo", "pipefail", "-c",
                 'msg_error() { echo "$1"; }\n%s\ncpu_check; echo "[$CPU_TYPE]"' % body],
                capture_output=True, text=True, timeout=20)

    def test_same_type_as_the_web_interface(self):
        self.assertEqual(self.check(self.V2 + " aes").stdout, "[ -cpu x86-64-v2-AES]\n")

    def test_host_without_aes(self):
        self.assertEqual(self.check(self.V2 + " vaes").stdout, "[ -cpu x86-64-v2]\n")

    def test_too_old_a_host_stops_before_the_wizard(self):
        for flag in self.V2.split():
            run = self.check("aes " + self.V2.replace(flag, ""))
            self.assertEqual(run.returncode, 1, flag)
            self.assertIn("missing: %s" % flag, run.stdout)
        self.assertLess(SCRIPT.index("\ncpu_check\n"), SCRIPT.index("\nstart_script\n"))

    def test_the_vm_gets_it(self):
        self.assertRegex(SCRIPT, r"\nqm create \$VMID [^\n]*\$\{CPU_TYPE\} -cores")
        # Nothing may empty it again after the check.
        self.assertEqual(re.findall(r'CPU_TYPE=""', SCRIPT), ['CPU_TYPE=""'])


class NotificationUrlTests(unittest.TestCase):
    LIST = cut(r"^(NOTIFICATION_SCHEMES=[^\n]*)\n")
    FUNCTION = LIST + "\n" + cut(r"^(function normalize_notification_url\(\) \{.*?^\})\n")
    ASK = cut(r"^(function ask_notification_url\(\) \{.*?^\})\n")

    def convert(self, typed):
        """What the wizard stores for TYPED, or None when it asks again."""
        program = ('set -Eeuo pipefail\n%s\n'
                   'if normalize_notification_url "$1"; then printf "ok:%%s" "$NOTIFICATION_URL"; '
                   'else printf "no:%%s" "$NOTIFICATION_URL"; fi\n'
                   '[[ A == a ]] && printf " nocasematch left on"; true\n') % self.FUNCTION
        out = subprocess.run(["bash", "-c", program, "bash", typed], capture_output=True,
                             text=True, check=True).stdout
        if out.startswith("ok:"):
            return out[3:]
        self.assertEqual(out, "no:")
        return None

    def test_discord_webhook_urls_are_converted(self):
        want = "discord://1234/ab_C-9"
        for typed in (
                "https://discord.com/api/webhooks/1234/ab_C-9",
                "https://discordapp.com/api/webhooks/1234/ab_C-9",
                "https://ptb.discord.com/api/webhooks/1234/ab_C-9",
                "https://canary.discord.com/api/webhooks/1234/ab_C-9",
                "https://ptb.discordapp.com/api/webhooks/1234/ab_C-9",
                "http://discord.com/api/webhooks/1234/ab_C-9",
                "https://discord.com/api/webhooks/1234/ab_C-9/",
                "https://discord.com/api/webhooks/1234/ab_C-9?wait=true",
                "https://discord.com/api/webhooks/1234/ab_C-9/?wait=true",
                "https://discord.com/api/v10/webhooks/1234/ab_C-9",
                "HTTPS://Discord.com/API/webhooks/1234/ab_C-9",
                "  https://discord.com/api/webhooks/1234/ab_C-9  ",
                "discord://1234/ab_C-9",
                "discord://1234/ab_C-9/",
                "Discord://1234/ab_C-9"):
            with self.subTest(typed):
                self.assertEqual(self.convert(typed), want)

    def test_thread_id_is_kept(self):
        for typed in ("https://discord.com/api/webhooks/1234/t?thread_id=55",
                      "https://discord.com/api/webhooks/1234/t?wait=true&thread_id=55"):
            with self.subTest(typed):
                self.assertEqual(self.convert(typed), "discord://1234/t?thread_id=55")
        self.assertEqual(self.convert("discords://1234/t?thread_id=55"), "discords://1234/t?thread_id=55")

    def test_other_apprise_urls_are_untouched(self):
        for typed in ("ntfys://ntfy.example.com/updates", "ntfy://ntfy.example.com/Updates/",
                      "tgram://123:ABC/456", "json://user:p%40ss@192.168.100.5:8080/a?b=c&d=e",
                      "pover://user@token", "slack://a/b/c", "ntfys://host/topic?title=My Alerts",
                      "json://192.168.100.5/a b"):
            with self.subTest(typed):
                self.assertEqual(self.convert(typed), typed)

    def test_scheme_list_matches_dockhand(self):
        self.assertEqual(self.LIST.split('"')[1].split(), SCHEMES)

    def test_every_scheme_is_accepted_and_lowercased(self):
        for scheme in SCHEMES:
            # A shape that also passes the Discord check; the rest keeps its case.
            rest = "://1234/AbC"
            for typed in (scheme, scheme.upper(), scheme.capitalize()):
                with self.subTest(typed):
                    self.assertEqual(self.convert(typed + rest), scheme + rest)

    def test_empty_means_none(self):
        self.assertEqual(self.convert(""), "")
        self.assertEqual(self.convert("   "), "")

    def test_values_dockhand_cannot_send_to(self):
        for typed in (
                "https://ntfy.example.com/updates", "http://192.168.100.5/hook",
                "https://discord.com/channels/1/2", "https://discord.com/api/webhooks/1234",
                "https://discord.com/api/webhooks/1234/abc/slack",
                "https://discord.com.example.com/api/webhooks/1234/abc",
                "https://example.com/https://discord.com/api/webhooks/1234/abc",
                "discord://1234", "discord://name@1234/abc", "discord.com/api/webhooks/1234/abc",
                "1234/abc", "ntfys://", "mailto://a:b@example.com", "MAILTO://a:b@example.com",
                "tgrams://123/456", "workflow://host/a/b", "my url://x",
                "discord discords://1234/abc", "://host/topic", "ntfys:/host/topic"):
            with self.subTest(typed):
                self.assertIsNone(self.convert(typed))

    def ask(self, answers, box_status):
        """Run the prompt with a stand-in whiptail that types ANSWERS in turn and
        leaves the message box with BOX_STATUS (255 is Esc)."""
        program = ("set -Eeuo pipefail\n"
                   "trap 'echo \"ERR trap: $BASH_COMMAND\"; exit 91' ERR\n"
                   "INFO= BOLD= DGN= CL=\n"
                   "exit-script() { exit 92; }\n"
                   "whiptail() {\n"
                   '  if [[ " $* " == *" --msgbox "* ]]; then printf "box\\n" >>"$LOG"; return %d; fi\n'
                   '  local n; n=$(grep -c prompt "$LOG" || true); printf "prompt\\n" >>"$LOG"\n'
                   '  printf "%%s" "${ANSWERS[$n]}" >&2\n'
                   "}\n"
                   'ANSWERS=("$@")\n%s\n%s\n'
                   'ask_notification_url\nprintf "url:%%s\\n" "$NOTIFICATION_URL"\n'
                   % (box_status, self.FUNCTION, self.ASK))
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "log")
            open(log, "w").close()
            done = subprocess.run(["bash", "-c", program, "bash"] + answers, capture_output=True,
                                  text=True, timeout=30, env=dict(os.environ, LOG=log))
            with open(log) as f:
                return done, f.read().split()

    def test_refused_url_is_asked_again(self):
        for how, status in (("Enter", 0), ("Esc", 255)):
            with self.subTest(how):
                done, seen = self.ask(["https://example.com/hook", "NTFYS://host/t"], status)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("url:ntfys://host/t\n", done.stdout)
                self.assertEqual(seen, ["prompt", "box", "prompt"])


if __name__ == "__main__":
    unittest.main()
