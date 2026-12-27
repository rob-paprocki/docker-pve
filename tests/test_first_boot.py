"""Tests of docker-stack-vm.sh without Proxmox, Docker or Dockhand.

The first-boot script is cut out of its heredoc and run with bash against a fake
Dockhand API, with `docker`, `systemctl` and `df` replaced by stubs. The wizard's
notification URL function is cut out and run the same way, and so is the script
that adopts new stacks.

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
PASSWORD = "correct horse battery"


def cut(pattern):
    found = re.search(pattern, SCRIPT, re.M | re.S)
    assert found, "not found in docker-stack-vm.sh: %s" % pattern
    return found.group(1)


def first_boot_script():
    return cut(r"""^cat <<'EOF' >"\$TEMP_DIR/initial-startup\.sh"\n(.*?)^EOF\n""")


def adopt_script():
    return cut(r"""^cat <<'EOF' >"\$TEMP_DIR/dockhand-adopt"\n(.*?)^EOF\n""")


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
        self.session = False            # whether the login's cookie is valid
        self.tokens = []
        self.stacks = {}                # what Dockhand lists: name -> compose file
        self.offered = []               # what a scan finds: (name, compose file)

    def handle(self, method, path, body, headers):
        self.calls.append("%s %s" % (method, path))
        by_cookie = self.session and "dockhand_session=s1" in (headers.get("Cookie") or "")
        bearer = (headers.get("Authorization") or "").replace("Bearer ", "", 1)
        if self.auth and path != "/auth/login" and not by_cookie and bearer not in self.tokens:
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
            return 200, {"discovered": [{"name": n, "composePath": f} for n, f in self.offered
                                        if f not in self.stacks.values()]}
        if path == "/stacks/sources?env=1":
            return 200, {n: {"sourceType": "internal" if f else "git", "composePath": f}
                         for n, f in self.stacks.items()}
        if path == "/stacks/adopt":
            if body["environmentId"] != 1:
                return 400, {"error": "Environment ID is required"}
            for stack in body["stacks"]:
                self.stacks[stack["name"]] = stack["composePath"]
            return 200, {"adopted": [stack["name"] for stack in body["stacks"]], "failed": []}
        if path == "/auth/login":
            if not self.auth:
                return 400, {"error": "Authentication is not enabled"}
            self.session = body == {"username": "admin", "password": PASSWORD}
            return (200, {"success": True}) if self.session else (401, {"error": "Invalid"})
        if path == "/auth/logout":
            self.session = False
            return 200, {"success": True}
        if path == "/auth/tokens":
            if not by_cookie or body["password"] != PASSWORD:
                return 403, {"error": "Invalid password"}
            self.tokens.append("dh_made-up-%d" % (len(self.tokens) + 1))
            return 201, {"id": 1, "token": self.tokens[-1]}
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
                status, reply = fake.handle(self.command, path, json.loads(raw) if raw else None,
                                            self.headers)
            data = json.dumps(reply).encode()
            self.send_response(status)
            if path == "/auth/login" and status == 200:
                self.send_header("Set-Cookie", "dockhand_session=s1; Path=/; HttpOnly")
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
        self.write("opt/dockhand/firstboot.env", "VM_HOSTNAME=docker\nTIMEZONE=Etc/UTC\nAUTO_ADOPT=yes\n")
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
        self.write("opt/dockhand_secrets/admin_password", PASSWORD)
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

    def assert_adoption(self, on):
        self.assertEqual("enable --now dockhand-adopt.service" in self.read("systemctl.log"), on)
        self.assertEqual(os.listdir(os.path.join(self.dir, "opt/dockhand_secrets")),
                         ["api_token"] if on else [])

    def test_adoption_gets_a_token_and_starts(self):
        result = self.boot()
        self.assert_locked_and_published(result)
        self.assertNotIn("WARNING", result.stdout)
        self.assert_adoption(True)
        self.assertEqual(self.read("opt/dockhand_secrets/api_token"), "dh_made-up-1\n")
        mode = os.stat(os.path.join(self.dir, "opt/dockhand_secrets/api_token")).st_mode
        self.assertEqual(mode & 0o777, 0o600)
        self.assertFalse(self.fake.session, "still logged in")

    def test_adoption_not_chosen(self):
        self.write("opt/dockhand/firstboot.env",
                   "VM_HOSTNAME=docker\nTIMEZONE=Etc/UTC\nAUTO_ADOPT=no\n")
        self.assert_locked_and_published(self.boot())
        self.assert_adoption(False)
        self.assertEqual(self.fake.tokens, [])

    def test_second_run_keeps_the_token(self):
        self.boot()
        self.assert_locked_and_published(self.boot())
        self.assert_adoption(True)
        self.assertEqual(len(self.fake.tokens), 1)

    def test_interrupted_before_the_token(self):
        self.fake.auth = True
        self.fake.users = [{"username": "admin"}]
        self.assert_locked_and_published(self.boot())
        self.assert_adoption(True)

    def test_adoption_problems_do_not_stop_the_lock_down(self):
        for call in ("POST /auth/login", "POST /auth/tokens"):
            with self.subTest(call=call):
                self.fake.fail = {call: 500}
                result = self.boot()
                self.assert_locked_and_published(result)
                self.assertIn("WARNING: could not create an API token", result.stdout)
                self.assert_adoption(False)

    def test_service_that_does_not_start(self):
        self.stub("systemctl", '[ "$1" != enable ]')
        result = self.boot()
        self.assert_locked_and_published(result)
        self.assertIn("WARNING: could not start dockhand-adopt.service", result.stdout)

    def test_no_secret_on_a_command_line(self):
        for name in ("curl", "python3"):
            self.stub(name, 'printf "%%s\\n" "$*" >>"%s/argv.log"; exec %s "$@"'
                      % (self.dir, shutil.which(name)))
        self.boot()
        self.assertIn("/auth/tokens", self.read("argv.log"))
        for secret in (PASSWORD, self.fake.tokens[0], HOOK):
            self.assertNotIn(secret, self.read("argv.log"))

    def test_disk_limit_follows_the_disk(self):
        for size, limit in ((1, 1), (29, 20), (197, 137), (1968, 1377), (7452, 5216)):
            with self.subTest(size=size):
                self.setUp()
                self.disk_gib(size)
                self.assert_locked_and_published(self.boot())
                self.assertEqual(self.fake.disk["thresholdGb"], limit)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class AdoptTests(unittest.TestCase):
    """dockhand-adopt, one look at a time."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.fake = Dockhand()
        self.fake.auth, self.fake.tokens = True, ["dh_made-up"]
        self.fake.environments = [{"id": 1, "connectionType": "socket"}]
        server = serve(self.fake)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.said = []
        self.job = {"__name__": "dockhand_adopt"}
        exec(compile(adopt_script(), "dockhand-adopt", "exec"), self.job)
        self.job.update(API="http://127.0.0.1:%d/api" % server.server_address[1], SETTLE=0,
                        STACKS=self.path("stacks"), TOKEN=self.path("token"),
                        STATE=self.path("handled.json"), log=self.said.append)
        os.mkdir(self.path("stacks"))
        self.file("token", "dh_made-up\n")

    def path(self, name):
        return os.path.join(self.dir, name)

    def file(self, name, text="services:\n  app:\n    image: x\n"):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "w") as f:
            f.write(text)
        return self.path(name)

    def stack(self, folder, name=None, file="compose.yaml"):
        path = self.file("stacks/%s/%s" % (folder, file))
        self.fake.offered.append((name or folder, path))
        return path

    def look(self):
        """One look; returns the calls it made."""
        self.fake.calls = []
        self.job["look"]()
        return self.fake.calls

    def problem(self):
        with self.assertRaises(self.job["Problem"]) as caught:
            self.look()
        return str(caught.exception)

    def test_new_stack_is_adopted_once(self):
        path = self.stack("torrent", name="torrent-stack")
        self.assertIn("POST /stacks/adopt", self.look())
        self.assertEqual(self.fake.stacks, {"torrent-stack": path})
        self.assertEqual(self.said, ["Adopted torrent-stack (%s)." % path])
        self.assertEqual(self.look(), [], "asks Dockhand although nothing is new")

    def test_every_compose_file_name(self):
        for n, file in enumerate(self.job["NAMES"]):
            self.stack("s%d" % n, file=file)
        self.look()
        self.assertEqual(len(self.fake.stacks), 4)

    def test_only_folders_directly_in_the_stacks_folder(self):
        self.stack("group/nested")
        self.stack(".hidden")
        self.stack("app", file="example.yml")
        self.fake.offered.append(("stray", self.file("stacks/compose.yaml")))
        os.symlink(self.path("stacks/group/nested"), self.path("stacks/link"))
        self.assertEqual(self.look(), [])

    def test_unfinished_file_waits(self):
        self.stack("app")
        self.job["SETTLE"] = 60
        self.assertEqual(self.look(), [])
        self.job["SETTLE"] = 0
        self.file("stacks/app/compose.yaml", "name: app\n")
        self.assertEqual(self.look(), [])
        self.file("stacks/app/compose.yaml", "name: app\nservices:\n")
        self.look()
        self.assertEqual(list(self.fake.stacks), ["app"])

    def test_clock_set_back(self):
        path = self.stack("app")
        now = os.stat(path).st_ctime
        self.job["SETTLE"] = 10
        for clock, expected in ((now + 5, False), (now + 11, True), (now - 3600, True)):
            self.job["time"] = type("Clock", (), {"time": staticmethod(lambda c=clock: c)})
            self.assertEqual(self.job["ready"](path), expected)

    def test_stack_removed_from_dockhand_stays_removed(self):
        self.stack("app")
        self.look()
        self.fake.stacks.clear()
        self.assertEqual(self.look(), [])
        # A folder that was deleted and made again counts as new.
        shutil.rmtree(self.path("stacks/app"))
        self.look()
        self.file("stacks/app/compose.yaml")
        self.look()
        self.assertEqual(list(self.fake.stacks), ["app"])

    def test_stack_dockhand_already_lists(self):
        self.fake.stacks["renamed"] = self.stack("app")
        self.assertNotIn("POST /stacks/adopt", self.look())
        self.assertEqual((self.said, self.look()), ([], []))

    def test_git_stack_that_is_still_deploying(self):
        """Listed without a path, and here the compose file has another name."""
        self.fake.stacks["from-git"] = None
        self.stack("from-git", name="app")
        self.assertNotIn("POST /stacks/adopt", self.look())
        self.assertEqual(self.said, [])
        self.assertEqual(self.look(), [])

    def test_name_that_is_taken(self):
        """Dockhand would list the copy as app-1."""
        self.fake.stacks["app"] = "/elsewhere/compose.yaml"
        self.stack("app-copy", name="app")
        self.assertNotIn("POST /stacks/adopt", self.look())
        self.assertIn("already has a stack called app", self.said[0])
        self.assertEqual(self.look(), [])

    def test_two_new_folders_with_one_name(self):
        self.stack("a", name="app")
        self.stack("b", name="app")
        self.look()
        self.assertEqual(self.fake.stacks, {"app": self.path("stacks/a/compose.yaml")})

    def test_stack_dockhand_does_not_offer(self):
        self.file("stacks/app/compose.yaml")
        self.assertNotIn("POST /stacks/adopt", self.look())
        self.assertIn("doesn't offer", self.said[0])
        self.assertEqual(self.look(), [])

    def test_refused_token_is_tried_again(self):
        self.stack("app")
        self.fake.tokens = ["another"]
        self.assertIn("refuses the API token", self.problem())
        self.file("token", "another\n")
        self.look()
        self.assertEqual(list(self.fake.stacks), ["app"])

    def test_dockhand_down_or_changed(self):
        self.stack("app")
        for path, status in (("GET /environments", 502), ("POST /stacks/adopt", 500)):
            self.fake.fail = {path: status}
            self.assertIn("HTTP %d" % status, self.problem())
        self.fake.fail = {"POST /stacks/scan": 200}
        self.assertIn("form this script doesn't know", self.problem())
        self.fake.fail = {}
        api, self.job["API"] = self.job["API"], "http://127.0.0.1:9/api"
        self.assertIn("No usable answer", self.problem())
        os.rename(self.path("token"), self.path("away"))
        self.assertIn("Can't read the API token", self.problem())
        os.rename(self.path("away"), self.path("token"))
        self.job["API"] = api
        self.look()
        self.assertEqual(list(self.fake.stacks), ["app"])

    def test_problem_keeps_what_was_done(self):
        self.stack("a")
        self.stack("b")
        real = self.job["api"]

        def failing(method, path, body=None):
            if path == "/stacks/adopt" and body["stacks"][0]["name"] == "b":
                raise self.job["Problem"]("down")
            return real(method, path, body)
        self.job["api"] = failing
        self.problem()
        with open(self.path("handled.json")) as f:
            self.assertEqual(json.load(f), [self.path("stacks/a/compose.yaml")])

    def test_a_problem_is_logged_once(self):
        self.stack("app")
        self.fake.fail = {"GET /environments": 502}
        naps = []

        def sleep(seconds):
            naps.append(seconds)
            if len(naps) == 3:
                self.fake.fail = {}
            if len(naps) == 5:
                raise KeyboardInterrupt
        self.job["time"] = type("Clock", (), {"time": staticmethod(time.time),
                                              "sleep": staticmethod(sleep)})
        with self.assertRaises(KeyboardInterrupt):
            self.job["main"]()
        self.assertEqual(naps, [60, 60, 60, 10, 10])
        self.assertEqual([line.split(" ")[0] for line in self.said],
                         ["Dockhand", "Adopted", "Dockhand"])

    def test_paths_match_first_boot_and_the_unit(self):
        script = adopt_script()
        self.assertIn('\nTOKEN = "/opt/dockhand_secrets/api_token"\n', script)
        self.assertIn("\nSECRETS=/opt/dockhand_secrets\n", first_boot_script())
        self.assertIn("\nAPI_TOKEN=$SECRETS/api_token\n", first_boot_script())
        self.assertIn('\nSTATE = "/var/lib/dockhand-adopt/', script)
        unit = cut(r"""^cat <<'EOF' >"\$TEMP_DIR/dockhand-adopt\.service"\n(.*?)^EOF\n""")
        self.assertIn("\nStateDirectory=dockhand-adopt\n", unit)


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
