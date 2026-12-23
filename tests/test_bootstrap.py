"""Runtime qualification uses real Nix behind the verified Git entrypoint."""

import fcntl
import hashlib
import json
import os
import pty
import re
import select
import shutil
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import time
import unittest
import urllib.request
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
NIX = shutil.which("nix")
sys.path.insert(0, str(SOURCE / "scripts"))
import storage
from test_storage import TERMINAL_BODY, exercise_job_control


def run_captured(command, *, env, cwd=None, timeout=180):
    """Keep native startup output visible when a bounded qualification times out."""
    try:
        return subprocess.run(
            command,
            check=False,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        # TimeoutExpired can retain bytes even with text=True.
        for name, output in (("stdout", error.stdout), ("stderr", error.stderr)):
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            if output:
                error.add_note(f"Captured {name} before timeout:\n{output}")
        raise


@unittest.skipUnless(NIX, "real Nix is required; no host-language bootstrap fallback")
class BootstrapTests(unittest.TestCase):
    def test_effective_bootstrap_tls_store_excludes_compromised_roots(self):
        from test_trust_stores import BLOCKED

        self.use_real_runtime()
        program = (
            "import hashlib,os,ssl; "
            "roots={hashlib.sha256(c).hexdigest() for c in ssl.create_default_context().get_ca_certs(binary_form=True)}; "
            f"assert len(roots)>100 and not roots.intersection({sorted(BLOCKED)!r}); "
            "assert os.environ['SSL_CERT_FILE']==os.environ['NIX_SSL_CERT_FILE']==os.environ['CURL_CA_BUNDLE']==os.environ['GIT_SSL_CAINFO']; "
            "print('verified TLS trust')"
        )
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
            '[profiles.host]\nruntime_profile="bootstrap"\n[tasks.check]\ncommands='
            + json.dumps([["python3", "-c", program]])
            + "\n"
        )
        modes = ["host-nix"]
        if os.environ.get("CHAINMAN_TEST_CONTAINER") in {"docker", "podman"}:
            modes.append("container-nix")
        for mode in modes:
            with self.subTest(mode=mode):
                result = self.run_bootstrap(
                    "run", "check", env=dict(self.env, CHAINMAN_MODE=mode), timeout=300
                )
                self.assertEqual(result.stdout.strip(), "verified TLS trust")

    @classmethod
    def setUpClass(cls):
        cls.shared = tempfile.TemporaryDirectory(prefix="chainman bootstrap assets ")
        cls.addClassCleanup(cls.shared.cleanup)
        cls.test_volume = os.environ.get("CHAINMAN_TEST_NIX_VOLUME") or (
            "chainman-bootstrap-test-"
            + hashlib.sha256(cls.shared.name.encode()).hexdigest()[:16]
        )
        cls.test_engine = os.environ.get("CHAINMAN_TEST_CONTAINER")
        if cls.test_engine in ("docker", "podman") and not os.environ.get(
            "CHAINMAN_TEST_NIX_VOLUME"
        ):
            cls.addClassCleanup(cls.cleanup_store)
        cls.tree = Path(cls.shared.name).resolve() / "runtime"
        (cls.tree / "scripts").mkdir(parents=True)
        for name in ("toolchain.py", "adapter_data.py", "storage.py", "isolated.py"):
            shutil.copy2(SOURCE / "scripts" / name, cls.tree / "scripts" / name)
        shutil.copytree(SOURCE / "nix", cls.tree / "nix")
        (cls.tree / "scripts/chainman.py").write_text(
            "import json, os, pathlib, shutil, socket, subprocess, sys, tempfile, time\n"
            "root = pathlib.Path(sys.argv[2])\n"
            "record = dict(argv=sys.argv[1:], runtime=os.environ['CHAINMAN_RUNTIME'], "
            "root=os.environ['CHAINMAN_ROOT'], cwd=os.getcwd(), "
            "forward=os.environ.get('CHAINMAN_TEST_VALUE'), "
            "demo=os.environ.get('DEMO_TEST_VALUE'), container=os.environ.get('TOOLCHAIN_CONTAINER'))\n"
            "record.update(nix=shutil.which('nix'), uid=os.getuid(), nix_config=os.environ.get('NIX_CONFIG'), tmpdir=os.environ.get('TMPDIR'))\n"
            "record['nix_remote'] = os.environ.get('NIX_REMOTE')\n"
            "if record['container'] == '1': record['nix_store'] = subprocess.check_output(['nix', '--extra-experimental-features', 'nix-command', 'config', 'show', 'store'], text=True).strip()\n"
            "if '--deduplicate-source' in sys.argv:\n"
            " paths = []\n"
            " for name in ('first', 'second'):\n"
            "  source = root / ('dedup-' + name); source.mkdir()\n"
            "  (source / 'shared').write_text('shared payload ' + str(root))\n"
            "  (source / 'different').write_text(name)\n"
            # These isolated imports outlive their CLI temporary roots. Disable
            # pressure GC per import so the second cannot collect the first;
            # the separate daemon-default assertions still verify its GC policy.
            "  output = subprocess.check_output(['nix', '--extra-experimental-features', 'nix-command', '--option', 'min-free', '0', 'store', 'add-path', '--name', 'source', str(source)], text=True).strip()\n"
            "  paths.append(pathlib.Path(output))\n"
            " assert paths[0] != paths[1], paths\n"
            " assert (paths[0] / 'shared').read_bytes() == (paths[1] / 'shared').read_bytes()\n"
            " first, second = [(path / 'shared').stat() for path in paths]\n"
            " assert (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino), (first, second)\n"
            " assert first.st_nlink >= 3, first\n"
            " record['source_deduplicated'] = True\n"
            "record.update(active_profile=os.environ.get('CHAINMAN_ACTIVE_PROFILE'), active_fingerprint=os.environ.get('CHAINMAN_ACTIVE_FINGERPRINT'))\n"
            "record.update(release_fingerprint=os.environ.get('CHAINMAN_RELEASE_SIGNER_FINGERPRINT'))\n"
            "if pathlib.Path('/proc/self/status').exists(): record['cap_eff'] = next(line.split()[1] for line in pathlib.Path('/proc/self/status').read_text().splitlines() if line.startswith('CapEff:'))\n"
            "if pathlib.Path('/proc/self/status').exists(): record['no_new_privs'] = next(line.split()[1] for line in pathlib.Path('/proc/self/status').read_text().splitlines() if line.startswith('NoNewPrivs:'))\n"
            "if (root / '.git').exists(): record['git_root'] = subprocess.check_output(['git', 'rev-parse', '--show-toplevel'], text=True).strip()\n"
            "if os.environ.get('DEMO_TEST_ADMIN'):\n"
            " record['parent_admin_visible'] = pathlib.Path(os.environ['DEMO_TEST_ADMIN']).exists()\n"
            " record['git_name'] = subprocess.run(['git', 'config', '--get', 'user.name'], text=True, capture_output=True).stdout.strip()\n"
            "if os.environ.get('DEMO_TEST_FD'): os.fstat(int(os.environ['DEMO_TEST_FD']))\n"
            "if '--home-purity' in sys.argv:\n"
            " assert os.environ.get('TOOLCHAIN_CONTAINER') == '1'\n"
            " assert not pathlib.Path('/homeless-shelter').exists()\n"
            " try: pathlib.Path('/homeless-shelter').mkdir()\n"
            " except PermissionError: record['nix_home_blocked'] = True\n"
            " else:\n"
            "  pathlib.Path('/homeless-shelter').rmdir()\n"
            "  raise AssertionError('Nix build HOME could be created')\n"
            " record['root_mode'] = pathlib.Path('/').stat().st_mode & 0o7777\n"
            " record['root_writable'] = os.access('/', os.W_OK)\n"
            " record['tmp_mode'] = pathlib.Path('/tmp').stat().st_mode & 0o7777\n"
            " for label, directory in [('project', root), ('home', pathlib.Path.home()), ('tmp', pathlib.Path('/tmp')), ('nix', pathlib.Path('/nix/var')), ('downloads', pathlib.Path(os.environ['TOOLCHAIN_DOWNLOAD_CACHE']))]:\n"
            "  with tempfile.TemporaryFile(dir=directory) as handle:\n"
            "   handle.write(b'owned neutral fixture'); handle.flush()\n"
            "  record[label + '_writable'] = True\n"
            "if '--inspect-sdk' in sys.argv:\n"
            " sdk = pathlib.Path(os.environ['DEMO_SDK_FILE'])\n"
            " record['sdk_data'] = sdk.read_text()\n"
            " try: sdk.write_text('unexpected mutation')\n"
            " except OSError as error: record['sdk_readonly'] = error.errno == 30\n"
            " else: record['sdk_readonly'] = False\n"
            "if os.environ.get('DEMO_TEST_CACHE'):\n"
            " cache = pathlib.Path(os.environ['TOOLCHAIN_DOWNLOAD_CACHE']) / os.environ['DEMO_TEST_CACHE']\n"
            " record['cache_hits'] = int(cache.read_text()) + 1 if cache.exists() else 1\n"
            " cache.write_text(str(record['cache_hits']))\n"
            " (pathlib.Path.home() / 'home-marker').write_text('persistent')\n"
            "if '--hold-profile' in sys.argv:\n"
            " held = tempfile.TemporaryDirectory(prefix='chainman-held-profile-')\n"
            " profile = str(pathlib.Path(held.name).resolve() / 'profile')\n"
            " expression = 'derivation { name = \"chainman-held-profile\"; system = builtins.currentSystem; builder = ' + json.dumps(str(pathlib.Path(shutil.which('bash')).resolve())) + '; args = [ \"-c\" \"echo held > $out\" ]; identity = ' + json.dumps(str(root)) + '; }'\n"
            " output = subprocess.check_output(['nix', '--extra-experimental-features', 'nix-command', 'build', '--impure', '--expr', expression, '--out-link', profile, '--print-out-paths'], text=True).strip()\n"
            " (root / 'held.json').write_text(json.dumps(dict(profile=profile, output=output)))\n"
            "if '--check-held-profile' in sys.argv:\n"
            " held_record = json.loads((root / 'held.json').read_text())\n"
            " roots = subprocess.check_output(['nix-store', '--query', '--roots', held_record['output']], text=True)\n"
            " assert held_record['profile'] in roots, roots\n"
            " deletion = subprocess.run(['nix-store', '--delete', held_record['output']], capture_output=True, text=True)\n"
            " assert deletion.returncode != 0, deletion.stdout + deletion.stderr\n"
            " assert pathlib.Path(held_record['output']).read_text() == 'held\\n'\n"
            " record['held_profile_protected'] = True\n"
            "if '--hold-managed-root' in sys.argv:\n"
            " import toolchain\n"
            " with toolchain.nix_temporary_directory('chainman-test-') as managed:\n"
            "  (root / 'managed-root').write_text(managed)\n"
            "  deadline = time.monotonic() + 120\n"
            "  while not (root / 'release-managed-root').exists() and time.monotonic() < deadline: time.sleep(0.1)\n"
            "if '--check-managed-root' in sys.argv:\n"
            " import toolchain\n"
            " with toolchain.nix_temporary_directory('chainman-test-'):\n"
            "  assert pathlib.Path((root / 'managed-root').read_text()).is_dir()\n"
            " record['managed_root_protected'] = True\n"
            "(root / ('record-' + str(os.getpid()) + '.json')).write_text(json.dumps(record))\n"
            "if '--hold-profile' in sys.argv:\n"
            " deadline = time.monotonic() + 120\n"
            " while not (root / 'release-profile').exists() and time.monotonic() < deadline: time.sleep(0.1)\n"
            " held.cleanup()\n"
            "if '--wait' in sys.argv: time.sleep(60)\n"
            f"if '--terminal-job' in sys.argv: exec({TERMINAL_BODY!r})\n"
            "if '--resolve-service' in sys.argv: print(socket.gethostbyname(os.environ['DEMO_SERVICE_ALIAS']))\n"
        )
        shutil.copytree(SOURCE / "bootstrap", cls.tree / "bootstrap")
        (cls.tree / "VERSION").write_text("0.1.0\n")

    @classmethod
    def cleanup_store(cls):
        """The suite owns these exact volumes, never the developer's warm store."""

        def engine(*arguments):
            return subprocess.check_output(
                [cls.test_engine, *arguments], text=True, timeout=60
            ).strip()

        clients = engine(
            "ps",
            "--all",
            "--filter",
            f"volume={cls.test_volume}",
            "--format",
            "{{.ID}}",
        ).split()
        if clients:
            engine("rm", "--force", "--volumes", *clients)
        volumes = set(engine("volume", "ls", "--format", "{{.Name}}").splitlines())
        for volume in (cls.test_volume, cls.test_volume + "-downloads"):
            if volume in volumes:
                engine("volume", "rm", volume)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="chainman consumer fixture "
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        (self.root / "scripts").mkdir()
        self.launcher = self.root / "scripts/chainman.sh"
        self.launcher.write_text(
            '#!/bin/sh\nset -eu\nroot=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)\nexec just --justfile "$root/justfile" chainman "$@"\n'
        )
        self.launcher.chmod(0o755)
        shutil.copy2(SOURCE / "bootstrap/chainman.just", self.root / "justfile")
        self.repositories = {}
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("CHAINMAN_", "TOOLCHAIN_", "GIT_CONFIG_"))
        }
        self.env.update(
            CHAINMAN_MODE="host-nix",
            CHAINMAN_SETUP="auto",
            CHAINMAN_NIX_BIN=NIX,
            XDG_CACHE_HOME=str(Path(self.shared.name).resolve() / "cache"),
            CHAINMAN_NIX_VOLUME=self.test_volume,
        )
        self.pin_runtime(self.tree)

    def write_lock(self):
        (self.root / "chainman.lock").write_text(self.lock + "\n")

    def run_bootstrap(self, *args, check=True, env=None, timeout=180):
        args = args or ("status",)
        self.prepare_cache(env or self.env)
        result = run_captured(
            [str(self.launcher), *args],
            cwd="/",
            env=env or self.env,
            timeout=timeout,
        )
        if check and result.returncode:
            self.fail(result.stdout + result.stderr)
        return result

    def verification_separator_environment(self):
        # Exercise raw bootstrap path spellings without changing their location.
        return dict(
            self.env,
            TMPDIR=str(Path(self.shared.name).resolve()) + "/",
            XDG_CACHE_HOME=self.env["XDG_CACHE_HOME"] + "/",
        )

    def records(self):
        return [
            json.loads(path.read_text()) for path in self.root.glob("record-*.json")
        ]

    def test_runtime_job_control_through_public_bootstrap(self):
        exercise_job_control(
            self, [str(self.launcher), "exec", "--terminal-job"], self.env, self.root
        )

    def test_runtime_job_control_through_native_task(self):
        self.use_real_runtime()
        for lifetime, cancel in (
            ("cleanup_children = true", False),
            ("timeout_seconds = 180", True),
        ):
            with self.subTest(lifetime=lifetime):
                (self.root / "chainman.toml").write_text(
                    'schema = 3\n[project]\ndefault_profile = "host"\n'
                    "[tasks.terminal]\n"
                    f"commands = {json.dumps([[sys.executable, '-c', TERMINAL_BODY]])}\n"
                    f"{lifetime}\nshutdown_seconds = 2\n"
                )
                exercise_job_control(
                    self,
                    [str(self.launcher), "run", "terminal"],
                    self.env,
                    self.root,
                    cancel=cancel,
                )

    def preserve_container_helpers(self, tools):
        # Rootless Podman invokes its installed UID, networking and OCI helpers
        # through PATH. Keep that engine installation usable without exposing
        # host language interpreters or Nix to the consumer bootstrap.
        if self.test_engine != "podman":
            return
        for name in (
            "newuidmap",
            "newgidmap",
            "slirp4netns",
            "pasta",
            "conmon",
            "crun",
            "runc",
            "fuse-overlayfs",
        ):
            executable = shutil.which(name) or shutil.which(name, path=os.defpath)
            if executable:
                (tools / name).symlink_to(executable)

    def authority_projection(self, *, container=False):
        self.use_real_runtime()
        subprocess.run(["git", "init", str(self.root)], check=True, capture_output=True)
        original = 'schema=3\n[project]\ndefault_profile="host"\n[tasks.probe]\ncommands=[["true"]]\n'
        (self.root / "chainman.toml").write_text(original)
        exported = tempfile.TemporaryDirectory(prefix="chainman entry authority ")
        self.addCleanup(exported.cleanup)
        authority = Path(exported.name).resolve()
        shutil.copytree(self.root / "real-runtime", authority / "source")
        (authority / "chainman.sh").write_text(
            "#!/bin/sh\nexport CHAINMAN_ENTRY_AUTHORITY="
            + shlex.quote(str(authority))
            + "\nexec "
            + shlex.quote(str(authority / "source/bootstrap/chainman.sh"))
            + ' "$@"\n'
        )
        (authority / "chainman.sh").chmod(0o755)
        shutil.copy2(self.root / "chainman.lock", authority / "chainman.lock")
        (authority / "authority-root").write_text(str(self.root) + "\n")
        (authority / "git-directories").write_text(".git\nnested input/.git\n")
        subprocess.run(
            ["git", "init", str(self.root / "nested input")],
            check=True,
            capture_output=True,
        )
        (authority / "chainman.toml").write_text(original)
        # Neither a replacement pin nor new host mount authority may influence
        # the next launch after a resolver has edited the writable candidate.
        (self.root / "chainman.lock").write_text('{"schema":999}')
        (self.root / "chainman.toml").write_text(
            original
            + '\n[container]\nmounts=[{source="/candidate-chosen-source",target="/original-write-access",read_only=false}]\n'
        )
        env = dict(
            self.env,
            CHAINMAN_PROJECT_ROOT=str(self.root),
            CHAINMAN_SOURCE_REVISION=self.lock,
        )
        if container:
            env.update(
                CHAINMAN_MODE="container-nix",
                CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            )
        result = run_captured(
            [str(authority / "chainman.sh"), "config", "show", "--json"],
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        cfg = json.loads(result.stdout)["configuration"]
        self.assertNotIn("container", cfg)
        self.assertEqual(cfg["tasks"]["probe"]["commands"], [["true"]])
        if container:
            probe = """import os, pathlib
for path in (pathlib.Path(os.environ['CHAINMAN_ENTRY_AUTHORITY']) / 'chainman.lock', pathlib.Path('.git/config'), pathlib.Path('nested input/.git/config')):
    try: path.write_text('must remain protected')
    except OSError: pass
    else: raise AssertionError(str(path) + ' was writable')
print('entry and Git authority are read-only')
"""
            checked = run_captured(
                [str(authority / "chainman.sh"), "exec", "--", "python3", "-c", probe],
                env=env,
            )
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn("entry and Git authority are read-only", checked.stdout)

    def test_candidate_entry_uses_frozen_runtime_and_configuration(self):
        self.authority_projection()

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"),
        "explicit real container qualification",
    )
    def test_container_candidate_entry_uses_frozen_runtime_and_configuration(self):
        self.authority_projection(container=True)

    def use_real_runtime(self):
        runtime = self.root / "real-runtime"
        inventory = subprocess.check_output(
            [
                "git",
                "-C",
                str(SOURCE),
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            text=True,
        ).splitlines()
        for name in inventory:
            if not (SOURCE / name).is_file():
                continue
            target = runtime / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SOURCE / name, target)
        self.pin_runtime(runtime)
        return runtime

    def pin_runtime(self, runtime, *, parent=None):
        repository = Path(tempfile.mkdtemp(prefix="fixture-git-", dir=self.shared.name))
        subprocess.run(["git", "init", "--bare", "-q", str(repository)], check=True)
        command = ["git", "--git-dir=" + str(repository), "--work-tree=" + str(runtime)]
        if parent is not None:
            # Transfer a real complete parent before committing this fixture's
            # tree; default update checks must not trust prepopulated caches.
            subprocess.run(
                [
                    *command,
                    "-c",
                    "gc.auto=0",
                    "fetch",
                    "--no-auto-maintenance",
                    "--no-write-fetch-head",
                    "--no-tags",
                    str(self.repositories[parent]),
                    parent,
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run([*command, "update-ref", "HEAD", parent], check=True)
        subprocess.run([*command, "add", "-A"], check=True)
        subprocess.run(
            [
                *command,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "-qm",
                "Runtime fixture",
            ],
            check=True,
        )
        self.lock = subprocess.check_output(
            [*command, "rev-parse", "HEAD"], text=True
        ).strip()
        self.repositories[self.lock] = repository
        self.write_lock()
        self.prepare_cache(self.env)

    def test_runtime_fixture_parent_is_available_to_fresh_ancestry_checks(self):
        from unittest.mock import patch

        import git_runtime

        parent = self.lock
        runtime = self.root / "descendant runtime"
        shutil.copytree(self.tree, runtime)
        (runtime / "rolling-marker").write_text("candidate runtime\n")
        self.pin_runtime(runtime, parent=parent)
        revision = self.lock
        # Only transport changes: both directions use the real isolated Git
        # fetch/fsck/merge-base path, independent of the fixture's warm cache.
        with patch.object(
            git_runtime, "REPOSITORY", self.repositories[revision].as_uri()
        ):
            self.assertEqual(git_runtime.update_revision(parent, revision), revision)
            self.assertEqual(git_runtime.update_revision(revision, parent), revision)

    def prepare_cache(self, env):
        if self.lock not in self.repositories:
            return
        cache = (
            Path(env["XDG_CACHE_HOME"])
            / "chainman/git/github.com-chainmandev-chainman"
            / (self.lock + ".git")
        )
        if not cache.exists():
            cache.parent.mkdir(parents=True, exist_ok=True)
            # Exercise Git object transfer, not local clone's filesystem-copy
            # shortcut. Each fixture needs an independent, complete cache.
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--bare",
                    "--no-local",
                    "-q",
                    str(self.repositories[self.lock]),
                    str(cache),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "git",
                    "--git-dir=" + str(cache),
                    "fsck",
                    "--full",
                    "--strict",
                    "--no-reflogs",
                    "--no-dangling",
                ],
                check=True,
            )

    def lifecycle_git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.root), *args], text=True, env=self.env
        ).removesuffix("\n")

    def update_lifecycle(self, *, reject=False, block=False):
        self.use_real_runtime()
        self.write_lock()
        self.launcher.chmod(0o755)
        # Reuse only the fixture's Nix/download cache between cases. Each test
        # owns its consumer and clears its transaction directory during cleanup.
        cache = Path(self.shared.name).resolve() / "lifecycle cache"
        self.env["XDG_CACHE_HOME"] = str(cache)
        self.update_cache = cache / "chainman/updates/v1"
        self.addCleanup(shutil.rmtree, self.update_cache, ignore_errors=True)
        (self.root / ".gitignore").write_text(".cache/\nreal-runtime/\n")
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="host"
[updates]
profile="host"
outputs=["dependency.lock"]
targets=["assets"]
verify_task="verify"
[[updates.steps]]
targets=["assets"]
commands=[["python3", "workflow.py", "resolve"]]
[tasks.verify]
commands=[["python3", "workflow.py", "verify"]]
[tasks.format-write]
commands=[["python3", "workflow.py", "format-write"]]
[tasks.format-check]
commands=[["python3", "workflow.py", "format-check"]]
[recipes]
format-write=["format-write"]
format-check=["format-check"]
""")
        (self.root / "dependency.lock").write_text("old\n")
        for name in ("selected.txt", "excluded.txt", "partial.txt"):
            (self.root / name).write_text("original\n")
        (self.root / "workflow.py").write_text(
            "import os, pathlib, subprocess, sys, time\n"
            "root = pathlib.Path.cwd()\n"
            # Every project command must execute in the isolated candidate.
            f"assert str(root) != {str(self.root)!r}\n"
            "action = sys.argv[1]\n"
            "transaction_root = pathlib.Path(os.environ['CHAINMAN_WORKSPACE_TRANSACTION_ROOT'])\n"
            "assert transaction_root.is_dir() and transaction_root.parent == root\n"
            "assert transaction_root.name == '.chainman-workspace-transactions'\n"
            "assert subprocess.check_output(['git', 'check-ignore', str(transaction_root)], text=True).strip() == str(transaction_root)\n"
            "assert subprocess.check_output(['git', 'config', '--get', 'gc.auto'], text=True).strip() == '0'\n"
            "assert subprocess.check_output(['git', 'config', '--get', 'maintenance.auto'], text=True).strip() == 'false'\n"
            "if action == 'resolve':\n"
            f"    (transaction_root / 'workspace-stage-probe').write_text({'rejected\n' if reject else 'accepted\n'!r})\n"
            "    os.replace(transaction_root / 'workspace-stage-probe', root / 'dependency.lock')\n"
            "elif action == 'verify':\n"
            "    assert sys.stdin.read() == ''\n"
            f"    if {block!r} and not (root / '.cache/continue').exists():\n"
            "        (root / '.cache/verifier.pid').write_text(str(os.getpid()))\n"
            "        time.sleep(120)\n"
            "    assert (root / 'dependency.lock').read_text() == 'accepted\\n', 'fixture verification rejected'\n"
            "elif action == 'format-write':\n"
            "    for name in ('selected.txt', 'excluded.txt', 'partial.txt'):\n"
            "        path = root / name\n"
            "        path.write_text(path.read_text().strip() + '\\n')\n"
            "elif action == 'format-check':\n"
            "    assert (root / 'selected.txt').read_text() == 'selected\\n'\n"
            "    assert (root / 'excluded.txt').read_text() == 'excluded  \\n'\n"
            "    assert (root / 'partial.txt').read_text() == 'unstaged  \\n'\n"
            "print('fixture phase: ' + action, file=sys.stderr)\n"
        )
        self.lifecycle_git("init", "-b", "main")
        self.lifecycle_git("config", "user.name", "Fixture")
        self.lifecycle_git("config", "user.email", "fixture@example.invalid")
        self.lifecycle_git("config", "commit.gpgsign", "false")
        self.lifecycle_git("config", "core.hooksPath", "/dev/null")
        self.lifecycle_git("add", ".")
        self.lifecycle_git("commit", "-m", "Initial fixture")
        return self.lifecycle_git("rev-parse", "HEAD")

    def container_update_transport(self):
        if self.test_engine not in {"docker", "podman"}:
            return
        self.env.update(
            CHAINMAN_MODE="container-nix", CHAINMAN_CONTAINER_ENGINE=self.test_engine
        )
        # Inspection uses the container's private Git cache. Publish fixture
        # objects only through a real bare repository inside its project mount.
        remote = self.root / "fixture.git"
        runtime = self.root / "real-runtime"
        resolver = runtime / "scripts/git_runtime.py"
        resolver.write_text(
            resolver.read_text().replace(
                'REPOSITORY = "https://github.com/chainmandev/chainman.git"',
                "REPOSITORY = " + json.dumps(remote.as_uri()),
            )
        )
        with (self.root / ".gitignore").open("a") as stream:
            stream.write("fixture.git/\n")
        self.pin_runtime(runtime)
        shutil.copytree(self.repositories[self.lock], remote)
        self.lifecycle_git("add", "chainman.lock", ".gitignore")
        self.lifecycle_git("commit", "-qm", "Declare mounted runtime fixture transport")

    def test_public_no_verify_skips_gate_and_reports_no_changes_truthfully(self):
        self.update_lifecycle(reject=True)
        self.container_update_transport()
        before = self.lifecycle_git("rev-parse", "HEAD")
        result = self.run_bootstrap(
            "deps-update", "--skip-chainman", "--keep-going", "--no-verify", timeout=600
        )
        record = json.loads(result.stdout)
        self.assertEqual(record["verification"], "skipped")
        self.assertEqual(record["commit"], self.lifecycle_git("rev-parse", "HEAD"))
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD^"), before)
        self.assertIn("fixture phase: resolve", result.stderr)
        self.assertNotIn("fixture verification rejected", result.stderr)
        self.assertIn("--no-verify", result.stderr)
        self.assertEqual((self.root / "dependency.lock").read_text(), "rejected\n")
        unchanged = self.run_bootstrap(
            "deps-update", "--skip-chainman", "--no-verify", timeout=600
        )
        self.assertEqual(json.loads(unchanged.stdout)["verification"], "no changes")
        self.assertEqual(list(self.update_cache.glob("candidate.*")), [])

    def test_public_no_verify_resumes_without_running_project_gate(self):
        self.update_lifecycle(reject=True)
        self.container_update_transport()
        rejected = self.run_bootstrap(
            "deps-update", "--skip-chainman", check=False, timeout=600
        )
        self.assertIn("fixture verification rejected", rejected.stderr)
        (candidate,) = self.update_cache.glob("candidate.*")
        result = self.run_bootstrap(
            "deps-update", f"resume={candidate}", "--no-verify", timeout=600
        )
        self.assertEqual(json.loads(result.stdout)["verification"], "skipped")
        self.assertNotIn("fixture verification rejected", result.stderr)
        self.assertNotIn("fixture phase: resolve", result.stderr)
        self.assertEqual((self.root / "dependency.lock").read_text(), "rejected\n")
        self.assertEqual(list(self.update_cache.glob("candidate.*")), [])

    def test_public_update_lifecycle_commits_and_cleans_up(self):
        before = self.update_lifecycle()
        result = self.run_bootstrap("deps-update", "--skip-chainman", "--json")
        accepted = json.loads(result.stdout)
        self.assertEqual(accepted["changed"], ["dependency.lock"])
        self.assertEqual(accepted["verification"], "passed")
        self.assertEqual(accepted["commit"], self.lifecycle_git("rev-parse", "HEAD"))
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD^"), before)
        self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")
        self.assertEqual((self.root / "dependency.lock").read_text(), "accepted\n")
        self.assertIn("fixture phase: resolve", result.stderr)
        self.assertIn("fixture phase: verify", result.stderr)
        self.assertEqual(list(self.update_cache.glob("candidate.*")), [])
        unchanged = json.loads(
            self.run_bootstrap("deps-update", "--skip-chainman", "--json").stdout
        )
        self.assertEqual(unchanged["verification"], "no changes")
        self.assertIsNone(unchanged["commit"])
        self.assertEqual(list(self.update_cache.glob("candidate.*")), [])

    def test_public_force_resumes_failed_dependency_verification(self):
        self.update_lifecycle(reject=True)
        self.container_update_transport()
        before = self.lifecycle_git("rev-parse", "HEAD")
        rejected = self.run_bootstrap(
            "deps-update", "--skip-chainman", check=False, timeout=600
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("fixture verification rejected", rejected.stderr)
        candidates = list(self.update_cache.glob("candidate.*"))
        self.assertEqual(len(candidates), 1)
        result = self.run_bootstrap(
            "deps-update", "--force", f"resume={candidates[0]}", timeout=600
        )
        record = json.loads(result.stdout)
        self.assertEqual(record["verification"], "forced")
        self.assertEqual(record["verification_exit_code"], 1)
        self.assertEqual(record["commit"], self.lifecycle_git("rev-parse", "HEAD"))
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD^"), before)
        self.assertEqual((self.root / "dependency.lock").read_text(), "rejected\n")
        self.assertIn("fixture verification rejected", result.stderr)
        self.assertNotIn("fixture phase: resolve", result.stderr)
        self.assertEqual(list(self.update_cache.glob("candidate.*")), [])

    def test_public_force_keeps_complete_failed_sweep_diagnostics(self):
        self.update_lifecycle(reject=True)
        self.container_update_transport()
        config = self.root / "chainman.toml"
        config.write_text(
            config.read_text().replace(
                'verify_task="verify"', 'verify_tasks=["verify","last"]'
            )
            + """
[tasks.last]
commands=[["python3","-c","print('last forced gate executed')"]]
"""
        )
        self.lifecycle_git("add", "chainman.toml")
        self.lifecycle_git("commit", "-qm", "Declare both verification gates")
        result = self.run_bootstrap(
            "deps-update", "--skip-chainman", "--keep-going", "--force", timeout=600
        )
        self.assertEqual(json.loads(result.stdout)["verification"], "forced")
        self.assertIn("last forced gate executed", result.stderr)
        self.assertEqual((self.root / "dependency.lock").read_text(), "rejected\n")
        reports = list(
            (self.update_cache.parent.parent / "verification").glob(
                "verification-*/report.json"
            )
        )
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text())
        self.assertEqual(
            [gate["status"] for gate in report["gates"]], ["failed", "passed"]
        )

    def test_public_keep_going_candidate_collects_failures_without_adoption(self):
        self.update_lifecycle()
        config = self.root / "chainman.toml"
        config.write_text(
            config.read_text().replace(
                'verify_task="verify"', 'verify_tasks=["verify", "reject", "last"]'
            )
            + """
[tasks.reject]
commands=[["python3", "-c", "import sys; sys.exit(7)"]]
[tasks.last]
commands=[["python3", "-c", "print('last verification gate executed')"]]
"""
        )
        self.lifecycle_git("add", "chainman.toml")
        self.lifecycle_git("commit", "-m", "Verification fixture")
        before = self.lifecycle_git("rev-parse", "HEAD")
        result = self.run_bootstrap(
            "deps-update",
            "--skip-chainman",
            "--keep-going",
            check=False,
            env=self.verification_separator_environment(),
            timeout=600,
        )
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("last verification gate executed", result.stdout + result.stderr)
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), before)
        self.assertEqual((self.root / "dependency.lock").read_text(), "old\n")
        reports = [
            path
            for path in (self.update_cache.parent.parent / "verification").glob(
                "verification-*/report.json"
            )
            if json.loads(path.read_text())["identity"]["commit"] == before
        ]
        self.assertEqual(len(reports), 1, result.stderr)
        report = json.loads(reports[0].read_text())
        self.assertEqual(
            [gate["status"] for gate in report["gates"]], ["passed", "failed", "passed"]
        )
        self.assertEqual(report["exit_code"], 1)

    def test_public_keep_going_success_retains_report_after_candidate_collection(self):
        before = self.update_lifecycle()
        result = self.run_bootstrap(
            "deps-update",
            "--skip-chainman",
            "--keep-going",
            "--json",
            env=self.verification_separator_environment(),
            timeout=600,
        )
        accepted = json.loads(result.stdout)
        self.assertEqual(accepted["verification"], "passed")
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD^"), before)
        self.assertEqual((self.root / "dependency.lock").read_text(), "accepted\n")
        self.assertEqual(list(self.update_cache.glob("candidate.*")), [])
        reports = [
            path
            for path in (self.update_cache.parent.parent / "verification").glob(
                "verification-*/report.json"
            )
            if json.loads(path.read_text())["identity"]["commit"] == before
        ]
        self.assertEqual(len(reports), 1, result.stderr)
        report = json.loads(reports[0].read_text())
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual([gate["status"] for gate in report["gates"]], ["passed"])
        self.assertTrue(Path(report["gates"][0]["log"]).is_file())

    def test_public_keep_going_local_verification(self):
        self.use_real_runtime()
        (self.root / ".gitignore").write_text(".cache/\nreal-runtime/\n")
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="host"
[tasks.reject]
commands=[["python3", "-c", "import sys; sys.exit(7)"]]
[tasks.last]
commands=[["python3", "-c", "print('last verification gate executed')"]]
[recipes]
verify=["reject", "last"]
""")
        self.lifecycle_git("init", "-b", "main")
        self.lifecycle_git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "add",
            ".",
        )
        self.lifecycle_git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-m",
            "Verification fixture",
        )
        result = self.run_bootstrap(
            "recipe",
            "verify",
            "--keep-going",
            check=False,
            env=self.verification_separator_environment(),
            timeout=600,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("last verification gate executed", result.stdout)
        reports = list(
            Path(self.env["XDG_CACHE_HOME"]).glob(
                "chainman/verification/run.*/verification-*/report.json"
            )
        )
        self.assertTrue(reports, result.stderr)
        report = json.loads(
            max(reports, key=lambda path: path.stat().st_mtime_ns).read_text()
        )
        self.assertEqual(
            [gate["status"] for gate in report["gates"]], ["failed", "passed"]
        )
        self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")

    def test_public_candidate_export_success_failure_and_no_change(self):
        self.candidate_export_lifecycle()

    def test_public_candidate_export_reports_git_mutation_failure(self):
        self.candidate_export_lifecycle(cases=("git-mutation",))

    def test_public_candidate_export_bash_preserves_result_stdout(self):
        # Darwin's /bin/sh uses Bash; qualify its EXIT-trap redirection behavior
        # on every host with the real public update coordinator.
        self.candidate_export_lifecycle(shell="bash")

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "explicit container qualification"
    )
    def test_container_candidate_export_success_failure_and_no_change(self):
        self.candidate_export_lifecycle(
            container=True, cases=("success", "failure", "git-mutation", "no-change")
        )

    def candidate_export_lifecycle(
        self, *, container=False, cases=("success", "failure", "no-change"), shell=None
    ):
        self.update_lifecycle()
        if container:
            self.env.update(
                CHAINMAN_MODE="container-nix",
                CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            )
        runtime = self.root / "real-runtime"
        if shell is not None:
            coordinator = runtime / "bootstrap/chainman.sh"
            body = coordinator.read_text().split("\n", 1)[1]
            coordinator.write_text(f"#!/usr/bin/env {shell}\n" + body)
        # This test qualifies the real public transport/stages with a built-in
        # adapter. Provider selection is deterministic fixture data; its live
        # eligibility algorithm has independent source-adapter tests.
        with (runtime / "scripts/source_updates.py").open("a") as stream:
            stream.write(
                "\ndef select_action(*args, **kwargs):\n    return {'revision': '"
                + "b" * 40
                + "', 'version': '2.0.0', 'tag': 'v2.0.0'}\n"
            )
        if container:
            # Inspection fetches the pin inside the container's private cache.
            # Redirect only Git transport to a real, mounted fixture repository.
            remote = self.root / "fixture.git"
            resolver = runtime / "scripts/git_runtime.py"
            resolver.write_text(
                resolver.read_text().replace(
                    'REPOSITORY = "https://github.com/chainmandev/chainman.git"',
                    "REPOSITORY = " + json.dumps(remote.as_uri()),
                )
            )
            with (self.root / ".gitignore").open("a") as stream:
                stream.write("fixture.git/\n")
        self.pin_runtime(runtime)
        if container:
            shutil.copytree(self.repositories[self.lock], remote)
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="host"
[updates]
outputs=["workflow.yml"]
verify_task="verify"
[updates.adapters.actions]
adapter="actions"
files=["workflow.yml"]
[[updates.steps]]
resolve="actions"
[tasks.verify]
commands=[["python3", "verify.py"]]
""")
        (self.root / "workflow.yml").write_text(
            "steps:\n  - uses: neutral/fixture@" + "a" * 40 + " # v1.0.0\n"
        )
        (self.root / "verify.py").write_text(
            "from pathlib import Path\nassert '"
            + "b" * 40
            + "' in Path('workflow.yml').read_text()\n"
        )
        self.lifecycle_git("add", ".")
        self.lifecycle_git("commit", "-qm", "Declare export fixture")
        for case in cases:
            if case == "failure":
                (self.root / "verify.py").write_text(
                    "from pathlib import Path\nPath('workflow.yml').write_text('verifier mutation')\nraise SystemExit(23)\n"
                )
            if case == "no-change":
                (self.root / "workflow.yml").write_text(
                    "steps:\n  - uses: neutral/fixture@" + "b" * 40 + " # v2.0.0\n"
                )
            if case == "git-mutation":
                (self.root / "verify.py").write_text(
                    "from pathlib import Path\n"
                    "with Path('.git/info/exclude').open('a') as stream:\n"
                    "    stream.write('verifier-ignore\\n')\n"
                )
            self.lifecycle_git("add", ".")
            self.lifecycle_git("commit", "--allow-empty", "-qm", case)
            before = self.lifecycle_git("rev-parse", "HEAD")
            target = Path(self.shared.name).resolve() / (
                "candidate-export-" + self.root.name + "-" + case
            )
            result = self.run_bootstrap(
                "deps-update",
                "--skip-chainman",
                "--export-candidate",
                str(target),
                check=case not in ("failure", "git-mutation"),
                # Every fixture pins a distinct runtime. Host and container
                # startup can both build the native task and pinned toolchain.
                timeout=600,
            )
            self.assertTrue(
                result.stdout.strip(),
                f"{case} export exited {result.returncode} without a result:\n"
                + result.stderr,
            )
            outcome = json.loads(result.stdout)
            self.assertEqual(
                outcome["outcome"],
                {
                    "success": "verified_success",
                    "failure": "accepted_verification_failed",
                    "git-mutation": "accepted_verification_failed",
                    "no-change": "complete_no_change",
                }[case],
            )
            if case in ("failure", "git-mutation"):
                self.assertNotEqual(result.returncode, 0)
                self.assertNotEqual(outcome["exit_code"], 0)
            if case == "failure":
                self.assertEqual(result.returncode, 23)
                self.assertEqual(outcome["exit_code"], 23)
            manifest = json.loads((target / "snapshot.json").read_text())
            self.assertEqual(manifest["runtimes"]["entry"]["commit"], self.lock)
            self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), before)
            self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")
            checked = self.run_bootstrap("candidate-check", str(target))
            self.assertEqual(json.loads(checked.stdout), outcome)
            if case != "no-change":
                row = manifest["outputs"][0]
                self.assertIn(
                    b"b" * 40, (target / "blobs" / row["sha256"]).read_bytes()
                )

    def test_public_candidate_export_rejects_unaudited_hook_targets(self):
        before = self.update_lifecycle()
        target = Path(self.shared.name).resolve() / "candidate-unsupported"
        result = self.run_bootstrap(
            "deps-update",
            "--skip-chainman",
            "--export-candidate",
            str(target),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["outcome"], "unsupported")
        self.assertFalse((target / "snapshot.json").exists())
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), before)
        self.assertEqual((self.root / "dependency.lock").read_text(), "old\n")

    def test_source_candidate_export_uses_exact_local_runtime(self):
        runtime = self.use_real_runtime()
        with (runtime / "scripts/source_updates.py").open("a") as stream:
            stream.write(
                "\ndef select_action(*args, **kwargs):\n    return {'revision': '"
                + "b" * 40
                + "', 'version': '2.0.0', 'tag': 'v2.0.0'}\n"
            )
        (runtime / "toolchain.toml").write_text(
            'schema=1\nmodules=["core"]\n[updates]\noutputs=["workflow.yml"]\n'
        )
        (runtime / "dependencies.toml").write_text("""[nix]
enabled=false
[docker]
enabled=false
[[pins]]
provider="github"
representation="action"
name="neutral/fixture"
file="workflow.yml"
""")
        (runtime / "modules/core.toml").write_text("""name="core"
profile="core"
directory="."
[commands]
setup=[["true"]]
verify=[["python3", "verify.py"]]
""")
        (runtime / "workflow.yml").write_text(
            "steps:\n  - uses: neutral/fixture@" + "a" * 40 + " # v1.0.0\n"
        )
        (runtime / "verify.py").write_text(
            "from pathlib import Path\nassert '"
            + "b" * 40
            + "' in Path('workflow.yml').read_text()\n"
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("CHAINMAN_", "TOOLCHAIN_", "GIT_"))
        }
        env["XDG_CACHE_HOME"] = str(Path(self.shared.name).resolve() / "source-cache")

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(runtime), *args], env=env, text=True
            ).strip()

        git("init", "-qb", "main")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "commit.gpgsign", "false")
        git("config", "core.hooksPath", "/dev/null")
        git("add", ".")
        git("commit", "-qm", "Source fixture")
        revision = git("rev-parse", "HEAD")
        target = Path(self.shared.name).resolve() / "source-export"
        result = run_captured(
            [
                shutil.which("just"),
                "--justfile",
                str(runtime / "justfile"),
                "deps-update",
                "--export-candidate",
                str(target),
            ],
            env=env,
            timeout=300,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["outcome"], "verified_success")
        manifest = json.loads((target / "snapshot.json").read_text())
        self.assertEqual(manifest["runtime_kind"], "source")
        self.assertEqual(manifest["runtimes"]["entry"]["commit"], revision)
        self.assertEqual(
            manifest["runtimes"]["entry"]["tree"], git("rev-parse", "HEAD^{tree}")
        )
        self.assertEqual(git("status", "--porcelain"), "")
        previous = (target / "result.json").read_bytes()
        refused = run_captured(result.args, env=env, timeout=300)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.stdout, "")
        self.assertIn("already exists", refused.stderr)
        self.assertEqual((target / "result.json").read_bytes(), previous)

    def test_public_update_lifecycle_preserves_failure_and_reverifies_resume(self):
        before = self.update_lifecycle(reject=True)
        rejected = self.run_bootstrap(
            "deps-update", "--skip-chainman", "--json", check=False
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("fixture verification rejected", rejected.stderr)
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), before)
        self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")
        self.assertEqual((self.root / "dependency.lock").read_text(), "old\n")
        candidates = list(self.update_cache.glob("candidate.*"))
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0] / "candidate"
        self.assertEqual((candidate / "dependency.lock").read_text(), "rejected\n")
        (candidate / "dependency.lock").write_text("accepted\n")
        resumed = self.run_bootstrap("deps-update", f"resume={candidates[0]}")
        self.assertEqual(json.loads(resumed.stdout)["verification"], "passed")
        self.assertIn("fixture phase: verify", resumed.stderr)
        self.assertNotIn("fixture phase: resolve", resumed.stderr)
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD^"), before)
        self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")
        self.assertEqual((self.root / "dependency.lock").read_text(), "accepted\n")
        self.assertEqual(list(self.update_cache.glob("candidate.*")), [])

    def test_public_update_cache_status_and_explicit_discard(self):
        before = self.update_lifecycle(reject=True)
        result = self.run_bootstrap("deps-update", "--skip-chainman", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("disposable, not a backup", result.stderr)
        report = json.loads(self.run_bootstrap("update-cache-status").stdout)
        self.assertEqual(len(report["transactions"]), 1)
        transaction = report["transactions"][0]
        self.assertFalse(transaction["active"])
        self.assertFalse(transaction["eligible"])
        pruned = json.loads(self.run_bootstrap("update-cache-prune", "--all").stdout)
        self.assertEqual(pruned["removed"], [transaction["path"]])
        rejected = self.run_bootstrap(
            "deps-update", "resume=" + transaction["path"], check=False
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("possibly expired", rejected.stderr)
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), before)
        self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")

    def test_public_update_lifecycle_interruption_can_resume(self):
        before = self.update_lifecycle(block=True)
        self.prepare_cache(self.env)

        def running(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            if Path("/proc").is_dir():
                try:
                    return (
                        Path(f"/proc/{pid}/stat")
                        .read_text()
                        .rpartition(") ")[2]
                        .split()[0]
                        != "Z"
                    )
                except FileNotFoundError:
                    return False
            return True

        with tempfile.TemporaryFile(mode="w+") as output:
            command = subprocess.Popen(
                [str(self.launcher), "deps-update", "--skip-chainman", "--json"],
                cwd="/",
                env=self.env,
                stdout=output,
                stderr=output,
                start_new_session=True,
            )
            pid = None
            try:
                # Resolve and prepare the candidate before measuring interruption.
                # A busy Nix host can spend several minutes on this setup alone.
                deadline = time.monotonic() + 360
                markers = []
                while command.poll() is None and time.monotonic() < deadline:
                    markers = list(
                        self.update_cache.glob(
                            "candidate.*/candidate/.cache/verifier.pid"
                        )
                    )
                    if markers:
                        break
                    time.sleep(0.05)
                if not markers:
                    output.seek(0)
                    self.fail("Verifier did not start: " + output.read())
                pid = int(markers[0].read_text())
                transaction = markers[0].parents[2]
                os.killpg(command.pid, signal.SIGTERM)
                command.wait(timeout=15)
                self.assertNotEqual(command.returncode, 0)
                self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), before)
                self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")
                self.assertEqual((self.root / "dependency.lock").read_text(), "old\n")
                deadline = time.monotonic() + 5
                while running(pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(running(pid), "Interrupted verifier is still running")
                (markers[0].parent / "continue").touch()
                result = self.run_bootstrap("deps-update", f"resume={transaction}")
                self.assertEqual(json.loads(result.stdout)["verification"], "passed")
                self.assertEqual(self.lifecycle_git("rev-parse", "HEAD^"), before)
                self.assertEqual(list(self.update_cache.glob("candidate.*")), [])
            finally:
                if command.poll() is None:
                    os.killpg(command.pid, signal.SIGKILL)
                    command.wait(timeout=15)
                if pid is not None and running(pid):
                    os.kill(pid, signal.SIGKILL)

    def test_public_staged_format_uses_index_snapshot_and_no_project_gate(self):
        self.update_lifecycle()
        with (self.root / "chainman.toml").open("a") as config:
            config.write(
                '\n[formatters.text]\npaths=["*.txt"]\nprofile="host"\nwrite=["python3","formatter.py"]\ncheck=["true"]\n'
            )
        (self.root / "formatter.py").write_text(
            "import pathlib, sys\nfor name in sys.argv[1:]:\n p=pathlib.Path(name); p.write_text(''.join(line.rstrip()+'\\n' for line in p.read_text().splitlines()))\n"
        )
        self.lifecycle_git("add", "chainman.toml", "formatter.py")
        self.lifecycle_git("commit", "-m", "Declare file formatter")
        before = self.lifecycle_git("rev-parse", "HEAD")
        (self.root / "selected.txt").write_text("selected  \n")
        (self.root / "partial.txt").write_text("staged  \nkeep\nkeep\nlast\n")
        self.lifecycle_git("add", "selected.txt", "partial.txt")
        (self.root / "partial.txt").write_text("staged  \nkeep\nkeep\nunstaged\n")
        (self.root / "excluded.txt").write_text("excluded  \n")
        rejected = self.run_bootstrap("format-staged", check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("partially staged", rejected.stderr)
        self.assertEqual(self.lifecycle_git("show", ":selected.txt"), "selected  ")
        (self.root / "partial.txt").write_text("staged\nkeep\nkeep\nlast\n")
        self.lifecycle_git("add", "partial.txt")
        (self.root / "partial.txt").write_text("staged\nkeep\nkeep\nunstaged\n")
        result = self.run_bootstrap("format-staged")
        self.assertIn("Formatted 1", result.stdout)
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), before)
        self.assertEqual((self.root / "selected.txt").read_text(), "selected\n")
        self.assertEqual(
            self.lifecycle_git("show", ":partial.txt"), "staged\nkeep\nkeep\nlast"
        )
        self.assertEqual((self.root / "excluded.txt").read_text(), "excluded  \n")
        self.assertEqual(
            (self.root / "partial.txt").read_text(), "staged\nkeep\nkeep\nunstaged\n"
        )
        self.assertNotIn("fixture phase", result.stderr)

    def test_public_runtime_update_lifecycle_switches_only_after_verification(self):
        self.runtime_update_lifecycle("chainman-update")

    def test_public_force_adopts_runtime_after_failed_project_verification(self):
        self.runtime_update_lifecycle("chainman-update", reject=True, force=True)

    def test_public_no_verify_adopts_runtime_without_running_project_gate(self):
        self.runtime_update_lifecycle("chainman-update", reject=True, no_verify=True)

    def test_public_hook_config_is_readonly_inside_managed_profile(self):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="host"
[hooks]
enabled=true
config="lefthook.yml"
""")
        (self.root / "lefthook.yml").write_text(
            "pre-push:\n  commands:\n    inspection-only:\n      run: 'touch should-not-run'\n"
        )
        self.lifecycle_git("init", "-q")
        modes = ["host-nix"]
        if self.test_engine:
            modes.append("container-nix")
        for mode in modes:
            self.env["CHAINMAN_MODE"] = mode
            if self.test_engine:
                self.env["CHAINMAN_CONTAINER_ENGINE"] = self.test_engine
            direct = self.run_bootstrap("hooks", "config")
            self.assertIn("inspection-only", direct.stdout)
            # This unpublished fixture SHA exists only in the test transport.
            # Reenter its already verified store runtime inside the container;
            # public-consumer Just reentry is also exercised after publication.
            entry = [
                "sh",
                "-c",
                'exec "$CHAINMAN_RUNTIME/bootstrap/chainman.sh" "$@"',
                "nested",
            ]
            nested = self.run_bootstrap(
                "exec", "--profile", "host", "--", *entry, "hooks", "config"
            )
            self.assertEqual(direct.stdout, nested.stdout)
            self.assertIn("format-staged", nested.stdout)
            self.assertIn("trojan-source", nested.stdout)
            self.assertFalse((self.root / "should-not-run").exists())
            self.assertFalse((self.root / ".git/index").exists())
            self.assertFalse((self.root / ".git/hooks/pre-commit").exists())
            for args in [
                ("hooks", "install"),
                ("hooks", "run", "pre-commit"),
                ("format-staged",),
            ]:
                denied = self.run_bootstrap(
                    "exec",
                    "--profile",
                    "host",
                    "--",
                    "env",
                    "CHAINMAN_BOOTSTRAP_CONTAINER=1",
                    *entry,
                    *args,
                    check=False,
                )
                self.assertNotEqual(denied.returncode, 0)
                self.assertIn("host", denied.stderr)
            self.assertFalse((self.root / ".git/hooks/pre-commit").exists())

    def test_public_explicit_scan_inside_managed_profile(self):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
        )
        self.lifecycle_git("init", "-q")
        self.lifecycle_git("config", "user.name", "Fixture")
        self.lifecycle_git("config", "user.email", "fixture@example.invalid")
        self.lifecycle_git("config", "commit.gpgsign", "false")
        (self.root / "safe.js").write_text("// ordinary text\n")
        self.lifecycle_git("add", "safe.js")
        self.lifecycle_git("commit", "-qm", "clean")
        clean = self.lifecycle_git("rev-parse", "HEAD")
        (self.root / "unsafe.js").write_text("// harmless fixture \u202e marker\n")
        self.lifecycle_git("add", "unsafe.js")
        self.lifecycle_git("commit", "-qm", "scanner fixture")
        unsafe = self.lifecycle_git("rev-parse", "HEAD")
        before = (self.root / ".git/index").read_bytes()
        entry = [
            "sh",
            "-c",
            'exec "$CHAINMAN_RUNTIME/bootstrap/chainman.sh" "$@"',
            "nested",
        ]
        for mode in ["host-nix", *(["container-nix"] if self.test_engine else [])]:
            self.env["CHAINMAN_MODE"] = mode
            if self.test_engine:
                self.env["CHAINMAN_CONTAINER_ENGINE"] = self.test_engine
            direct = self.run_bootstrap("trojan-source", clean)
            nested = self.run_bootstrap(
                "exec", "--profile", "host", "--", *entry, "trojan-source", clean
            )
            self.assertIn("checked", direct.stdout + direct.stderr)
            self.assertIn("checked", nested.stdout + nested.stderr)
            rejected = self.run_bootstrap(
                "exec",
                "--profile",
                "host",
                "--",
                *entry,
                "trojan-source",
                unsafe,
                check=False,
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("unsafe.js", rejected.stdout + rejected.stderr)
            for args in [("trojan-source", "f" * 40), ("trojan-source", "HEAD")]:
                rejected = self.run_bootstrap(
                    "exec", "--profile", "host", "--", *entry, *args, check=False
                )
                self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual((self.root / ".git/index").read_bytes(), before)
            self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), unsafe)
            self.assertFalse((self.root / ".git/hooks/pre-commit").exists())

    def test_public_entry_restores_foreground_interrupts(self):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
        )
        command = [
            "python3",
            "-c",
            "import signal; assert signal.getsignal(signal.SIGINT) != signal.SIG_IGN; assert signal.getsignal(signal.SIGQUIT) != signal.SIG_IGN; print('interruptible')",
        ]
        for mode in [
            "host",
            "host-nix",
            *(["container-nix"] if self.test_engine else []),
        ]:
            self.env["CHAINMAN_MODE"] = mode
            if self.test_engine:
                self.env["CHAINMAN_CONTAINER_ENGINE"] = self.test_engine
            self.assertEqual(
                self.run_bootstrap("exec", "--profile", "host", "--", *command).stdout,
                "interruptible\n",
            )
            # A nested public Git entry also inherits POSIX asynchronous-shell
            # ignores. Exercise the verified reentry path with that disposition.
            nested = self.run_bootstrap(
                "exec",
                "--profile",
                "host",
                "--",
                "sh",
                "-c",
                'trap "" INT QUIT; exec "$CHAINMAN_RUNTIME/bootstrap/chainman.sh" "$@"',
                "nested",
                "exec",
                "--profile",
                "host",
                "--",
                *command,
            )
            self.assertEqual(nested.stdout, "interruptible\n")

    def test_public_nested_service_entry_preserves_fd9_context(self):
        self.use_real_runtime()
        # The nested container cannot reach the host cache. Seed real Git
        # objects in the fixture mount; unpublished test SHAs are not on GitHub.
        self.prepare_cache(
            dict(self.env, XDG_CACHE_HOME=str(self.root / ".runtime-cache"))
        )
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="host"
[services.worker]
command=["sleep","600"]
shutdown_seconds=1
[tasks.outer]
services=["worker"]
commands=[["python3","nested.py"]]
cleanup_children=true
shutdown_seconds=2
[tasks.inner]
services=["worker"]
commands=[["python3","-c","import sys; print(repr(sys.argv[1:]), flush=True); sys.stdout.buffer.write(sys.stdin.buffer.read())"]]
""")
        (self.root / "nested.py").write_text("""import fcntl,json,os,sys
from pathlib import Path
os.environ['XDG_CACHE_HOME']=str(Path.cwd()/'.runtime-cache')
names=['TOOLCHAIN_LOCK_FD','TOOLCHAIN_GATE_FD','TOOLCHAIN_COMPAT_FD','CHAINMAN_SERVICE_CONTEXT_FD']
lists=['TOOLCHAIN_ANCESTOR_FDS','CHAINMAN_SERVICE_LEASE_FDS','CHAINMAN_STORAGE_FDS']
def remap(old,new):
 for name in names:
  if os.environ.get(name)==str(old): os.environ[name]=str(new)
 for name in lists:
  if name in os.environ:
   os.environ[name]=json.dumps([new if fd==old else fd for fd in json.loads(os.environ[name])])
try:
 os.fstat(9)
except OSError: pass
else:
 saved=fcntl.fcntl(9,fcntl.F_DUPFD,20)
 remap(9,saved)
context=int(os.environ['CHAINMAN_SERVICE_CONTEXT_FD'])
os.dup2(context,9)
remap(context,9)
if context != 9: os.close(context)
os.execvp('just',['just','chainman','run','inner','--',*sys.argv[1:]])
""")
        for mode in ["host-nix", *(["container-nix"] if self.test_engine else [])]:
            env = dict(self.env, CHAINMAN_MODE=mode)
            if self.test_engine:
                env["CHAINMAN_CONTAINER_ENGINE"] = self.test_engine
            self.prepare_cache(env)
            try:
                result = subprocess.run(
                    [str(self.launcher), "run", "outer", "--", "literal $() spaces"],
                    env=env,
                    input="piped service input\n",
                    text=True,
                    capture_output=True,
                    timeout=240,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(
                    "['literal $() spaces']\npiped service input\n", result.stdout
                )
                status = json.loads(
                    self.run_bootstrap("services-status", env=env).stdout
                )
                self.assertFalse(status["running"])
            finally:
                self.run_bootstrap("services-stop", env=env)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_container_stale_setup_consent_preserves_piped_task_input(self):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="host"
[setup.fixture]
inputs=["input"]
artifacts=["ready"]
commands=[["sh","-eu","-c","cp input ready"]]
[services.worker]
command=["sleep","600"]
shutdown_seconds=1
[tasks.probe]
setup=["fixture"]
services=["worker"]
commands=[["sh","-eu","-c","cat > received"]]
""")
        (self.root / "input").write_text("original")
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_SETUP="prompt",
            CHAINMAN_CONTAINER_ENGINE=self.test_engine,
        )
        self.run_bootstrap("setup", env=env)
        (self.root / "input").write_text("changed")
        payload = b"literal hook or piped input $()\nsecond line\n"
        for answer in (b"n\n", b"y\n"):
            master, slave = pty.openpty()

            def terminal():
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

            child = subprocess.Popen(
                [str(self.launcher), "run", "probe"],
                cwd=self.root,
                env=env,
                stdin=subprocess.PIPE,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
                preexec_fn=terminal,
            )
            os.close(slave)
            output = b""
            answered = False
            try:
                child.stdin.write(payload)
                child.stdin.close()
                deadline = time.monotonic() + 240
                while time.monotonic() < deadline:
                    if select.select([master], [], [], 0.1)[0]:
                        try:
                            output += os.read(master, 65536)
                        except OSError:
                            break
                    if b"[Y/n]" in output and not answered:
                        self.assertEqual((self.root / "ready").read_text(), "original")
                        self.assertFalse((self.root / "received").exists())
                        os.write(master, answer)
                        answered = True
                    if child.poll() is not None:
                        break
                self.assertTrue(answered, output.decode(errors="replace"))
                self.assertEqual(child.wait(timeout=10) == 0, answer == b"y\n", output)
                if answer == b"y\n":
                    self.assertEqual((self.root / "ready").read_text(), "changed")
                    self.assertEqual((self.root / "received").read_bytes(), payload)
                else:
                    self.assertEqual((self.root / "ready").read_text(), "original")
                    self.assertFalse((self.root / "received").exists())
                self.assertFalse(
                    json.loads(self.run_bootstrap("services-status", env=env).stdout)[
                        "running"
                    ]
                )
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                os.close(master)
                self.run_bootstrap("services-stop", env=env)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_timing_repeated_container_entry_starts_fresh(self):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
        )
        env = dict(self.env, CHAINMAN_TIMING="1")

        def bootstrap_record(result, elapsed):
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = [
                json.loads(line.removeprefix("CHAINMAN_TIMING "))
                for line in result.stderr.splitlines()
                if line.startswith("CHAINMAN_TIMING ")
            ]
            rows = [row for row in rows if row["phase"] == "bootstrap"]
            self.assertEqual(len(rows), 1, result.stderr)
            self.assertLessEqual(rows[0]["elapsed_ns"] / 1e9, elapsed + 1.2)
            return rows[0]

        started = time.monotonic()
        bootstrap_record(
            self.run_bootstrap("version", env=env), time.monotonic() - started
        )
        name = (
            "chainman-timing-"
            + hashlib.sha256(str(self.root).encode()).hexdigest()[:16]
        )
        env.update(
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=self.test_engine,
            CHAINMAN_CONTAINER_NAME=name,
            CHAINMAN_CONTAINER_OWNER="a" * 32,
            CHAINMAN_TIMING_PARENT="b" * 32,
        )
        self.prepare_cache(env)
        marker = self.root / "runtime-path"
        with (self.root / "timing-output").open("w+") as log:
            child = subprocess.Popen(
                [
                    str(self.launcher),
                    "exec",
                    "--profile",
                    "host",
                    "--",
                    "python3",
                    "-c",
                    "import os,pathlib,time; pathlib.Path('runtime-path').write_text(os.environ['CHAINMAN_RUNTIME']); time.sleep(240)",
                ],
                env=env,
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
            )
            try:
                deadline = time.monotonic() + 180
                while (
                    not marker.exists()
                    and child.poll() is None
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.1)
                log.seek(0)
                self.assertTrue(marker.exists(), log.read())
                configured = json.loads(
                    subprocess.check_output(
                        [
                            self.test_engine,
                            "inspect",
                            "--format",
                            "{{json .Config.Env}}",
                            name,
                        ],
                        text=True,
                    )
                )
                for key in (
                    "CHAINMAN_TIMING_BOOTSTRAP_STARTED=",
                    "CHAINMAN_TIMING_PARENT=",
                ):
                    self.assertFalse(any(value.startswith(key) for value in configured))
                operations = []
                for _ in range(2):
                    time.sleep(2.2)
                    started = time.monotonic()
                    result = run_captured(
                        [
                            self.test_engine,
                            "exec",
                            name,
                            "sh",
                            marker.read_text() + "/bootstrap/chainman.sh",
                            "version",
                        ],
                        env=env,
                    )
                    row = bootstrap_record(result, time.monotonic() - started)
                    self.assertNotIn("parent", row)
                    operations.append(row["operation"])
                self.assertNotEqual(*operations)
            finally:
                if child.poll() is None:
                    child.terminate()
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                # This exact name and token belong only to this fixture.
                remaining = subprocess.run(
                    [self.test_engine, "inspect", name], capture_output=True
                )
                self.assertNotEqual(remaining.returncode, 0)

    def test_public_hook_setup_and_commit_a(self):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="host"
[hooks]
enabled=true
config="lefthook.yml"
[tasks.capture-input]
profile="host"
commands=[["python3","-c","import sys,pathlib,os; assert os.environ['CHAINMAN_HOOK_REMOTE_NAME']=='origin'; assert os.environ['CHAINMAN_HOOK_REMOTE_URL']=='unused'; pathlib.Path('received-input').write_bytes(sys.stdin.buffer.read())"]]
[formatters.text]
paths=["*.txt"]
profile="host"
write=["python3","formatter.py"]
check=["true"]
""")
        (self.root / ".gitignore").write_text(".cache/\n.chainman/\nreal-runtime/\n")
        (self.root / "formatter.py").write_text(
            "import pathlib, sys\nfor name in sys.argv[1:]:\n p=pathlib.Path(name); p.write_text(p.read_text().replace('BAD','GOOD'))\n"
        )
        (self.root / "lefthook.yml").write_text(
            "pre-push:\n  commands:\n    capture-input:\n      run: '\"$CHAINMAN_HOOK_ENTRY\" run capture-input'\n"
        )
        for name in ("a.txt", "b.txt"):
            (self.root / name).write_text("initial\n")
        self.lifecycle_git("init", "-q")
        self.lifecycle_git("config", "user.name", "Fixture")
        self.lifecycle_git("config", "user.email", "fixture@example.invalid")
        self.lifecycle_git("config", "commit.gpgsign", "false")
        self.lifecycle_git("add", ".")
        self.lifecycle_git("commit", "-qm", "Initial")
        self.run_bootstrap("setup")
        installed = json.loads(self.run_bootstrap("hooks", "status").stdout)
        self.assertTrue(installed["installed"])
        (self.root / "a.txt").write_text("BAD\n")
        self.lifecycle_git("add", "a.txt")
        (self.root / "b.txt").write_text("BAD\n")
        result = run_captured(
            ["git", "-C", str(self.root), "commit", "-am", "Hook fixture"], env=self.env
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.lifecycle_git("show", "HEAD:a.txt"), "GOOD")
        self.assertEqual(self.lifecycle_git("show", "HEAD:b.txt"), "GOOD")
        self.assertEqual(self.lifecycle_git("diff", "--name-only"), "")

        tip = self.lifecycle_git("rev-parse", "HEAD")
        base = self.lifecycle_git("rev-parse", "HEAD^")
        records = f"refs/heads/fixture {tip} refs/heads/fixture {base}\n"
        result = subprocess.run(
            [str(self.launcher), "hooks", "run", "pre-push", "origin", "unused"],
            env=self.env,
            input=records,
            text=True,
            capture_output=True,
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "received-input").read_text(), records)
        self.assertIn("Trojan Source: checked", result.stdout + result.stderr)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_container_native_hook_setup_and_commit_a(self):
        self.env.update(
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
        )
        self.env.pop("CHAINMAN_NIX_BIN", None)
        tools = Path(self.shared.name) / "hook host tools"
        tools.mkdir()
        allowed = "sh git just wc mkdir mktemp ln rm dirname basename date id uname tr grep sed awk cat readlink find sleep cksum cut chmod realpath sort head tail stat xargs touch env df rmdir ps".split()
        for name in [*allowed, self.test_engine]:
            path = shutil.which(name) or shutil.which(name, path=os.defpath)
            self.assertIsNotNone(path, name)
            (tools / name).symlink_to(path)
        self.preserve_container_helpers(tools)
        self.env["PATH"] = str(tools)
        for name in (
            "nix",
            "python",
            "python3",
            "node",
            "go",
            "lefthook",
            "gh",
            "curl",
            "wget",
        ):
            self.assertIsNone(shutil.which(name, path=str(tools)))
        self.test_public_hook_setup_and_commit_a()
        rejected = self.run_bootstrap(
            "exec",
            "--profile",
            "core",
            "--",
            "sh",
            "-eu",
            "-c",
            'exec sh "$CHAINMAN_RUNTIME/bootstrap/chainman.sh" hooks status',
            check=False,
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("run Git/hooks on the host", rejected.stderr)

    def test_public_global_text_policy(self):
        self.global_text_policy(container=False)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_container_live_git_policy_and_owned_relocation(self):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="core"\n[hooks]\nenabled=true\n[setup.check]\ninputs=["chainman.toml"]\nartifacts=["setup-marker"]\ncommands=[["sh","-c","printf ready > setup-marker"]]\n'
        )
        self.env.update(
            GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_ATTR_NOSYSTEM="1",
        )
        self.lifecycle_git("init", "-q")
        self.lifecycle_git("config", "user.name", "Original")
        self.lifecycle_git("config", "user.email", "fixture@example.invalid")
        self.lifecycle_git("config", "commit.gpgsign", "false")
        self.lifecycle_git(
            "add", "justfile", "chainman.lock", "chainman.toml", "scripts/chainman.sh"
        )
        self.lifecycle_git("commit", "-qm", "Fixture")
        primary = self.root
        linked = Path(self.shared.name) / "linked policy project"
        self.lifecycle_git("worktree", "add", "-qb", "linked", str(linked))
        self.root = linked
        self.launcher = linked / "scripts/chainman.sh"
        self.run_bootstrap("hooks", "install")
        moved = primary.with_name(primary.name + " moved")
        primary.rename(moved)
        subprocess.run(
            ["git", "-C", str(moved), "worktree", "repair", str(linked)],
            env=self.env,
            check=True,
            capture_output=True,
        )
        self.env.update(
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
        )
        rejected = self.run_bootstrap(
            "exec", "--profile", "core", "--", "true", check=False
        )
        self.assertEqual(rejected.returncode, 0, rejected.stderr)
        self.run_bootstrap("hooks", "install")
        self.assertTrue(
            json.loads(self.run_bootstrap("hooks", "status").stdout)["installed"]
        )
        global_config = Path(self.shared.name) / "global policy"
        work_config = Path(self.shared.name) / "work policy"
        global_config.write_text(
            "[user]\n email = personal@example.invalid\n[core]\n hooksPath = /unmounted-global-hooks\n"
        )
        work_config.write_text(
            "[user]\n email = work@example.invalid\n[core]\n autocrlf = input\n"
        )
        nested = linked / "nested"
        subprocess.run(["git", "init", "-q", str(nested)], env=self.env, check=True)
        subprocess.run(
            [
                "git",
                "config",
                "--file",
                str(global_config),
                f"includeIf.gitdir:{nested}/.path",
                str(work_config),
            ],
            env=self.env,
            check=True,
        )
        self.env["GIT_CONFIG_GLOBAL"] = str(global_config)
        attributes = Path(self.shared.name) / "local attributes"
        attributes.write_text("*.txt text eol=crlf\n")
        self.lifecycle_git(
            "config", "core.attributesFile", os.path.relpath(attributes, linked)
        )
        result = self.run_bootstrap(
            "exec",
            "--profile",
            "core",
            "--",
            "sh",
            "-eu",
            "-c",
            'git config --local user.name Updated; test "$(git config --get user.name)" = Updated; test -z "$(git -C nested config --get user.email)"; test -z "$(git -C nested config --get core.autocrlf)"; test "$(git check-attr eol -- sample.txt)" = "sample.txt: eol: unspecified"; printf "*.txt text eol=lf\\n" > local-attributes; git config --local core.attributesFile local-attributes; test "$(git check-attr eol -- sample.txt)" = "sample.txt: eol: lf"; echo live-policy-ok',
        )
        self.assertIn("live-policy-ok", result.stdout)
        self.assertEqual(self.lifecycle_git("config", "--get", "user.name"), "Updated")
        # Complete setup reaches the same ownership check before installation.
        target = (
            Path(self.lifecycle_git("rev-parse", "--absolute-git-dir"))
            / "chainman-hooks"
        )
        stale = str(primary / ".git/chainman-hooks")
        self.lifecycle_git("config", "--worktree", "core.hooksPath", stale)
        (target / "ownership.json").write_text(json.dumps({"setting": stale}))
        self.run_bootstrap("setup")
        self.assertTrue((linked / "setup-marker").exists())
        (linked / "setup-marker").unlink()
        self.lifecycle_git(
            "config", "--worktree", "core.hooksPath", "/unmounted-foreign-manager"
        )
        rejected = self.run_bootstrap("setup", check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("managed at", rejected.stderr)
        self.assertFalse((linked / "setup-marker").exists())

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_container_global_text_policy(self):
        self.global_text_policy(container=True)

    def global_text_policy(self, *, container):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="core"
[formatters.text]
paths=["*.txt"]
profile="core"
write=["python3","formatter.py"]
check=["true"]
""")
        (self.root / "formatter.py").write_text(
            "from pathlib import Path\nimport sys\nfor name in sys.argv[1:]:\n p=Path(name); p.write_bytes(p.read_bytes().replace(b'BAD',b'GOOD'))\n"
        )
        external = Path(self.shared.name) / "external Git text policy"
        external.mkdir(exist_ok=True)
        attributes = external / "attributes"
        config = external / "config"
        config.write_text(
            '[core]\n autocrlf\n attributesFile = "' + str(attributes) + '"\n'
        )
        attributes.write_text("")
        self.env.update(GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")
        if container:
            self.env.update(
                CHAINMAN_MODE="container-nix",
                CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            )
        self.lifecycle_git("init", "-q")
        self.lifecycle_git("config", "user.name", "Fixture")
        self.lifecycle_git("config", "user.email", "fixture@example.invalid")
        self.lifecycle_git("config", "commit.gpgsign", "false")
        (self.root / "sample.txt").write_bytes(b"initial\nkeep\nkeep\nlast\n")
        self.lifecycle_git(
            "add",
            "sample.txt",
            "formatter.py",
            "chainman.toml",
            "chainman.lock",
            "justfile",
        )
        self.lifecycle_git("commit", "-qm", "Initial")
        for policy in ("autocrlf", "global-attributes", "local-override"):
            with self.subTest(policy=policy):
                if policy != "autocrlf":
                    config.write_text(
                        '[core]\n autocrlf = false\n attributesFile = "'
                        + str(attributes)
                        + '"\n'
                    )
                    attributes.write_text(
                        "[attr]fixture text eol=crlf\n*.txt fixture\n"
                    )
                if policy == "local-override":
                    (self.root / ".gitattributes").write_text("*.txt text eol=lf\n")
                    self.lifecycle_git("add", ".gitattributes")
                (self.root / "sample.txt").write_bytes(
                    b"BAD\r\nkeep\r\nkeep\r\nlast\r\n"
                )
                self.lifecycle_git("add", "sample.txt")
                # Unstaged content must survive policy-aware normalization too.
                (self.root / "sample.txt").write_bytes(
                    b"BAD\r\nkeep\r\nkeep\r\nunstaged\r\n"
                )
                rejected = self.run_bootstrap("format-staged", check=False)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("partially staged", rejected.stderr)
                self.lifecycle_git("add", "sample.txt")
                self.run_bootstrap("format-staged")
                self.assertEqual(
                    self.lifecycle_git("show", ":sample.txt"),
                    "GOOD\nkeep\nkeep\nunstaged",
                )
                expected = b"GOOD\nkeep\nkeep\nunstaged\n"
                if policy != "local-override":
                    expected = expected.replace(b"\n", b"\r\n")
                self.assertEqual((self.root / "sample.txt").read_bytes(), expected)
        # A nested independent repo must keep local policy, then inherit shared
        # defaults if its local settings are removed. Outer local settings must
        # not become command-wide overrides.
        nested = self.root / "nested repository"
        nested.mkdir()
        subprocess.run(["git", "init", "-q", str(nested)], env=self.env, check=True)
        (nested / "attributes").write_text("*.txt text eol=lf\n")
        for key, value in (
            ("core.attributesFile", str(nested / "attributes")),
            ("core.autocrlf", "input"),
            ("core.eol", "lf"),
        ):
            subprocess.run(
                ["git", "-C", str(nested), "config", key, value],
                env=self.env,
                check=True,
            )
        self.lifecycle_git("config", "core.attributesFile", "/dev/null")
        self.lifecycle_git("config", "core.autocrlf", "true")
        self.lifecycle_git("config", "core.eol", "crlf")
        (self.root / "probe.py").write_text(
            "import subprocess\n"
            "for root in ['.', 'nested repository']:\n"
            " for args in [['check-attr','text','eol','--','probe.txt'],['config','--get','core.autocrlf'],['config','--get','core.eol']]:\n"
            "  subprocess.run(['git','-C',root,*args],check=False)\n"
        )
        config.write_text(config.read_text() + " eol = native\n")
        result = self.run_bootstrap(
            "exec", "--profile", "core", "--", "python3", "probe.py"
        )
        self.assertIn(
            "probe.txt: text: set\nprobe.txt: eol: lf\ntrue\ncrlf",
            result.stdout,
        )
        self.assertIn(
            "probe.txt: text: set\nprobe.txt: eol: lf\ninput\nlf", result.stdout
        )
        for key in ("core.attributesFile", "core.autocrlf", "core.eol"):
            subprocess.run(
                ["git", "-C", str(nested), "config", "--unset", key],
                env=self.env,
                check=True,
            )
        result = self.run_bootstrap(
            "exec", "--profile", "core", "--", "python3", "probe.py"
        )
        if container:
            self.assertIn(
                "probe.txt: text: unspecified\nprobe.txt: eol: unspecified",
                result.stdout,
            )
        else:
            self.assertIn(
                "probe.txt: text: set\nprobe.txt: eol: crlf\nfalse\nnative",
                result.stdout,
            )
        for key in ("core.attributesFile", "core.autocrlf", "core.eol"):
            self.lifecycle_git("config", "--unset", key)
        attributes.write_text("*.txt filter=host-filter\n")
        config.write_text(
            config.read_text()
            + '[filter "host-filter"]\n clean = "touch must-not-exist"\n'
        )
        before = (self.root / "sample.txt").read_bytes()
        result = self.run_bootstrap("format-staged", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsupported Git content transformation", result.stderr)
        self.assertEqual((self.root / "sample.txt").read_bytes(), before)
        self.assertFalse((self.root / "must-not-exist").exists())

        # Root Git policy must not become command-wide policy for children.
        parent_hooks = self.root / ".parent-hooks"
        parent_hooks.mkdir()
        self.lifecycle_git("config", "core.hooksPath", ".parent-hooks")
        for key, value in [
            ("user.name", "Child"),
            ("user.email", "child@example.invalid"),
            ("commit.gpgsign", "false"),
            ("core.hooksPath", ".child-hooks"),
        ]:
            self.lifecycle_git("-C", str(nested), "config", key, value)
        child_hook = nested / ".child-hooks/pre-commit"
        child_hook.parent.mkdir()
        child_hook.write_text("#!/bin/sh\nprintf rejected > hook-ran\nexit 1\n")
        child_hook.chmod(0o755)
        (self.root / "probe.py").write_text(
            "from pathlib import Path\nimport subprocess\n"
            "git=['git','-C','nested repository']\n"
            "result=subprocess.run([*git,'commit','--allow-empty','-qm','Rejected'])\n"
            "assert result.returncode != 0\n"
            "assert Path('nested repository/hook-ran').exists()\n"
            "Path('nested repository/.child-hooks/pre-commit').unlink()\n"
            "subprocess.run([*git,'commit','--allow-empty','-qm','Accepted'],check=True)\n"
            "assert subprocess.check_output([*git,'log','-1','--format=%an'],text=True).strip()=='Child'\n"
        )
        self.run_bootstrap("exec", "--profile", "core", "--", "python3", "probe.py")

        if container:
            return
        external_hooks = external / "hooks"
        external_hooks.mkdir(exist_ok=True)
        hook = external_hooks / "pre-commit"
        hook.write_text("#!/bin/sh\nprintf rejected > external-hook-ran\nexit 1\n")
        hook.chmod(0o755)
        self.lifecycle_git("config", "core.hooksPath", str(external_hooks))
        result = self.run_bootstrap(
            "exec",
            "--profile",
            "core",
            "--",
            "git",
            "commit",
            "--allow-empty",
            "-qm",
            "Rejected",
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        if container:
            self.assertIn("Git hooks path", result.stderr)
            self.assertIn("CHAINMAN_MODE=host-nix", result.stderr)
            self.assertFalse((self.root / "external-hook-ran").exists())
        else:
            self.assertTrue((self.root / "external-hook-ran").exists())

    def test_public_full_update_resolves_and_verifies_with_the_new_runtime(self):
        self.runtime_update_lifecycle("deps-update")

    def test_public_full_update_failure_resumes_with_the_same_runtime(self):
        self.runtime_update_lifecycle("deps-update", reject=True)

    def test_public_candidate_export_reports_selected_runtime(self):
        self.runtime_update_lifecycle("deps-update", export_candidate=True)

    def runtime_update_lifecycle(
        self,
        action,
        *,
        reject=False,
        export_candidate=False,
        force=False,
        no_verify=False,
    ):
        self.update_lifecycle()
        temporary = tempfile.TemporaryDirectory(prefix="chainman release fixture ")
        self.addCleanup(temporary.cleanup)
        previous = self.root / "real-runtime"
        next_runtime = Path(temporary.name).resolve() / "next-runtime"
        shutil.copytree(previous, next_runtime)
        remote = Path(temporary.name).resolve() / "rolling.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        for runtime in (previous, next_runtime):
            resolver = runtime / "scripts/git_runtime.py"
            resolver.write_text(
                resolver.read_text().replace(
                    'REPOSITORY = "https://github.com/chainmandev/chainman.git"',
                    "REPOSITORY = " + json.dumps(remote.as_uri()),
                )
            )
        self.pin_runtime(previous)
        old_revision = self.lock
        # VERSION deliberately stays unchanged: the Git SHA identifies this update.
        (next_runtime / "rolling-marker").write_text("candidate runtime\n")
        self.pin_runtime(next_runtime, parent=old_revision)
        revision = self.lock
        subprocess.run(
            [
                "git",
                "--git-dir=" + str(remote),
                "fetch",
                str(self.repositories[revision]),
                revision,
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "--git-dir=" + str(remote),
                "update-ref",
                "refs/heads/rolling-default",
                revision,
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "--git-dir=" + str(remote),
                "symbolic-ref",
                "HEAD",
                "refs/heads/rolling-default",
            ],
            check=True,
        )
        # The remote now has the candidate and its actual previous parent.
        # Restore the consumer pin without creating an unrelated fixture commit.
        self.lock = old_revision
        self.write_lock()
        bootstrap_before = (self.root / "justfile").read_bytes()
        workflow = self.root / "workflow.py"
        workflow.write_text(
            workflow.read_text()
            .replace(
                "if action == 'resolve':",
                "if action == 'resolve':\n"
                "    assert (pathlib.Path(os.environ['CHAINMAN_RUNTIME']) / 'rolling-marker').read_text().strip() == 'candidate runtime'",
            )
            .replace(
                "assert (root / 'dependency.lock').read_text() == 'accepted\\n', 'fixture verification rejected'",
                "assert (pathlib.Path(os.environ['CHAINMAN_RUNTIME']) / 'rolling-marker').read_text().strip() == 'candidate runtime'\n"
                f"    assert not {reject!r} or (root / '.cache/accept-runtime').exists(), 'fixture runtime verification rejected'\n"
                f"    assert pathlib.Path({str(self.root / 'chainman.lock')!r}).read_text().strip() == {old_revision!r}",
            )
        )
        self.lifecycle_git("add", ".")
        self.lifecycle_git("commit", "-m", "Declare rolling Git transport fixture")
        before = self.lifecycle_git("rev-parse", "HEAD")
        probe = "import os; print(os.environ['CHAINMAN_RUNTIME'])"
        old_path = Path(
            self.run_bootstrap(
                "exec", "--profile", "host", "--", "python3", "-c", probe
            ).stdout.strip()
        )
        target = Path(temporary.name).resolve() / "runtime-export"
        arguments = (
            ["--only-chainman", "--export-candidate", str(target)]
            if export_candidate
            else ["--json"]
        )
        if force:
            arguments.append("--force")
        if no_verify:
            arguments.append("--no-verify")
        # Like candidate_export_lifecycle, this can prepare distinct pinned
        # native runtimes and toolchains.
        result = self.run_bootstrap(
            action, *arguments, check=not reject or force or no_verify, timeout=600
        )
        if export_candidate:
            self.assertEqual(json.loads(result.stdout)["outcome"], "verified_success")
            manifest = json.loads((target / "snapshot.json").read_text())
            self.assertEqual(manifest["runtimes"]["entry"]["commit"], old_revision)
            for stage in ("resolution", "verification"):
                self.assertEqual(manifest["runtimes"][stage]["commit"], revision)
            self.assertEqual(manifest["selection"]["runtime"], "only")
            self.assertEqual(manifest["selection"]["adapters"], [])
            self.assertEqual(
                [row["path"] for row in manifest["outputs"]], ["chainman.lock"]
            )
            row = manifest["outputs"][0]
            self.assertEqual(
                (target / "blobs" / row["sha256"]).read_text(), revision + "\n"
            )
            self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), before)
            self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")
            self.assertEqual(
                (self.root / "chainman.lock").read_text().strip(), old_revision
            )
            self.assertIn("fixture phase: verify", result.stderr)
            return
        if reject and not (force or no_verify):
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("fixture runtime verification rejected", result.stderr)
            self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), before)
            self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")
            self.assertEqual(
                (self.root / "chainman.lock").read_text().strip(),
                old_revision,
            )
            candidates = list(self.update_cache.glob("candidate.*"))
            self.assertEqual(len(candidates), 1)
            candidate = candidates[0] / "candidate"
            (candidate / ".cache/accept-runtime").touch()
            # Rename and move the public branch while qualification is retained.
            subprocess.run(
                [
                    "git",
                    "--git-dir=" + str(remote),
                    "fetch",
                    str(self.repositories[old_revision]),
                    old_revision,
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    "git",
                    "--git-dir=" + str(remote),
                    "update-ref",
                    "refs/heads/renamed-default",
                    old_revision,
                ],
                check=True,
            )
            subprocess.run(
                [
                    "git",
                    "--git-dir=" + str(remote),
                    "symbolic-ref",
                    "HEAD",
                    "refs/heads/renamed-default",
                ],
                check=True,
            )
            result = self.run_bootstrap(action, f"resume={candidates[0]}", timeout=600)
            self.assertNotIn("fixture phase: resolve", result.stderr)
        accepted = json.loads(result.stdout)
        self.assertEqual(
            accepted["verification"],
            "skipped" if no_verify else "forced" if reject and force else "passed",
        )
        self.assertEqual(
            set(accepted["changed"]),
            {"chainman.lock"}
            | ({"dependency.lock"} if action == "deps-update" else set()),
        )
        self.assertEqual(accepted["commit"], self.lifecycle_git("rev-parse", "HEAD"))
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD^"), before)
        self.assertEqual(self.lifecycle_git("status", "--porcelain"), "")
        self.assertEqual((self.root / "chainman.lock").read_text().strip(), revision)
        self.assertEqual((self.root / "justfile").read_bytes(), bootstrap_before)
        new_path = Path(
            self.run_bootstrap(
                "exec", "--profile", "host", "--", "python3", "-c", probe
            ).stdout.strip()
        )
        self.assertNotEqual(old_path, new_path)
        self.assertEqual((old_path / "VERSION").read_text(), "0.1.0\n")
        self.assertEqual((new_path / "VERSION").read_text(), "0.1.0\n")
        if no_verify:
            self.assertNotIn("fixture runtime verification rejected", result.stderr)
            self.assertNotIn("fixture phase: verify", result.stderr)
        self.assertIn(
            "--no-verify"
            if no_verify
            else "fixture runtime verification rejected"
            if reject and force
            else "fixture phase: verify",
            result.stderr,
        )
        self.assertEqual(list(self.update_cache.glob("candidate.*")), [])

    def schema_three_recovery(self, mode):
        self.use_real_runtime()
        config = self.root / "chainman.toml"
        config.write_text(
            'schema=3\n[project]\ndefault_profile="host"\n[tasks.probe]\nservices=["worker"]\ncommands=[["true"]]\n[services.worker]\ncommand=["sleep","600"]\nshutdown_seconds=2\n'
        )
        cache = tempfile.TemporaryDirectory(prefix="chainman recovery host state ")
        self.addCleanup(cache.cleanup)
        env = dict(
            self.env,
            CHAINMAN_MODE=mode,
            XDG_CACHE_HOME=str(Path(cache.name).resolve()),
        )
        if mode == "container-nix":
            env["CHAINMAN_CONTAINER_ENGINE"] = os.environ["CHAINMAN_TEST_CONTAINER"]
        try:
            self.run_bootstrap("services-up", "probe", env=env)
            with config.open("a") as stream:
                stream.write('\n[templates.tasks.invalid]\nextends="missing"\n')
            self.assertNotEqual(
                self.run_bootstrap(
                    "config", "validate", env=env, check=False
                ).returncode,
                0,
            )
            status = json.loads(self.run_bootstrap("services-status", env=env).stdout)
            self.assertTrue(status["running"])
            config.write_text("not valid TOML [")
            self.run_bootstrap("services-logs", env=env)
            self.run_bootstrap("services-stop", env=env)
            status = json.loads(self.run_bootstrap("services-status", env=env).stdout)
            self.assertFalse(status["running"])
        finally:
            self.run_bootstrap("services-stop", env=env)

    def test_schema_three_host_recovery_ignores_broken_templates(self):
        self.schema_three_recovery("host-nix")

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "requires real container engine",
    )
    def test_schema_three_container_recovery_ignores_broken_templates(self):
        self.schema_three_recovery("container-nix")

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "requires real container engine",
    )
    def test_external_sources_full_container_lifecycle_uses_one_canonical_inventory(
        self,
    ):
        self.use_real_runtime()
        temporary = tempfile.TemporaryDirectory(prefix="chainman external lifecycle ")
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        web, common, unused, replacement = [
            base / name
            for name in (
                "web source",
                "common source",
                "unused setup source",
                "replacement source",
            )
        ]
        for tree in (web, common, unused, replacement):
            tree.mkdir()
            (tree / "input.lock").write_text(tree.name)
            (tree / "artifact").write_text("fixture installed")
        alias = base / "selected web alias"
        alias.symlink_to(web, target_is_directory=True)
        nested_exec = (
            "import os; from pathlib import Path; "
            "Path(os.environ['FIXTURE_WEB'], 'nested-exec').write_text(os.getcwd())"
        )
        nested_task = (
            "import os; from pathlib import Path; "
            "Path('nested-task').write_text(os.getcwd())"
        )
        service = (
            "import json,os,subprocess,time; from pathlib import Path; "
            "Path('selection.json').write_text(json.dumps(dict(cwd=os.getcwd(),"
            "web=os.environ['FIXTURE_WEB'],common=os.environ['FIXTURE_COMMON'],"
            "unused=os.environ['FIXTURE_UNUSED']))); "
            "root=Path(os.environ['CHAINMAN_ROOT']); "
            "nested_env=dict(os.environ,XDG_CACHE_HOME=str(root/'.cache/nested Git cache')); "
            "launcher=str(root/'scripts/chainman.sh'); "
            f"subprocess.run([launcher,'exec','--','python3','-c',{nested_exec!r}],env=nested_env,check=True,close_fds=False); "
            "subprocess.run([launcher,'run','nested'],env=nested_env,check=True,close_fds=False); "
            "Path('ready').touch(); time.sleep(600)"
        )
        install = [
            "python3",
            "-c",
            "from pathlib import Path; Path('artifact').write_text('installed by managed setup')",
        ]
        config = 'schema=3\n[project]\ndefault_profile="host"\n[profiles.host]\nruntime_profile="bootstrap"\n'
        for name, variable in (
            ("web", "FIXTURE_WEB"),
            ("common", "FIXTURE_COMMON"),
            ("unused", "FIXTURE_UNUSED"),
        ):
            config += (
                f'\n[setup.{name}]\nsource_root_env="{variable}"\ninputs=["input.lock"]\nartifacts=["artifact"]\ncommands='
                + json.dumps([install])
                + "\n"
            )
            if name == "web":
                config += 'depends_on=["common"]\n'
        config += (
            '\n[services.web]\nsource_root_env="FIXTURE_WEB"\nsetup=["web"]\ncommand='
            + json.dumps(["python3", "-c", service])
            + "\nshutdown_seconds=2\nshutdown_command="
            + json.dumps(
                [
                    "python3",
                    "-c",
                    "from pathlib import Path; Path('checkpoint').write_text('drained')",
                ]
            )
            + "\nreadiness={command="
            + json.dumps(
                [
                    "python3",
                    "-c",
                    "from pathlib import Path; assert Path('ready').exists()",
                ]
            )
            # The service runs two nested containerized launcher entries before
            # it is ready; allow their cold startup within the readiness window.
            + ',period_seconds=1,timeout_seconds=2,failure_threshold=180}\n[tasks.dev]\nservices=["web"]\nwait_for_services=true\n'
            + '\n[tasks.nested]\nsource_root_env="FIXTURE_WEB"\ncommands='
            + json.dumps([["python3", "-c", nested_task]])
            + "\n"
        )
        (self.root / "chainman.toml").write_text(config)
        environment = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_SETUP="auto",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            FIXTURE_WEB=str(alias),
            FIXTURE_COMMON=str(common),
            FIXTURE_UNUSED=str(unused),
            XDG_CACHE_HOME=str(base / "host cache"),
        )
        # The unpublished fixture pin must also be available to the checked-in
        # public launcher inside the service's consumer mount.
        self.prepare_cache(
            dict(environment, XDG_CACHE_HOME=str(self.root / ".cache/nested Git cache"))
        )
        try:
            for expected in (web, replacement):
                self.run_bootstrap("services-up", "dev", env=environment, timeout=300)
                self.assertEqual(
                    json.loads((expected / "selection.json").read_text()),
                    {
                        "cwd": str(expected),
                        "web": str(expected),
                        "common": str(common),
                        "unused": str(unused),
                    },
                )
                self.assertEqual((expected / "nested-exec").read_text(), str(self.root))
                self.assertEqual((expected / "nested-task").read_text(), str(expected))
                self.assertEqual(
                    (common / "artifact").read_text(), "installed by managed setup"
                )
                (expected / "hot-source-edit").write_text(
                    "keep probes and shutdown admitted"
                )
                status = json.loads(
                    self.run_bootstrap("services-status", env=environment).stdout
                )
                self.assertTrue(status["running"])
                self.assertTrue(
                    any(
                        p["name"] == "web" and p["is_running"]
                        for p in status["services"]
                    )
                )
                self.run_bootstrap("services-stop", env=environment)
                self.assertEqual((expected / "checkpoint").read_text(), "drained")
                if expected == web:
                    alias.unlink()
                    alias.symlink_to(replacement, target_is_directory=True)
        finally:
            self.run_bootstrap("services-stop", env=environment)

    def test_schema_three_actual_host_compilation_and_command(self):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n[templates.tasks.base]\ncommands=[["printf", "composed-command"]]\n[tasks.probe]\nextends="base"\n'
        )
        result = self.run_bootstrap("config", "validate")
        self.assertEqual(
            json.loads(result.stdout),
            {
                "schema": 1,
                "configuration_schema": 3,
                "valid": True,
                "files": ["chainman.toml"],
            },
        )
        self.assertEqual(self.run_bootstrap("run", "probe").stdout, "composed-command")

    def service_profile_preparation_smoke(self, *, container=False):
        self.use_real_runtime()
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        environment = dict(self.env)
        if container:
            environment.update(
                CHAINMAN_MODE="container-nix",
                CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
                CHAINMAN_NIX_VOLUME=os.environ.get(
                    "CHAINMAN_TEST_WARM_VOLUME", self.test_volume
                ),
            )
        (self.root / "worker.py").write_text("""import http.server,os
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")
http.server.HTTPServer(("0.0.0.0",int(os.environ["FIXTURE_SERVICE_PORT"])),Handler).serve_forever()
""")
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
            '[profiles.service]\nruntime_profile="bootstrap"\n'
            f'transport={{ports=["127.0.0.1:{port}:8080"]}}\n'
            '[tasks.check]\nservices=["worker"]\ncommands=[["python3","-c","print(\'profile service ready\')"]]\n'
            '[services.worker]\nprofile="service"\ncommand=["python3","worker.py"]\nshutdown_seconds=2\n'
            f'environment={{FIXTURE_SERVICE_PORT="{8080 if container else port}"}}\n'
            f'[services.worker.readiness]\nhttp_get={{port={port},path="/",body="OK"}}\n'
            "period_seconds=1\ntimeout_seconds=2\nfailure_threshold=30\n"
        )
        self.addCleanup(
            lambda: self.run_bootstrap("services-stop", env=environment, check=False)
        )
        result = self.run_bootstrap("run", "check", env=environment, timeout=300)
        self.assertEqual(result.stdout.strip(), "profile service ready")

    def test_host_service_profile_preparation_smoke(self):
        self.service_profile_preparation_smoke()

    def test_host_container_engine_survives_isolated_runtime_handoff(self):
        runtime = self.use_real_runtime()
        # Exercise the real public entry, Nix bootstrap and storage re-entry.
        # Record its native-export boundary without starting any containers.
        with (runtime / "scripts/services.py").open("a") as stream:
            stream.write("""
def export(root, arguments):
    import json, os
    destination = Path(arguments[0])
    (root / 'engine-observation.json').write_text(json.dumps({
        'engine': arguments[3], 'path': os.environ['PATH']}))
    controller = destination / 'chainman-control'
    controller.write_text('#!/bin/sh\\nexit 0\\n')
    controller.chmod(0o755)
    (destination / 'plan.json').write_text('{}')
    return 0
""")
        self.pin_runtime(runtime)
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
            '[tasks.check]\nservices=["fixture"]\ncommands=[["true"]]\n'
            "[services.fixture]\n"
            'container={image="neutral.invalid/fixture@sha256:' + "a" * 64 + '"}\n'
            'readiness={command=["true"]}\n'
        )
        tools = self.root / "host container tools with spaces"
        tools.mkdir()
        for name in ("docker", "podman", "python3"):
            executable = tools / name
            executable.write_text(
                "#!/bin/sh\n"
                + "touch "
                + shlex.quote(str(self.root / "host-tool-executed"))
                + "\n"
                + "exit 97\n"
            )
            executable.chmod(0o755)
        environment = dict(self.env, PATH=str(tools) + os.pathsep + self.env["PATH"])
        for selection, expected in (("", "docker"), ("podman", "podman")):
            with self.subTest(selection=selection or "auto"):
                result = self.run_bootstrap(
                    "run",
                    "check",
                    env=dict(environment, CHAINMAN_CONTAINER_ENGINE=selection),
                )
                self.assertEqual(result.returncode, 0)
                observed = json.loads(
                    (self.root / "engine-observation.json").read_text()
                )
                self.assertEqual(observed["engine"], str(tools / expected))
                self.assertNotIn(str(tools), observed["path"].split(os.pathsep))
                self.assertFalse((self.root / "host-tool-executed").exists())
        # An older launcher may already have dropped host PATH before selecting
        # the updated runtime. Its ordinary explicit selector must still work.
        self.run_bootstrap(
            "run",
            "check",
            env=dict(self.env, CHAINMAN_CONTAINER_ENGINE=str(tools / "docker")),
        )
        observed = json.loads((self.root / "engine-observation.json").read_text())
        self.assertEqual(observed["engine"], str(tools / "docker"))
        self.assertNotIn(str(tools), observed["path"].split(os.pathsep))
        self.assertFalse((self.root / "host-tool-executed").exists())
        for path in (tools / "python3", tools / "missing" / "docker"):
            with self.subTest(invalid_executable=path):
                rejected = self.run_bootstrap(
                    "run",
                    "check",
                    check=False,
                    env=dict(environment, CHAINMAN_CONTAINER_ENGINE=str(path)),
                )
                self.assertNotEqual(rejected.returncode, 0)
                self.assertFalse((self.root / "host-tool-executed").exists())
        (tools / "podman").unlink()
        # The runner may have its own Podman. Make this absence case explicit
        # while keeping the fake Docker available to detect an invalid fallback.
        missing_path = os.pathsep.join(
            directory
            for directory in environment["PATH"].split(os.pathsep)
            if shutil.which("podman", path=directory) is None
        )
        self.assertIsNone(shutil.which("podman", path=missing_path))
        self.assertEqual(
            shutil.which("docker", path=missing_path), str(tools / "docker")
        )
        self.run_bootstrap(
            "run",
            "check",
            env=dict(
                environment,
                PATH=missing_path,
                CHAINMAN_CONTAINER_ENGINE="podman",
            ),
        )
        observed = json.loads((self.root / "engine-observation.json").read_text())
        self.assertEqual(
            observed["engine"], "", "Explicit Podman must not select Docker"
        )

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "select an available real container engine",
    )
    def test_host_container_service_survives_isolated_runtime_handoff(self):
        self.use_real_runtime()
        image = (SOURCE / "nix/container-image.txt").read_text().strip()
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
            '[profiles.host]\nruntime_profile="bootstrap"\n'
            '[tasks.check]\nservices=["fixture"]\n'
            'commands=[["printf","host container client ready\\n"]]\n'
            "[services.fixture]\nshutdown_seconds=2\n"
            + "container={image="
            + json.dumps(image)
            + ',command=["sleep","120"]}\n'
            + 'readiness={command=["true"],period_seconds=1,timeout_seconds=2,failure_threshold=30}\n'
        )
        environment = dict(
            self.env, CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"]
        )
        self.addCleanup(
            lambda: self.run_bootstrap("services-stop", env=environment, check=False)
        )
        result = self.run_bootstrap("run", "check", env=environment, timeout=300)
        self.assertEqual(result.stdout.strip(), "host container client ready")

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_container_service_profile_preparation_smoke(self):
        self.service_profile_preparation_smoke(container=True)

    def setup_readiness_smoke(self, *, container=False):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="host"
[setup.fixture]
inputs=["input.txt"]
artifacts=["ready"]
commands=[["sh","-c","cp input.txt ready"]]
readiness={command=["sh","-c","cmp input.txt ready"],timeout_seconds=5}
[tasks.check]
setup=["fixture"]
commands=[["cat","ready"]]
""")
        (self.root / "input.txt").write_text("ready\n")
        env = dict(self.env, CHAINMAN_SETUP="error")
        if container:
            env.update(
                CHAINMAN_MODE="container-nix",
                CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
                CHAINMAN_NIX_VOLUME=os.environ.get(
                    "CHAINMAN_TEST_WARM_VOLUME", self.test_volume
                ),
            )
        denied = self.run_bootstrap("run", "check", env=env, check=False)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(
            "just chainman setup fixture",
            denied.stderr,
            f"bootstrap exited {denied.returncode}: {denied.stdout!r} {denied.stderr!r}",
        )
        self.assertFalse((self.root / "ready").exists())
        self.run_bootstrap("setup", env=env)
        self.assertEqual(self.run_bootstrap("run", "check", env=env).stdout, "ready\n")
        (self.root / "ready").write_text("damaged\n")
        self.assertNotEqual(
            self.run_bootstrap("setup-status", env=env, check=False).returncode, 0
        )
        self.run_bootstrap("setup", env=env)
        self.assertEqual(self.run_bootstrap("run", "check", env=env).stdout, "ready\n")

    def test_host_setup_readiness_smoke(self):
        self.setup_readiness_smoke()

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_container_setup_readiness_smoke(self):
        self.setup_readiness_smoke(container=True)

    def nested_readiness_smoke(self, *, container=False):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="default"
[profiles.default]
runtime_profile="core"
[setup.fixture]
inputs=["input.txt"]
artifacts=["ready"]
commands=[["sh","-c","cp input.txt ready"]]
[tasks.check]
setup=["fixture"]
commands=[["cat","ready"]]
[tasks.parent]
setup=["fixture"]
commands=[["just","chainman","run","check"]]
""")
        (self.root / "input.txt").write_text("ready\n")
        env = dict(self.env, CHAINMAN_SETUP="error")
        if container:
            env.update(
                CHAINMAN_MODE="container-nix",
                CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
                CHAINMAN_NIX_VOLUME=os.environ.get(
                    "CHAINMAN_TEST_WARM_VOLUME", self.test_volume
                ),
            )
            # The fixture commit is intentionally unpublished. Make its Git
            # objects available to the public bootstrap inside the project mount;
            # a container cannot see the outer test runner's download cache.
            nested_cache = self.root / ".cache/nested Git cache"
            self.prepare_cache(dict(env, XDG_CACHE_HOME=str(nested_cache)))
            config = self.root / "chainman.toml"
            config.write_text(
                config.read_text()
                + "\n[environment.values]\nXDG_CACHE_HOME="
                + json.dumps(str(nested_cache))
                + "\n"
            )
        entry = "exec just chainman run check"
        denied = self.run_bootstrap(
            "exec", "--", "sh", "-c", entry, env=env, check=False
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("just chainman setup fixture", denied.stderr)
        self.assertFalse((self.root / "ready").exists())
        self.run_bootstrap("setup", env=env)
        stamp = self.root / ".cache/toolchain/setup-groups/fixture.json"
        before = stamp.read_bytes()
        result = self.run_bootstrap("exec", "--", "sh", "-c", entry, env=env)
        self.assertEqual(result.stdout, "ready\n")
        self.assertEqual(stamp.read_bytes(), before)
        result = self.run_bootstrap("run", "parent", env=env)
        self.assertEqual(result.stdout, "ready\n")
        self.assertEqual(stamp.read_bytes(), before)
        status = self.run_bootstrap("setup-status", env=env)
        self.assertTrue(json.loads(status.stdout)["current"])
        rejected = self.run_bootstrap(
            "exec",
            "--",
            "sh",
            "-c",
            'export CHAINMAN_RUNTIME="$PWD"; exec just chainman run check',
            env=env,
            check=False,
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("requires an immutable Nix-store runtime", rejected.stderr)
        foreign = self.root / "foreign-runtime/scripts"
        foreign.mkdir(parents=True)
        (foreign / "reentry.py").write_text(
            "from pathlib import Path; Path('unchecked-runtime-ran').touch()"
        )
        rejected = self.run_bootstrap(
            "exec",
            "--",
            "sh",
            "-c",
            "CHAINMAN_RUNTIME=$(nix --extra-experimental-features nix-command store add-path "
            "--name chainman-source foreign-runtime); export CHAINMAN_RUNTIME; "
            "exec just chainman run check",
            env=env,
            check=False,
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("runtime differs from the verified Git source", rejected.stderr)
        self.assertFalse((self.root / "unchecked-runtime-ran").exists())
        self.assertEqual(stamp.read_bytes(), before)
        (self.root / "input.txt").write_text("changed\n")
        denied = self.run_bootstrap(
            "exec", "--", "sh", "-c", entry, env=env, check=False
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("setup:input.txt", denied.stderr)

    def scratch_run_smoke(self, *, container=False):
        self.use_real_runtime()
        self.write_lock()
        cache = Path(self.shared.name).resolve() / "scratch cache"
        self.env["XDG_CACHE_HOME"] = str(cache)
        store = cache / "chainman/updates/v1"
        self.addCleanup(shutil.rmtree, store, ignore_errors=True)
        env = dict(self.env, CHAINMAN_SETUP="auto")
        if container:
            env.update(
                CHAINMAN_MODE="container-nix",
                CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
                CHAINMAN_NIX_VOLUME=os.environ.get(
                    "CHAINMAN_TEST_WARM_VOLUME", self.test_volume
                ),
            )
        (self.root / ".gitignore").write_text(
            ".cache/\nreal-runtime/\nignored.txt\nout/\n"
        )
        (self.root / "report.sh").write_text(
            "#!/bin/sh\n"
            "printf '%s|%s|%s|%s|%s\\n' \"$(cat state.txt)\" "
            '"$(if [ -e ignored.txt ]; then echo leaked; else echo clean; fi)" '
            '"${GIVEN:-unset}" "${CHAINMAN_SCRATCH_ACTIVE:-}" "$*"\n'
            'if [ -n "${CHAINMAN_SCRATCH_OUTPUT:-}" ]; then pwd > "$CHAINMAN_SCRATCH_OUTPUT/copy"; fi\n'
            'exit "${EXIT_WITH:-0}"\n'
        )
        (self.root / "state.txt").write_text("committed\n")
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="default"
[profiles.default]
runtime_profile="core"
[tasks.report]
commands=[["sh","report.sh"]]
[tasks.parent]
scratch_runs=true
commands=[["sh","-c","exec just chainman scratch-run --env GIVEN=given --output out report -- a 'b c'"]]
[tasks.failing]
scratch_runs=true
commands=[["sh","-c","exec just chainman scratch-run --env EXIT_WITH=3 report"]]
[tasks.recursive]
scratch_runs=true
commands=[["sh","-c","exec just chainman scratch-run parent"]]
[tasks.unopted]
commands=[["sh","-c","exec just chainman scratch-run report"]]
""")
        self.lifecycle_git("init", "-b", "main")
        self.lifecycle_git("config", "user.name", "Fixture")
        self.lifecycle_git("config", "user.email", "fixture@example.invalid")
        self.lifecycle_git("config", "commit.gpgsign", "false")
        self.lifecycle_git("config", "core.hooksPath", "/dev/null")
        self.lifecycle_git("add", ".")
        self.lifecycle_git("commit", "-qm", "Scratch fixture")
        head = self.lifecycle_git("rev-parse", "HEAD")
        (self.root / "state.txt").write_text("working\n")
        (self.root / "ignored.txt").write_text("ignored\n")
        if container:
            # The fixture commit is intentionally unpublished. Nested entry in
            # the container needs its Git objects inside the project mount. Keep
            # this uncommitted: a --committed copy runs in its own container,
            # which cannot see the original project.
            nested_cache = self.root / ".cache/nested Git cache"
            self.prepare_cache(dict(env, XDG_CACHE_HOME=str(nested_cache)))
            config = self.root / "chainman.toml"
            config.write_text(
                config.read_text()
                + "\n[environment.values]\nXDG_CACHE_HOME="
                + json.dumps(str(nested_cache))
                + "\n"
            )

        result = self.run_bootstrap("run", "parent", env=env, timeout=900)
        self.assertEqual(result.stdout, "working|clean|given|1|a b c\n")
        copy = Path((self.root / "out/copy").read_text().strip())
        self.assertTrue(copy.is_relative_to(store))
        self.assertFalse(copy.exists())
        # The caller's repository and its uncommitted work are untouched.
        self.assertEqual(self.lifecycle_git("rev-parse", "HEAD"), head)
        self.assertEqual((self.root / "state.txt").read_text(), "working\n")

        failed = self.run_bootstrap("run", "failing", env=env, check=False, timeout=900)
        self.assertEqual(failed.returncode, 3, failed.stderr)
        retained = re.search(
            r"scratch copy retained at (.+) \(exit 3\);", failed.stderr
        )
        self.assertIsNotNone(retained, failed.stderr)
        self.assertTrue(Path(retained.group(1)).is_dir())
        status = json.loads(self.run_bootstrap("update-cache-status", env=env).stdout)
        kinds = {entry["kind"] for entry in status["transactions"]}
        self.assertEqual(kinds, {"scratch"})
        self.run_bootstrap("update-cache-prune", "--all", env=env)
        self.assertFalse(Path(retained.group(1)).exists())

        committed = self.run_bootstrap(
            "scratch-run", "--committed", "report", "--", "x", env=env, timeout=900
        )
        self.assertEqual(committed.stdout, "committed|clean|unset|1|x\n")

        for task, message in (
            ("unopted", "declare scratch_runs = true"),
            ("recursive", "cannot start another scratch run"),
        ):
            with self.subTest(task=task):
                refused = self.run_bootstrap(
                    "run", task, env=env, check=False, timeout=900
                )
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(message, refused.stderr)
        self.run_bootstrap("update-cache-prune", "--all", env=env)
        self.assertEqual(list(store.glob("scratch.*")), [])

    def test_host_scratch_run_smoke(self):
        self.scratch_run_smoke()

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_container_scratch_run_smoke(self):
        self.scratch_run_smoke(container=True)

    def test_nested_entry_through_a_wrapper_that_closes_descriptors(self):
        # Node, pnpm and Python's subprocess pass only stdio to children but
        # keep the environment, so lease advertisements name closed numbers.
        self.use_real_runtime()
        self.write_lock()
        cache = Path(self.shared.name).resolve() / "wrapper cache"
        self.env["XDG_CACHE_HOME"] = str(cache)
        self.addCleanup(
            shutil.rmtree, cache / "chainman/updates/v1", ignore_errors=True
        )
        env = dict(self.env, CHAINMAN_SETUP="auto")
        wrapper = (
            "import subprocess, sys; "
            "sys.exit(subprocess.run(['just', 'chainman', *sys.argv[1:]]).returncode)"
        )
        (self.root / ".gitignore").write_text(".cache/\nreal-runtime/\n")
        (self.root / "chainman.toml").write_text(f"""schema=3
[project]
default_profile="default"
[profiles.default]
runtime_profile="core"
[tasks.report]
commands=[["sh","-c","echo copied"]]
[tasks.exec]
commands=[["python3","-c",{json.dumps(wrapper)},"exec","--","echo","nested"]]
[tasks.scratch]
scratch_runs=true
commands=[["python3","-c",{json.dumps(wrapper)},"scratch-run","report"]]
""")
        self.lifecycle_git("init", "-b", "main")
        self.lifecycle_git("config", "user.name", "Fixture")
        self.lifecycle_git("config", "user.email", "fixture@example.invalid")
        self.lifecycle_git("config", "commit.gpgsign", "false")
        self.lifecycle_git("config", "core.hooksPath", "/dev/null")
        self.lifecycle_git("add", ".")
        self.lifecycle_git("commit", "-qm", "Wrapper fixture")
        for task, expected in (("exec", "nested\n"), ("scratch", "copied\n")):
            with self.subTest(task=task):
                result = self.run_bootstrap("run", task, env=env, timeout=900)
                self.assertEqual(result.stdout, expected)

    def test_host_nested_readiness_smoke(self):
        self.nested_readiness_smoke()

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_container_nested_readiness_smoke(self):
        self.nested_readiness_smoke(container=True)

    def preview_port_smoke(self, *, container=False):
        self.use_real_runtime()
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        (self.root / "chainman.toml").write_text("""schema=3
[project]
default_profile="core"
[environment]
pass=["PREVIEW_PORT"]
[environment.defaults]
PREVIEW_PORT="4321"
[tasks.preview]
commands=[["sh","-c","exec python3 -m http.server \\"$PREVIEW_PORT\\" --bind 0.0.0.0"]]
cleanup_children=true
shutdown_seconds=2
transport={ports=["127.0.0.1:{env:PREVIEW_PORT}:{env:PREVIEW_PORT}"]}
""")
        env = dict(self.env, PREVIEW_PORT=str(port))
        if container:
            # This lane qualifies publication and engine interruption, which do
            # not require compiling a native controller in a cold container store.
            # Native child containment is exercised by the host lane and native tests.
            config = self.root / "chainman.toml"
            config.write_text(
                config.read_text().replace(
                    "cleanup_children=true", "cleanup_children=false"
                )
            )
            env.update(
                CHAINMAN_MODE="container-nix",
                CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
                CHAINMAN_NIX_VOLUME=os.environ.get(
                    "CHAINMAN_TEST_WARM_VOLUME", self.test_volume
                ),
            )
        else:
            config = self.root / "chainman.toml"
            config.write_text(
                config.read_text() + "\n[tasks.prepare_preview_controller]\n"
                'commands=[["python3","-c","pass"]]\n'
                "cleanup_children=true\nshutdown_seconds=2\n"
            )
        self.prepare_cache(env)
        if not container:
            # Qualify cold native-controller construction before measuring the
            # preview server's unchanged connection-readiness deadline.
            self.run_bootstrap(
                "run", "prepare_preview_controller", env=env, timeout=600
            )
        log = self.root / "preview-output"
        with log.open("w") as output:
            child = subprocess.Popen(
                [str(self.launcher), "run", "preview"],
                env=env,
                stdout=output,
                stderr=output,
                start_new_session=True,
            )
        try:
            deadline = time.monotonic() + 60
            while True:
                self.assertIsNone(child.poll(), log.read_text())
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}", timeout=1
                    ) as response:
                        self.assertEqual(response.status, 200)
                    break
                except OSError:
                    self.assertLess(time.monotonic(), deadline, log.read_text())
                    time.sleep(0.1)
            os.killpg(child.pid, signal.SIGINT)
            child.wait(timeout=15)
            with socket.socket() as released:
                released.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    released.bind(("127.0.0.1", port))
                except OSError as error:
                    error.add_note(log.read_text())
                    raise
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)
                child.wait(timeout=15)

    def test_host_preview_port_and_interruption(self):
        self.preview_port_smoke()

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_container_preview_port_and_interruption(self):
        self.preview_port_smoke(container=True)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "set CHAINMAN_TEST_CONTAINER to execute the real container engine",
    )
    def test_schema_three_inherited_mount_uses_verified_compiler(self):
        self.use_real_runtime()
        outside = tempfile.TemporaryDirectory(prefix="chainman composed mount ")
        self.addCleanup(outside.cleanup)
        sdk = Path(outside.name).resolve() / "literal $(never-executed) SDK"
        sdk.write_text("composed SDK")
        program = "import os,pathlib; p=pathlib.Path(os.environ['DEMO_SDK_FILE']); print(p.read_text());\ntry: p.write_text('wrong')\nexcept OSError as e: assert e.errno == 30\nelse: raise AssertionError('mount was writable')"
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n[environment]\npass=["DEMO_SDK_FILE"]\n[templates.tasks.base]\ncommands=[["python3", "-c", '
            + json.dumps(program)
            + ']]\n[templates.tasks.base.transport]\nmounts=[{source_env="DEMO_SDK_FILE"}]\n[tasks.probe]\nextends="base"\n'
        )
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            DEMO_SDK_FILE=str(sdk),
        )
        result = self.run_bootstrap("run", "probe", env=env)
        self.assertEqual(result.stdout.strip(), "composed SDK")
        self.assertEqual(sdk.read_text(), "composed SDK")
        missing = dict(env)
        missing.pop("DEMO_SDK_FILE")
        result = self.run_bootstrap("run", "probe", env=missing, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unset", result.stderr)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_scoped_profile_transport_real_container(self):
        self.use_real_runtime()
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        outside = tempfile.TemporaryDirectory(prefix="chainman private scope ")
        self.addCleanup(outside.cleanup)
        key = Path(outside.name).resolve() / "key with spaces"
        key.write_text("neutral credential")
        installer = "from pathlib import Path; assert not Path('/fixture-key').exists(); Path('ready').touch()"
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n[profiles.private]\nruntime_profile="bootstrap"\nentry_setup=["prepare"]\n'
            f'transport={{ports=["127.0.0.1:{port}:80"],mounts=[{{source_env="DEMO_KEY",target="/fixture-key"}},{{source_env="DEMO_ABSENT",target="/absent",optional=true}}]}}\n'
            '[setup.prepare]\nprofile="host"\ncommands=[["python3","-c",'
            + json.dumps(installer)
            + ']]\ninputs=["chainman.toml"]\nartifacts=["ready"]\n'
        )
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            DEMO_KEY=str(key),
        )
        code = "import pathlib,sys; assert pathlib.Path('/fixture-key').read_text() == 'neutral credential'; assert not pathlib.Path('/absent').exists(); print(repr(sys.argv[1:])); print(sys.stdin.read()); sys.exit(23)"
        self.prepare_cache(env)
        # Invalid explicit options fail before the profile's installer runs.
        options = Path(outside.name) / "options"
        for mapping in ("127.0.0.1:99999:80", "127.0.0.1:80:not-a-port"):
            options.write_text("--publish\n" + mapping + "\n")
            rejected = self.run_bootstrap(
                "exec",
                "--profile",
                "private",
                "true",
                check=False,
                env=dict(env, CHAINMAN_CONTAINER_OPTIONS_FILE=str(options)),
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("Published ports", rejected.stderr)
            self.assertFalse((self.root / "ready").exists())
        options.write_text(
            f"--publish\n127.0.0.1:{port}:00080/tcp\n--publish\n127.0.0.1:{port}:80\n"
        )
        result = subprocess.run(
            [
                str(self.launcher),
                "exec",
                "--profile",
                "private",
                "python3",
                "-c",
                code,
                "two words",
                "$(false)",
                "",
            ],
            input="literal input",
            env=dict(env, CHAINMAN_CONTAINER_OPTIONS_FILE=str(options)),
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assertIn("['two words', '$(false)', '']", result.stdout)
        self.assertIn("literal input", result.stdout)
        self.assertTrue((self.root / "ready").exists())
        plain = self.run_bootstrap(
            "exec",
            "python3",
            "-c",
            "import pathlib; assert not pathlib.Path('/fixture-key').exists()",
            env=env,
        )
        self.assertEqual(plain.returncode, 0)
        inspection = self.run_bootstrap(
            "explain", "--profile", "private", "--json", env=env
        )
        access = json.loads(inspection.stdout)["transport"]
        self.assertEqual(access["mount_status_context"], "host filesystem unavailable")
        self.assertTrue(
            all(
                mount["status"] == "not checked on host"
                for layer in access["layers"]
                for mount in layer["mounts"]
            )
        )

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_interactive_container_prompts_before_credential_mounts(self):
        self.use_real_runtime()
        key = self.root / "neutral credential"
        key.write_text("fixture")
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
            '[profiles.private]\nruntime_profile="bootstrap"\nentry_setup=["prepare"]\n'
            'transport={mounts=[{source_env="DEMO_KEY",target="/fixture-key"}]}\n'
            '[setup.prepare]\nprofile="host"\ninputs=["chainman.lock"]\nartifacts=["ready"]\n'
            'commands=[["sh","-eu","-c","test ! -e /fixture-key; touch ready"]]\n'
        )
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_SETUP="prompt",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            DEMO_KEY=str(key),
        )
        for answer in (b"n\n", b"y\n"):
            with self.subTest(answer=answer):
                master, slave = pty.openpty()

                def terminal():
                    fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

                child = subprocess.Popen(
                    [
                        str(self.launcher),
                        "exec",
                        "--profile",
                        "private",
                        "--",
                        "sh",
                        "-eu",
                        "-c",
                        "test -f /fixture-key; touch executed",
                    ],
                    cwd=self.root,
                    env=env,
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    start_new_session=True,
                    preexec_fn=terminal,
                )
                os.close(slave)
                output = b""
                answered = False
                try:
                    deadline = time.monotonic() + 240
                    while time.monotonic() < deadline:
                        if select.select([master], [], [], 0.1)[0]:
                            try:
                                output += os.read(master, 65536)
                            except OSError:
                                break
                        if b"[Y/n]" in output and not answered:
                            self.assertFalse((self.root / "ready").exists())
                            os.write(master, answer)
                            answered = True
                        if child.poll() is not None:
                            break
                    self.assertTrue(answered, output.decode(errors="replace"))
                    status = child.wait(timeout=10)
                    accepted = answer == b"y\n"
                    self.assertEqual(
                        status == 0, accepted, output.decode(errors="replace")
                    )
                    self.assertEqual((self.root / "ready").exists(), accepted)
                    self.assertEqual((self.root / "executed").exists(), accepted)
                finally:
                    if child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=20)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait()
                    os.close(master)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER"), "requires container engine"
    )
    def test_x11_transport_real_container_helper(self):
        self.use_real_runtime()
        import struct

        socket_dir = Path("/tmp/.X11-unix")
        created = not socket_dir.exists()
        socket_dir.mkdir(exist_ok=True)
        if created:
            self.addCleanup(socket_dir.rmdir)
        server = socket.socket(socket.AF_UNIX)
        number = 10000 + os.getpid() % 40000
        socket_path = socket_dir / f"X{number}"
        server.bind(str(socket_path))
        self.addCleanup(socket_path.unlink)
        self.addCleanup(server.close)
        outside = tempfile.TemporaryDirectory(prefix="chainman display scope ")
        self.addCleanup(outside.cleanup)
        authority = Path(outside.name).resolve() / "authority"
        data = struct.pack("!H", 256)
        for item in (
            socket.gethostname().encode(),
            str(number).encode(),
            b"MIT-MAGIC-COOKIE-1",
            b"0123456789abcdef",
        ):
            data += struct.pack("!H", len(item)) + item
        authority.write_bytes(data)
        code = (
            "import os,pathlib,stat; a=pathlib.Path(os.environ['XAUTHORITY']); assert a.read_bytes()[:2] == bytes([255,255]); assert stat.S_IMODE(a.stat().st_mode)==384; assert not pathlib.Path("
            + repr(str(authority))
            + ").exists(); print('scoped display')"
        )
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n[environment]\npass=["DISPLAY","XAUTHORITY"]\n[tasks.probe]\ncommands=[["python3","-c",'
            + json.dumps(code)
            + ']]\ntransport={display="x11"}\n'
        )
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            DISPLAY=f":{number}",
            XAUTHORITY=str(authority),
        )
        result = self.run_bootstrap("run", "probe", env=env)
        self.assertEqual(result.stdout.strip(), "scoped display")
        self.assertEqual(authority.read_bytes(), data)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "set CHAINMAN_TEST_CONTAINER to execute the real container engine",
    )
    def test_owned_private_bridge_resolves_service_alias_without_host_exposure(self):
        engine = os.environ["CHAINMAN_TEST_CONTAINER"]

        def checked_engine(*args):
            result = run_captured([engine, *args], env=os.environ)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout.strip()

        key = hashlib.sha256(str(self.root).encode()).hexdigest()[:24]
        network, alias = "chainman-" + key, "cm-" + key
        network_id = checked_engine("network", "create", "--driver", "bridge", network)
        self.addCleanup(checked_engine, "network", "rm", network_id)
        image = (SOURCE / "nix/container-image.txt").read_text().strip()
        container_id = subprocess.check_output(
            [
                engine,
                "run",
                "--detach",
                "--network",
                network,
                "--network-alias",
                alias,
                "--user",
                "1000:1000",
                "--security-opt",
                "no-new-privileges",
                "--cap-drop",
                "ALL",
                image,
                "sleep",
                "120",
            ],
            text=True,
        ).strip()
        # stop can return before --rm finishes deleting an exited container.
        # Remove the fixture explicitly before removing its network (LIFO).
        self.addCleanup(checked_engine, "rm", container_id)
        self.addCleanup(checked_engine, "stop", "--time", "1", container_id)
        expected = json.loads(
            subprocess.check_output([engine, "inspect", container_id], text=True)
        )[0]["NetworkSettings"]["Networks"][network]["IPAddress"]
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=engine,
            CHAINMAN_CONTAINER_BRIDGE=network,
            CHAINMAN_FORWARD_ENV="DEMO_SERVICE_ALIAS",
            DEMO_SERVICE_ALIAS=alias,
        )
        result = self.run_bootstrap("--resolve-service", env=env)
        self.assertEqual(result.stdout.strip(), expected)
        self.assertEqual(self.records()[0]["cap_eff"], "0000000000000000")
        self.assertEqual(self.records()[0]["no_new_privs"], "1")

    def test_script_transport_preserves_code_and_literal_arguments(self):
        script = self.root / "recipe with spaces"
        body = "cat <<'EOF'\n$literal `data`\nEOF\n\n"
        script.write_text(body)
        argument = "a 'quote' $(not-a-command); *"
        self.run_bootstrap("script", "--profile", "host", str(script), argument)
        self.assertEqual(
            self.records()[0]["argv"][2:],
            [
                "exec",
                "--profile",
                "host",
                "--",
                "bash",
                "--noprofile",
                "--norc",
                "-eu",
                "-o",
                "pipefail",
                "-c",
                body,
                str(script),
                argument,
            ],
        )

    def test_script_transport_rejects_invalid_inputs_before_nix(self):
        script = self.root / "recipe"
        script.write_text("true\n")
        link = self.root / "linked recipe"
        link.symlink_to(script)
        for arguments in (
            (),
            ("--profile",),
            ("--profile", "", str(script)),
            (str(self.root / "missing"),),
            (str(self.root),),
            (str(link),),
        ):
            with self.subTest(arguments=arguments):
                result = self.run_bootstrap("script", *arguments, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn("script", result.stderr)
        self.assertEqual(self.records(), [])

    def test_explicit_temporary_base_survives_bootstrap_and_runtime_entry(self):
        private = self.root / "private temporary files"
        private.mkdir(mode=0o700)
        env = dict(self.env, TMPDIR=str(private))
        self.run_bootstrap("status", env=env)
        self.assertEqual(self.records()[0]["tmpdir"], str(private))

    def test_carriage_return_in_project_path_is_rejected_before_nix(self):
        directory = self.root / "project\rwith carriage return"
        scripts = directory / "scripts"
        scripts.mkdir(parents=True)
        launcher = scripts / "chainman.sh"
        shutil.copy2(SOURCE / "bootstrap/chainman.sh", launcher)
        shutil.copy2(SOURCE / "bootstrap/fetch.nix", scripts / "chainman-fetch.nix")
        result = subprocess.run(
            [str(launcher), "status"],
            check=False,
            cwd="/",
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Newlines are not supported", result.stderr)
        self.assertNotIn("Missing regular chainman.lock", result.stderr)
        self.assertFalse((directory / ".chainman").exists())

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") and os.getuid() == 0,
        "requires a real container engine inside the isolated root user namespace",
    )
    def test_real_root_container_uses_single_user_nix_without_extra_capabilities(self):
        host_temporary = self.root / "host temporary files"
        host_temporary.mkdir(mode=0o700)
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            TMPDIR=str(host_temporary),
        )
        self.run_bootstrap("status", env=env)
        record = self.records()[0]
        self.assertEqual(record["uid"], 0)
        self.assertEqual(
            record["nix_config"],
            "build-users-group =\nstore = daemon\nauto-optimise-store = true",
        )
        self.assertEqual(record["nix_store"], "daemon")
        self.assertEqual(record["container"], "1")
        self.assertFalse(record["tmpdir"].startswith(str(host_temporary)))
        self.assertEqual(int(record["cap_eff"], 16), 0)
        self.assertEqual(
            next(self.root.glob("record-*.json")).stat().st_uid, os.getuid()
        )

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "requires the selected real container engine",
    )
    def test_container_identity_preserves_caller_output_ownership(self):
        engine = os.environ["CHAINMAN_TEST_CONTAINER"]
        expected_uid = os.getuid()
        if engine == "docker":
            options = subprocess.check_output(
                [engine, "info", "--format", "{{json .SecurityOptions}}"], text=True
            )
            if "name=rootless" in json.loads(options):
                expected_uid = 0
        env = dict(
            self.env, CHAINMAN_MODE="container-nix", CHAINMAN_CONTAINER_ENGINE=engine
        )
        self.run_bootstrap("status", env=env)
        record = self.records()[0]
        self.assertEqual(record["uid"], expected_uid)
        self.assertEqual(record["nix_remote"], "daemon")
        self.assertEqual(record["nix_store"], "daemon")
        self.assertTrue(record["tmpdir"].startswith("/nix/tmp"))
        self.assertEqual(record["no_new_privs"], "1")
        self.assertEqual(int(record["cap_eff"], 16), 0)
        for path in self.root.glob("record-*.json"):
            self.assertEqual(path.stat().st_uid, os.getuid())
            self.assertEqual(path.stat().st_gid, os.getgid())

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") == "docker",
        "requires Docker for the capability-free UID-0 image regression",
    )
    def test_stock_image_builds_read_only_owned_outputs_without_capabilities(self):
        image = (SOURCE / "nix/container-image.txt").read_text().strip()
        # Keep Bash as the builder until chmod exits. Tail-executing coreutils
        # can close its log descriptors before process exit; Nix treats that EOF
        # as completion and kills a still-exiting builder, racing this fixture.
        command = """chmod 0555 /
mkdir -p "$HOME"
SHELL=$(readlink -f "$(command -v sh)")
export SHELL
nix --extra-experimental-features nix-command build --no-link --impure --print-out-paths --expr '
  derivation {
    name = "chainman-stock-nix-owned-output";
    system = builtins.currentSystem;
    builder = builtins.getEnv "SHELL";
    PATH = builtins.getEnv "PATH";
    args = [ "-eu" "-c" "mkdir -p $out/owned; echo fixture > $out/owned/value; chmod 0555 $out/owned $out; exit 0" ];
  }'
"""
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--user",
                "0:0",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--env",
                "NIX_CONFIG=build-users-group =",
                "--env",
                "HOME=/tmp/chainman-home",
                image,
                "sh",
                "-eu",
                "-c",
                command,
            ],
            text=True,
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.strip().startswith("/nix/store/"))

    def test_failed_docker_identity_probe_stops_before_container_execution(self):
        binary = self.root / "mock engine"
        binary.mkdir()
        docker = binary / "docker"
        docker.write_text(
            '#!/bin/sh\nif [ "$1" = info ]; then exit 17; fi\nprintf "unexpected run"\nexit 98\n'
        )
        docker.chmod(0o755)
        env = dict(
            self.env,
            PATH=str(binary) + os.pathsep + self.env["PATH"],
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE="docker",
        )
        result = self.run_bootstrap("status", env=env, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Cannot determine Docker daemon identity mapping", result.stderr)
        self.assertNotIn("unexpected run", result.stdout)
        self.assertFalse((self.root / ".chainman").exists())

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "requires the selected real container engine",
    )
    def test_container_preserves_nonexistent_nix_home_and_writable_mounts(self):
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            CHAINMAN_RELEASE_SIGNER_FINGERPRINT="A" * 64,
        )
        self.run_bootstrap("--home-purity", env=env)
        record = self.records()[0]
        self.assertEqual(record["release_fingerprint"], "A" * 64)
        self.assertTrue(record["nix_home_blocked"])
        self.assertFalse(record["root_writable"])
        self.assertEqual(record["tmp_mode"], 0o1777)
        if record["uid"] == 0:
            self.assertEqual(record["root_mode"], 0o555)
        self.assertEqual(record["no_new_privs"], "1")
        self.assertEqual(int(record["cap_eff"], 16), 0)
        for label in ("project", "home", "tmp", "nix", "downloads"):
            self.assertTrue(record[label + "_writable"], label)

    def test_core_entry_invalidates_an_inherited_external_profile_token(self):
        self.run_bootstrap(
            "status",
            env=dict(
                self.env,
                CHAINMAN_ACTIVE_PROFILE="native",
                CHAINMAN_ACTIVE_FINGERPRINT="unchanged-project-inputs",
            ),
        )
        record = self.records()[0]
        self.assertIsNone(record["active_profile"])
        self.assertIsNone(record["active_fingerprint"])

    def test_generated_starter_uses_its_own_flake(self):
        self.use_real_runtime()
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
        )
        destination = self.root / "new independent project"
        self.run_bootstrap(
            "exec",
            "--profile",
            "host",
            "--",
            "sh",
            "-eu",
            "-c",
            'exec python3 "$CHAINMAN_RUNTIME/scripts/example.py" "$1" "$2"',
            "sh",
            str(destination),
            self.lock,
        )
        result = run_captured(
            ["just", "--justfile", str(destination / "justfile"), "verify"],
            env=self.env,
            cwd=destination,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Example verification passed", result.stdout)
        self.assertEqual((destination / "chainman.lock").read_text(), self.lock + "\n")
        self.assertNotIn("chainman", (destination / "flake.nix").read_text().lower())

    def initializer_case(self, mode):
        runtime = self.use_real_runtime()
        checkout = self.root / "disposable initializer checkout"
        shutil.copytree(runtime, checkout)
        # Only transport is redirected. The bare repository, commit verification,
        # Nix import, selected generator, host Git commit and starter are real.
        if mode == "container-nix":
            shutil.copytree(self.repositories[self.lock], checkout / "fixture.git")
            # UID 0 has no DAC-override capability in the initializer container.
            for path in [
                checkout / "fixture.git",
                *(checkout / "fixture.git").rglob("*"),
            ]:
                path.chmod(0o755 if path.is_dir() else 0o644)
            repository = "file:///chainman/fixture.git"
        else:
            repository = self.repositories[self.lock].as_uri()
        resolver = checkout / "scripts/git_runtime.py"
        resolver.write_text(
            resolver.read_text().replace(
                'REPOSITORY = "https://github.com/chainmandev/chainman.git"',
                "REPOSITORY = " + json.dumps(repository),
            )
        )
        if mode == "container-nix":
            resolver.write_text(
                resolver.read_text().replace(
                    '"core.fsmonitor=false",',
                    '"core.fsmonitor=false", "-c", "safe.directory=/chainman/fixture.git",',
                )
            )
        destination = self.root / "initialized project with spaces"
        policy = self.root / "host Git policy"
        policy.write_text(
            "[user]\n name = Initializer fixture\n email = init@example.invalid\n[init]\n defaultBranch = project-start\n[commit]\n gpgsign = false\n"
        )
        env = dict(self.env, CHAINMAN_MODE=mode, GIT_CONFIG_GLOBAL=str(policy))
        if mode == "container-nix":
            env["CHAINMAN_CONTAINER_ENGINE"] = self.test_engine
        result = run_captured(
            [str(checkout / "scripts/init.sh"), str(destination)],
            cwd=self.root,
            env=env,
            timeout=600,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Setup and project verification have not been run", result.stdout)
        self.assertEqual((destination / "chainman.lock").read_text(), self.lock + "\n")

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(destination), *args], env=env, text=True
            ).strip()

        self.assertEqual(git("branch", "--show-current"), "project-start")
        self.assertEqual(git("status", "--porcelain"), "")
        self.assertEqual(git("log", "-1", "--format=%an"), "Initializer fixture")
        shutil.rmtree(checkout)
        result = run_captured(["just", "verify"], cwd=destination, env=env, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Example verification passed", result.stdout)

    def test_host_initializer_commits_selected_git_starter(self):
        self.initializer_case("host-nix")

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "requires the selected real container engine",
    )
    def test_container_initializer_commits_selected_git_starter(self):
        self.initializer_case("container-nix")

    def test_manual_adoption_preserves_existing_justfile_and_flake(self):
        self.use_real_runtime()
        shutil.copy2(SOURCE / "template/flake.nix", self.root / "flake.nix")
        shutil.copy2(SOURCE / "nix/flake.lock", self.root / "flake.lock")
        original = 'set shell := ["sh", "-eu", "-c"]\n\ncheck:\n    @python3 -c \'print("existing workflow passed")\'\n\n'
        (self.root / "justfile").write_text(
            original + (SOURCE / "bootstrap/chainman.just").read_text()
        )
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="application"\n[profiles.application]\nflake=".#default"\n[tasks.check]\ncommands=[["just", "check"]]\n'
        )
        before = {
            name: (self.root / name).read_bytes()
            for name in ("justfile", "flake.nix", "flake.lock")
        }
        result = self.run_bootstrap("run", "check")
        self.assertIn("existing workflow passed", result.stdout)
        self.assertEqual(
            {name: (self.root / name).read_bytes() for name in before}, before
        )

    def restricted_prerequisites(self, mode):
        tools = self.root / "restricted host tools"
        tools.mkdir()
        allowed = "sh git just wc mkdir mktemp ln rm dirname basename date id uname tr grep sed awk cat readlink find sleep cksum cut chmod realpath sort head tail stat xargs touch env df rmdir ps".split()
        if mode == "host-nix":
            allowed += ["nix"]
        else:
            allowed += [self.test_engine]
        for name in allowed:
            executable = shutil.which(name) or shutil.which(name, path=os.defpath)
            self.assertIsNotNone(executable, name)
            (tools / name).symlink_to(executable)
        if mode == "container-nix":
            self.preserve_container_helpers(tools)
            self.assertIsNone(shutil.which("nix", path=str(tools)))
        for name in (
            "python",
            "python3",
            "node",
            "go",
            "lefthook",
            "gh",
            "curl",
            "wget",
        ):
            self.assertIsNone(shutil.which(name, path=str(tools)))
        (tools / "git").unlink()
        (tools / "git").write_text(
            '#!/bin/sh\ncase " $* " in *" fetch "*) test "${TEST_GIT_OFFLINE:-0}" = 0 || exit 73;; esac\nexec '
            + shlex.quote(shutil.which("git"))
            + " -c "
            + shlex.quote(
                "url."
                + self.repositories[self.lock].as_uri()
                + "/.insteadOf=https://github.com/chainmandev/chainman.git"
            )
            + ' -c protocol.file.allow=always "$@"\n'
        )
        (tools / "git").chmod(0o755)
        env = dict(
            self.env,
            PATH=str(tools),
            CHAINMAN_MODE=mode,
            XDG_CACHE_HOME=str(self.root / "cold Git cache"),
        )
        if mode == "container-nix":
            env.pop("CHAINMAN_NIX_BIN", None)
            env["CHAINMAN_CONTAINER_ENGINE"] = self.test_engine
        # Call directly so the harness cannot preseed this cache.
        observations = []
        for offline in ("0", "1"):
            result = run_captured(
                [str(self.launcher), "status"],
                env=dict(env, TEST_GIT_OFFLINE=offline),
                cwd=self.root,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            observations.extend(self.records())
            for record in self.root.glob("record-*.json"):
                record.unlink()
        self.assertEqual(len(observations), 2)

    def test_host_bootstrap_with_only_declared_prerequisites(self):
        self.restricted_prerequisites("host-nix")

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "select an available container engine",
    )
    def test_container_bootstrap_without_host_nix_or_languages(self):
        self.restricted_prerequisites("container-nix")

    def test_verified_git_dispatch_and_repeated_generation(self):
        self.run_bootstrap("status", "argument with spaces", "", "$(not-a-command)")
        first = self.records()[0]
        self.assertEqual(
            first["argv"],
            [
                "--root",
                str(self.root),
                "status",
                "argument with spaces",
                "",
                "$(not-a-command)",
            ],
        )
        self.assertEqual(first["root"], str(self.root))
        self.assertEqual(first["cwd"], str(self.root))
        runtime = Path(first["runtime"])
        self.assertEqual(runtime.parent, Path("/nix/store"))
        self.assertFalse((self.root / ".chainman").exists())
        self.assertEqual(Path(first["nix"]).resolve(), Path(NIX).resolve())
        self.assertFalse(runtime.is_symlink())
        self.run_bootstrap("status")
        self.assertEqual(
            {record["runtime"] for record in self.records()}, {str(runtime)}
        )

    def test_project_local_runtime_shadow_is_never_executed(self):
        content_id = self.lock
        shadow = self.root / ".chainman" / content_id / "scripts"
        shadow.mkdir(parents=True)
        (shadow / "chainman.py").write_text("raise SystemExit(97)\n")
        self.run_bootstrap("status")
        self.assertEqual(Path(self.records()[0]["runtime"]).parent, Path("/nix/store"))

    def test_selected_nix_compatibility_failure_does_not_dispatch(self):
        fake = self.root / "unsupported nix"
        fake.write_text("#!/bin/sh\nexit 42\n")
        fake.chmod(0o755)
        result = self.run_bootstrap(
            check=False, env=dict(self.env, CHAINMAN_NIX_BIN=str(fake))
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Nix compatibility check failed", result.stderr)
        self.assertFalse(self.records())

    def test_concurrent_first_install_is_atomic(self):
        commands = [
            subprocess.Popen(
                [str(self.launcher), "parallel"],
                cwd="/",
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(2)
        ]
        for command in commands:
            stdout, stderr = command.communicate(timeout=180)
            self.assertEqual(command.returncode, 0, stdout + stderr)
        self.assertEqual(len(self.records()), 2)
        self.assertEqual(len({record["runtime"] for record in self.records()}), 1)
        self.assertEqual(list((self.root / ".chainman").glob(".install-*")), [])

    def test_interrupted_execution_does_not_hold_bootstrap_lock(self):
        command = subprocess.Popen(
            [str(self.launcher), "--wait"],
            cwd="/",
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 120
            while (
                not self.records()
                and command.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            self.assertTrue(self.records(), "runtime did not start")
            runtime = Path(self.records()[0]["runtime"])
            os.killpg(command.pid, signal.SIGTERM)
            command.communicate(timeout=10)
            self.run_bootstrap("status")
            self.assertTrue(runtime.is_dir())
            self.assertEqual(len(self.records()), 2)
        finally:
            if command.poll() is None:
                os.killpg(command.pid, signal.SIGKILL)
                command.communicate()

    def test_host_nix_override_and_mode_are_validated(self):
        for overrides in (
            {"CHAINMAN_NIX_BIN": "relative/nix"},
            {"CHAINMAN_NIX_BIN": "nix"},
            {"CHAINMAN_MODE": "host-python"},
            {"CHAINMAN_ACTIVE_MODE": "container-nix"},
        ):
            with self.subTest(overrides=overrides):
                self.assertNotEqual(
                    self.run_bootstrap(
                        check=False, env=dict(self.env, **overrides)
                    ).returncode,
                    0,
                )

    def test_runtime_source_has_registered_gc_root_and_resists_collection(self):
        candidate = self.root / "unique-runtime"
        shutil.copytree(self.tree, candidate)
        (candidate / "unique-source").write_text(str(self.root))
        flake = candidate / "nix/flake.nix"
        fixture_name = (
            "bootstrap-gc-" + hashlib.sha256(str(self.root).encode()).hexdigest()[:16]
        )
        flake.write_text(
            flake.read_text().replace(
                'runtimeBase "bootstrap"', f'runtimeBase "{fixture_name}"'
            )
        )
        self.pin_runtime(candidate)
        cache = self.root / "private-cache"
        env = dict(self.env, XDG_CACHE_HOME=str(cache))
        self.run_bootstrap("first", env=env)
        runtime = Path(self.records()[0]["runtime"])
        root = cache / "chainman/runtime-roots" / storage.POOL / self.lock / "source"
        self.assertEqual(root.resolve(), runtime)
        nix_store = str(Path(NIX).resolve().with_name("nix-store"))
        roots = subprocess.check_output(
            [nix_store, "--query", "--roots", str(runtime)], text=True
        )
        self.assertIn(str(root), roots)
        # Only this unique neutral fixture is addressed, never a global GC.
        result = subprocess.run(
            [nix_store, "--delete", str(runtime)], capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((runtime / "scripts/chainman.py").is_file())
        # Source rooting alone does not retain the Python/Git environment used
        # after bootstrap's nix-develop process has exec'd the runtime.
        profile = root.with_name("bootstrap")
        self.assertTrue(profile.is_symlink())
        shell = profile.resolve()
        roots = subprocess.check_output(
            [nix_store, "--query", "--roots", str(shell)], text=True
        )
        self.assertIn(str(profile.parent), roots)
        result = subprocess.run(
            [nix_store, "--delete", str(shell)], capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        root_inode = root.lstat().st_ino
        self.run_bootstrap("second", env=env)
        self.assertEqual(root.lstat().st_ino, root_inode)
        self.assertEqual(
            {record["runtime"] for record in self.records()}, {str(runtime)}
        )

    def test_runtime_root_left_unregistered_is_repaired(self):
        self.run_bootstrap("first")
        runtime = Path(self.records()[0]["runtime"])
        cache = self.root / "private-cache"
        pool = cache / "chainman/runtime-roots" / storage.POOL
        with storage.use(pool, self.lock, "runtime") as entry:
            root = entry / "source"
        root.symlink_to(runtime)
        nix_store = str(Path(NIX).resolve().with_name("nix-store"))
        self.assertNotIn(
            str(root),
            subprocess.check_output(
                [nix_store, "--query", "--roots", str(runtime)], text=True
            ),
        )
        self.run_bootstrap("repair", env=dict(self.env, XDG_CACHE_HOME=str(cache)))
        self.assertIn(
            str(root),
            subprocess.check_output(
                [nix_store, "--query", "--roots", str(runtime)], text=True
            ),
        )

    def test_failed_root_inventory_requires_successful_reregistration(self):
        cache = self.root / "private-cache"
        env = dict(self.env, XDG_CACHE_HOME=str(cache))
        self.run_bootstrap("first", env=env)
        runtime = self.records()[0]["runtime"]
        root = cache / "chainman/runtime-roots" / storage.POOL / self.lock / "source"
        wrappers = self.root / "observed nix"
        wrappers.mkdir()
        attempted = self.root / "registration-attempted"
        fail = self.root / "fail-registration"
        (wrappers / "nix").write_text(
            "#!/bin/sh\nset -eu\n"
            "for argument do\n"
            ' if [ "$argument" = --out-link ]; then\n'
            f"  printf attempt >> {shlex.quote(str(attempted))}\n"
            f"  [ ! -f {shlex.quote(str(fail))} ] || exit 23\n"
            " fi\ndone\n"
            f'exec {shlex.quote(NIX)} "$@"\n'
        )
        # A failed global roots inventory cannot establish whether this runtime
        # is rooted. All fetch/build/registration operations still use real Nix.
        (wrappers / "nix-store").write_text(
            "#!/bin/sh\n"
            'if [ "$1" = --query ] && [ "$2" = --roots ]; then\n'
            " echo 'fixture: root inventory unavailable' >&2\n exit 31\nfi\n"
            f'exec {shlex.quote(str(Path(NIX).resolve().with_name("nix-store")))} "$@"\n'
        )
        for executable in wrappers.iterdir():
            executable.chmod(0o755)
        env["CHAINMAN_NIX_BIN"] = str(wrappers / "nix")
        self.run_bootstrap("repair", env=env)
        attempts_before_failure = attempted.read_text()
        self.assertTrue(attempts_before_failure)
        self.assertEqual(root.readlink(), Path(runtime))
        roots = subprocess.check_output(
            [
                str(Path(NIX).resolve().with_name("nix-store")),
                "--query",
                "--roots",
                runtime,
            ],
            text=True,
        )
        self.assertIn(str(root), roots)
        self.assertEqual(len(self.records()), 2)
        fail.touch()
        result = self.run_bootstrap("failed-repair", env=env, check=False)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(attempted.read_text(), attempts_before_failure + "attempt")
        self.assertEqual(len(self.records()), 2)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "set CHAINMAN_TEST_CONTAINER to execute the real container engine",
    )
    def test_container_concurrent_cold_and_warm_runtime_roots(self):
        candidate = self.root / "unique-runtime"
        shutil.copytree(self.tree, candidate)
        (candidate / "unique-source").write_text(str(self.root))
        self.pin_runtime(candidate)
        consumers = []
        for index in range(6):
            consumer = self.root / f"parallel-{index}"
            consumer.mkdir()
            shutil.copytree(self.root / "scripts", consumer / "scripts")
            for name in ("chainman.lock", "justfile"):
                shutil.copy2(self.root / name, consumer / name)
            consumers.append(consumer)
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
        )
        for phase in ("cold", "warm"):
            with self.subTest(phase=phase):
                processes = [
                    subprocess.Popen(
                        [str(consumer / "scripts/chainman.sh"), phase],
                        cwd="/",
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    for consumer in consumers
                ]
                try:
                    for process in processes:
                        stdout, stderr = process.communicate(timeout=180)
                        self.assertEqual(process.returncode, 0, stdout + stderr)
                finally:
                    for process in processes:
                        if process.poll() is None:
                            process.terminate()
                            process.communicate(timeout=30)
                for consumer in consumers:
                    records = [
                        json.loads(path.read_text())
                        for path in consumer.glob("record-*.json")
                    ]
                    self.assertTrue(
                        any(record["argv"][-1] == phase for record in records)
                    )

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "set CHAINMAN_TEST_CONTAINER to execute the real container engine",
    )
    def test_container_daemon_preserves_another_clients_temporary_profile(self):
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
        )
        process = subprocess.Popen(
            [str(self.launcher), "--hold-profile"],
            cwd="/",
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 120
            while (
                not (self.root / "held.json").exists()
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.1)
            self.assertTrue(
                (self.root / "held.json").exists(),
                "first client's profile did not become ready",
            )
            self.run_bootstrap("--check-held-profile", env=env)
            self.assertTrue(
                any(record.get("held_profile_protected") for record in self.records())
            )
        finally:
            (self.root / "release-profile").touch()
            stdout, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 0, stdout + stderr)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "requires the selected real container engine",
    )
    def test_container_command_profile_is_rooted_for_its_entire_lifetime(self):
        self.use_real_runtime()
        body = (
            "import json, os, time; from pathlib import Path\n"
            "pool=Path('/nix/tmp')/f'chainman-gc-roots-{os.getuid()}'\n"
            "profiles=list(pool.glob('chainman-profile-*/profile'))\n"
            "assert profiles, 'ordinary command has no retained profile root'\n"
            "Path('command-profiles.json').write_text(json.dumps(["
            "dict(profile=str(p),output=str(p.resolve())) for p in profiles]))\n"
            "deadline=time.monotonic()+120\n"
            "while not Path('release-command-profile').exists():\n"
            " assert time.monotonic()<deadline, 'profile release was not received'\n"
            " time.sleep(0.05)\n"
            "assert all(p.is_symlink() for p in profiles)\n"
        )
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
            '[profiles.command]\nruntime_profile="core"\n[tasks.command]\n'
            'profile="command"\ncommands='
            + json.dumps([["python3", "-c", body]])
            + "\n"
        )
        engine = os.environ["CHAINMAN_TEST_CONTAINER"]
        env = dict(
            self.env, CHAINMAN_MODE="container-nix", CHAINMAN_CONTAINER_ENGINE=engine
        )
        process = subprocess.Popen(
            [str(self.launcher), "run", "command"],
            cwd="/",
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = self.root / "command-profiles.json"
            deadline = time.monotonic() + 180
            while not ready.exists():
                if process.poll() is not None:
                    stdout, stderr = process.communicate()
                    self.fail(
                        f"Profile command exited {process.returncode}: {stdout}{stderr}"
                    )
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            profiles = json.loads(ready.read_text())
            for record in profiles:
                # The daemon has a separate PID/mount namespace. Address only
                # this suite's disposable store, never the developer's store.
                prefix = [engine, "exec", self.test_volume + "-daemon", "nix-store"]
                roots = subprocess.check_output(
                    [*prefix, "--query", "--roots", record["output"]], text=True
                )
                self.assertIn(record["profile"], roots)
                deletion = subprocess.run(
                    [*prefix, "--delete", record["output"]],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(
                    deletion.returncode, 0, deletion.stdout + deletion.stderr
                )
        finally:
            (self.root / "release-command-profile").touch()
            stdout, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 0, stdout + stderr)
        for record in profiles:
            removed = subprocess.run(
                [
                    engine,
                    "exec",
                    self.test_volume + "-daemon",
                    "test",
                    "-e",
                    record["profile"],
                ],
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(removed.returncode, 1)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "requires the selected real container engine",
    )
    def test_container_profile_preparation_recovers_without_replaying_hook_or_payload(
        self,
    ):
        self.use_real_runtime()
        body = """import json, os, platform, shlex, shutil, subprocess, sys
from pathlib import Path
sys.path.insert(0, str(Path(os.environ['CHAINMAN_RUNTIME']) / 'scripts'))
import chainman, toolchain

root = Path.cwd()
environment = root / 'collected-shell'
environment.mkdir()
environment.joinpath('flake.nix').write_text(
    '{ inputs.base.url = '
    + json.dumps(toolchain.nix_path_reference(chainman.RUNTIME / 'nix', '').removesuffix('#'))
    + '; inputs.nixpkgs.follows = "base/nixpkgs"; '
    + 'outputs = { base, ... }: { devShells = builtins.mapAttrs '
    + '(system: shells: { fixture = shells.core.overrideAttrs (old: { '
    + 'name = "chainman-collected-derivation-fixture"; '
    + 'shellHook = '
    + json.dumps('printf hook >> ' + shlex.quote(str(root / 'shell-hook-count')))
    + '; fixtureIdentity = '
    + json.dumps(str(root))
    + '; }); }) base.devShells; }; }'
)
nix = [toolchain.nix_command(), '--extra-experimental-features', 'nix-command flakes']
subprocess.run([*nix, 'flake', 'lock', str(environment)], check=True)
system = platform.machine() + '-linux'
ref = toolchain.nix_path_reference(environment, 'devShells.' + system + '.fixture')
drv = subprocess.check_output([*nix, 'eval', '--raw', ref + '.drvPath'], text=True).strip()
assert drv.endswith('-chainman-collected-derivation-fixture.drv'), drv
# Only this test's unique derivation in its disposable store is removed. No
# global collector or developer-owned path is involved.
subprocess.run(['nix-store', '--delete', drv], check=True)
assert not Path(drv).exists()
# Inject the observed error at the pure preparation boundary, then use actual
# Nix to reconstruct and root the collected fixture. This validates recovery,
# not the cause of a particular upstream collection race.
shim = root / 'nix-shim'
shim.mkdir()
counts = shlex.quote(str(root / 'nix-call-count'))
fault = shlex.quote(str(root / 'preparation-fault-injected'))
hook = shlex.quote(str(root / 'shell-hook-count'))
shim.joinpath('nix').write_text(
    '#!' + shutil.which('sh') + '\\nset -eu\\n'
    + 'case "$*" in *print-dev-env*)\\n'
    + ' printf prep >> ' + counts + '\\n'
    + ' if [ ! -e ' + fault + ' ]; then\\n'
    + '  touch ' + fault + '\\n'
    + '  printf "%s\\\\n" ' + shlex.quote("error: path '" + drv + "' is not valid") + ' >&2\\n'
    + '  exit 1\\n fi\\n'
    + ' case "$*" in *--no-eval-cache*) ;; *) exit 97;; esac\\n'
    + ' ;; *develop*)\\n printf develop >> ' + counts + '\\n'
    + ' test ! -e ' + hook + '\\n ;; esac\\n'
    + 'exec ' + shlex.quote(toolchain.nix_command()) + ' "$@"\\n'
)
shim.joinpath('nix').chmod(0o755)
root.joinpath('chainman.toml').write_text(
    'schema=3\\n[project]\\ndefault_profile="host"\\n'
    '[profiles.fixture]\\nflake="collected-shell#fixture"\\n'
)
result = chainman.execute(root, 'fixture', [sys.executable, '-c',
    'from pathlib import Path; p=Path("fresh-command-count"); '
    'p.write_text(p.read_text()+"run" if p.exists() else "run"); '
    'import sys; assert sys.stdin.read()=="fixture input"; '
    'print("payload output"); print("payload stderr", file=sys.stderr)'],
    env=dict(os.environ, CHAINMAN_RUNTIME_NIX_BIN=str(shim)),
    text=True, input='fixture input', capture_output=True)
assert result.stdout == 'payload output\\n', result.stdout
assert 'is not valid' in result.stderr, 'preparation stderr escaped caller capture'
assert 'payload stderr' in result.stderr, 'payload stderr escaped caller capture'
assert root.joinpath('fresh-command-count').read_text() == 'run'
assert root.joinpath('shell-hook-count').read_text() == 'hook'
assert root.joinpath('nix-call-count').read_text() == 'prepprepdevelop'
# After command exit the derivation may be collected again; only the command's
# leased tooling lifetime, not perpetual derivation retention, is guaranteed.
print('injected preparation failure recovered; hook and payload ran exactly once')
"""
        (self.root / "chainman.toml").write_text(
            'schema=3\n[project]\ndefault_profile="host"\n'
            '[profiles.command]\nruntime_profile="core"\n[tasks.command]\n'
            'profile="command"\ncommands='
            + json.dumps([["python3", "-c", body]])
            + "\n"
        )
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
        )
        result = self.run_bootstrap("run", "command", env=env, timeout=300)
        self.assertIn("payload ran exactly once", result.stdout)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "requires the selected real container engine",
    )
    def test_container_root_sweep_preserves_another_clients_lease(self):
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=self.test_engine,
        )
        process = subprocess.Popen(
            [str(self.launcher), "--hold-managed-root"],
            cwd="/",
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 120
            while (
                not (self.root / "managed-root").exists()
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.1)
            self.assertTrue((self.root / "managed-root").exists())
            self.run_bootstrap("--check-managed-root", env=env)
            self.assertTrue(
                any(record.get("managed_root_protected") for record in self.records())
            )
        finally:
            (self.root / "release-managed-root").touch()
            stdout, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 0, stdout + stderr)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "requires the selected real container engine",
    )
    def test_container_store_is_owned_and_has_pressure_gc_and_deduplication(self):
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=self.test_engine,
        )
        self.run_bootstrap("--deduplicate-source", env=env)
        self.assertTrue(self.records()[0]["source_deduplicated"])
        daemon = self.test_volume + "-daemon"
        result = subprocess.check_output(
            [
                self.test_engine,
                "exec",
                daemon,
                "sh",
                "-eu",
                "-c",
                'test -z "$(find /nix/store -mindepth 1 -maxdepth 1 ! -user "$(id -u)" -print -quit)"; '
                "nix --extra-experimental-features nix-command config show --json",
            ],
            text=True,
            timeout=30,
        )
        settings = json.loads(result)
        self.assertEqual(settings["min-free"]["value"], 8 * 1024**3)
        self.assertEqual(settings["max-free"]["value"], 16 * 1024**3)
        self.assertTrue(settings["auto-optimise-store"]["value"])

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") == "docker",
        "requires Docker for the isolated existing-daemon fixture",
    )
    def test_container_deduplicates_through_existing_daemon_with_live_client(self):
        volume = (
            "chainman-dedup-fixture-"
            + hashlib.sha256(str(self.root).encode()).hexdigest()[:16]
        )
        daemon = volume + "-daemon"
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE="docker",
            CHAINMAN_NIX_VOLUME=volume,
        )
        # Model the previous policy without changing the pinned Nix image or
        # daemon identity. Keep the old command running during the new bootstrap.
        older = self.root / "older-runtime"
        shutil.copytree(self.tree, older)
        for relative in (
            "bootstrap/chainman.sh",
            "scripts/toolchain.py",
        ):
            path = older / relative
            path.write_text(
                path.read_text().replace(
                    "auto-optimise-store = true", "auto-optimise-store = false"
                )
            )
        self.pin_runtime(older)
        self.prepare_cache(env)
        process = None

        def engine(*arguments):
            return subprocess.check_output(
                ["docker", *arguments], text=True, timeout=60
            ).strip()

        try:
            process = subprocess.Popen(
                [str(self.launcher), "--hold-managed-root"],
                cwd="/",
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 180
            while (
                not (self.root / "managed-root").exists()
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.1)
            self.assertTrue((self.root / "managed-root").exists())
            before = engine(
                "inspect", "--format", "{{.Id}} {{.State.StartedAt}}", daemon
            )
            self.assertEqual(
                engine(
                    "exec",
                    daemon,
                    "nix",
                    "--extra-experimental-features",
                    "nix-command",
                    "config",
                    "show",
                    "auto-optimise-store",
                ),
                "false",
            )
            self.pin_runtime(self.tree)
            self.run_bootstrap("--deduplicate-source", env=env)
            self.assertTrue(
                any(record.get("source_deduplicated") for record in self.records())
            )
            self.assertIsNone(process.poll())
            self.assertEqual(
                engine("inspect", "--format", "{{.Id}} {{.State.StartedAt}}", daemon),
                before,
            )
            engine(
                "exec",
                daemon,
                "test",
                "-d",
                (self.root / "managed-root").read_text(),
            )
        finally:
            (self.root / "release-managed-root").touch()
            try:
                if process is not None:
                    try:
                        stdout, stderr = process.communicate(timeout=30)
                    except subprocess.TimeoutExpired:
                        process.terminate()
                        try:
                            stdout, stderr = process.communicate(timeout=30)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            stdout, stderr = process.communicate(timeout=30)
            finally:
                # Even a failed or timed-out bootstrap may leave a fixture
                # client running. Resolve only this test's private volume.
                try:
                    clients = engine(
                        "ps",
                        "--all",
                        "--filter",
                        f"volume={volume}",
                        "--format",
                        "{{.ID}}",
                    ).split()
                    if clients:
                        engine("rm", "--force", "--volumes", *clients)
                finally:
                    existing = set(
                        engine("volume", "ls", "--format", "{{.Name}}").splitlines()
                    )
                    owned = [
                        name
                        for name in (volume, volume + "-downloads")
                        if name in existing
                    ]
                    if owned:
                        engine("volume", "rm", *owned)
        self.assertEqual(process.returncode, 0, stdout + stderr)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") == "docker",
        "requires Docker for the isolated daemon migration fixture",
    )
    def test_daemon_migration_refuses_live_legacy_clients_and_restarts_owned_daemon(
        self,
    ):
        volume = (
            "chainman-daemon-fixture-"
            + hashlib.sha256(str(self.root).encode()).hexdigest()[:16]
        )
        daemon = volume + "-daemon"
        legacy = volume + "-legacy"
        image = (SOURCE / "nix/container-image.txt").read_text().strip()
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE="docker",
            CHAINMAN_NIX_VOLUME=volume,
        )

        def engine(*arguments):
            return subprocess.run(
                ["docker", *arguments], check=True, capture_output=True, text=True
            ).stdout.strip()

        try:
            engine(
                "run",
                "--detach",
                "--name",
                legacy,
                "--mount",
                f"type=volume,src={volume},dst=/nix",
                image,
                "sleep",
                "300",
            )
            result = self.run_bootstrap("status", check=False, env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Stop existing containers", result.stderr)
            self.assertEqual(
                engine("inspect", "--format", "{{.State.Running}}", legacy), "true"
            )
            engine("rm", "--force", legacy)
            self.run_bootstrap("first", env=env)
            identity = engine("inspect", "--format", "{{.Id}}", daemon)
            engine("stop", daemon)
            # Reproduce older volumes containing immutable, root-owned outputs.
            # A link must not transfer ownership of a target outside the store.
            owned = "/nix/store/00000000000000000000000000000000-owned-fixture"
            engine(
                "run",
                "--rm",
                "--user",
                "0:0",
                "--mount",
                f"type=volume,src={volume},dst=/nix",
                image,
                "sh",
                "-eu",
                "-c",
                'mkdir -p "$1"; echo fixture > "$1/output"; '
                'touch /nix/ownership-sentinel; ln -s /nix/ownership-sentinel "$1/link"; '
                'chmod -R a-w "$1"',
                "sh",
                owned,
            )
            self.run_bootstrap("restart", env=env)
            self.assertEqual(engine("inspect", "--format", "{{.Id}}", daemon), identity)
            self.assertEqual(
                engine("inspect", "--format", "{{.State.Running}}", daemon), "true"
            )
            owner = engine("inspect", "--format", "{{.Config.User}}", daemon)
            self.assertEqual(
                engine("exec", daemon, "stat", "-c", "%u:%g", owned + "/output"), owner
            )
            self.assertEqual(
                engine(
                    "exec", daemon, "stat", "-c", "%u:%g", "/nix/ownership-sentinel"
                ),
                "0:0",
            )
            engine(
                "exec",
                daemon,
                "sh",
                "-eu",
                "-c",
                'chmod u+w "$1"; rm -r "$1"',
                "sh",
                owned,
            )
            engine("rm", "--force", daemon)
            engine("create", "--name", daemon, image, "sleep", "300")
            result = self.run_bootstrap("status", check=False, env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("incompatible identity or isolation", result.stderr)
            self.assertEqual(
                engine("inspect", "--format", "{{.State.Status}}", daemon), "created"
            )
        finally:
            subprocess.run(
                ["docker", "rm", "--force", "--volumes", legacy, daemon],
                capture_output=True,
            )
            subprocess.run(
                ["docker", "volume", "rm", volume, volume + "-downloads"],
                capture_output=True,
            )

    def test_runtime_gc_cache_rejects_directory_links_and_regular_root_files(self):
        cache = self.root / "private-cache"
        cache.mkdir()
        outside = self.root / "outside-cache"
        outside.mkdir()
        (cache / "chainman").mkdir()
        (cache / "chainman/runtime-roots").symlink_to(outside, target_is_directory=True)
        env = dict(self.env, XDG_CACHE_HOME=str(cache))
        self.assertIn(
            "must not contain symlinks", self.run_bootstrap(check=False, env=env).stderr
        )
        self.assertEqual(list(outside.iterdir()), [])
        (cache / "chainman/runtime-roots").unlink()
        roots = cache / "chainman/runtime-roots" / storage.POOL
        with storage.use(roots, self.lock, "runtime") as entry:
            root = entry / "source"
        root.write_text("preserve this ordinary file")
        self.assertIn(
            "must be a symlink", self.run_bootstrap(check=False, env=env).stderr
        )
        self.assertEqual(root.read_text(), "preserve this ordinary file")

    def test_verified_upgrade_retains_old_generation_and_bad_candidate(self):
        self.run_bootstrap("old")
        old_runtime = Path(self.records()[0]["runtime"])
        candidate = self.root / "candidate"
        shutil.copytree(self.tree, candidate)
        (candidate / "revision").write_text("candidate")
        self.pin_runtime(candidate)
        self.run_bootstrap("new")
        self.assertTrue(old_runtime.is_dir())
        self.assertEqual(len({record["runtime"] for record in self.records()}), 2)
        self.lock = "0" * 40
        self.write_lock()
        self.assertNotEqual(self.run_bootstrap(check=False).returncode, 0)
        self.assertTrue(old_runtime.is_dir())
        self.assertEqual(len(self.records()), 2)

    def test_host_runtime_handoff_accepts_no_action(self):
        self.prepare_cache(self.env)
        result = run_captured(
            [str(self.tree / "bootstrap/chainman.sh")],
            env=dict(
                self.env,
                CHAINMAN_PROJECT_ROOT=str(self.root),
                CHAINMAN_SOURCE_REVISION=self.lock,
            ),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.records()), 1)

    def test_runtime_storage_handoff_preserves_full_posix_descriptor_range(self):
        self.assert_full_descriptor_handoff(public_entry=False)

    def test_public_bootstrap_preserves_full_posix_descriptor_range(self):
        self.assert_full_descriptor_handoff(public_entry=True)

    def assert_full_descriptor_handoff(self, *, public_entry):
        env = dict(
            self.env,
            CHAINMAN_PROJECT_ROOT=str(self.root),
            CHAINMAN_SOURCE_REVISION=self.lock,
            DEMO_TEST_FD="3",
        )
        if public_entry:
            # Nix's core shell aliases sh to Bash, masking the public entry's
            # portable-shell boundary. Keep pinned Bash available separately.
            tools = self.root / "portable shell"
            tools.mkdir()
            (tools / "sh").symlink_to(shutil.which("sh", path=os.defpath))
            env["PATH"] = str(tools) + os.pathsep + env["PATH"]
        self.prepare_cache(env)
        runner = r"""
import os, subprocess, sys
fd = os.open(sys.argv[1], os.O_RDONLY)
for target in range(3, 10):
    os.dup2(fd, target)
before = [(os.fstat(target).st_dev, os.fstat(target).st_ino) for target in range(3, 10)]
result = subprocess.run(sys.argv[2:], env=os.environ, pass_fds=tuple(range(3, 10)), capture_output=True)
after = [(os.fstat(target).st_dev, os.fstat(target).st_ino) for target in range(3, 10)]
assert before == after, 'Storage handoff changed caller-owned descriptors'
sys.stdout.buffer.write(result.stdout)
sys.stderr.buffer.write(result.stderr)
sys.exit(result.returncode)
"""
        command = (
            [str(self.launcher), "status"]
            if public_entry
            else [
                shutil.which("bash"),
                "--noprofile",
                "--norc",
                str(self.tree / "bootstrap/chainman.sh"),
                "status",
            ]
        )
        result = run_captured(
            [
                sys.executable,
                "-c",
                runner,
                str(self.root / "chainman.lock"),
                *command,
            ],
            env=env,
            cwd="/",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.records()), 1)

    def test_host_python_is_not_used_and_inherited_descriptor_survives(self):
        tools = self.root / "host tools"
        tools.mkdir()
        python = tools / "python3"
        python.write_text(
            "#!/bin/sh\nprintf 'host Python must not execute\\n' >&2\nexit 97\n"
        )
        python.chmod(0o755)
        # A global Nix profile may also contain unrelated host language tools.
        (tools / "nix").symlink_to(NIX)
        read_fd, write_fd = os.pipe()
        try:
            env = dict(
                self.env,
                PATH=str(tools) + os.pathsep + self.env["PATH"],
                CHAINMAN_NIX_BIN=str(tools / "nix"),
                DEMO_TEST_FD=str(write_fd),
            )
            self.prepare_cache(env)
            result = subprocess.run(
                [str(self.launcher), "status"],
                check=False,
                cwd="/",
                env=env,
                pass_fds=(write_fd,),
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(self.records()), 1)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "set CHAINMAN_TEST_CONTAINER to execute the real container engine",
    )
    def test_real_container_rejects_unsupported_or_escaping_options(self):
        options = self.root / "options"
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            CHAINMAN_CONTAINER_OPTIONS_FILE=str(options),
        )
        for contents, message in (
            ("--label\nprobe=value\r\n", "Newlines are not supported"),
            ("--privileged\ntrue\n", "Unsupported container option"),
            ("--env-pattern\nHOME\n", "Unsupported container option"),
            ("--network\ncontainer:other\n", "network must be host or bridge"),
            (
                "--platform\nlinux/riscv64\n",
                "platform must be linux/amd64 or linux/arm64",
            ),
            ("--volume\n/:/outside\n", "Blanket host or socket mounts"),
            (
                f"--mount\ntype=bind,src={self.root},dst=/cache/../nix\n",
                "target must be normalized",
            ),
        ):
            with self.subTest(contents=contents):
                options.write_text(contents)
                result = self.run_bootstrap(check=False, env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        self.assertEqual(self.records(), [])

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "set CHAINMAN_TEST_CONTAINER to execute the real container engine",
    )
    def test_real_container_environment_mount_is_literal_readonly_and_required(self):
        outside = tempfile.TemporaryDirectory(prefix="chainman explicit SDK ")
        self.addCleanup(outside.cleanup)
        sdk = Path(outside.name).resolve() / "literal $(never-executed) SDK"
        sdk.write_text("explicit SDK fixture")
        (self.root / "chainman.toml").write_text(
            'schema=2\n[environment]\npass=["DEMO_SDK_FILE"]\n[tasks.probe]\ncommands=[["true"]]\n[tasks.probe.transport]\nmounts=[{source_env="DEMO_SDK_FILE"}]\n'
        )
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            DEMO_SDK_FILE=str(sdk),
        )
        self.run_bootstrap("run", "probe", "--inspect-sdk", env=env)
        self.assertEqual(self.records()[0]["sdk_data"], "explicit SDK fixture")
        self.assertTrue(self.records()[0]["sdk_readonly"])
        self.assertEqual(sdk.read_text(), "explicit SDK fixture")
        for value, message in (
            (None, "unset"),
            ("", "empty"),
            ("/", "Blanket host"),
            (str(sdk) + "\n", "Newlines"),
        ):
            with self.subTest(value=value):
                selected = dict(env)
                if value is None:
                    selected.pop("DEMO_SDK_FILE")
                else:
                    selected["DEMO_SDK_FILE"] = value
                result = self.run_bootstrap("run", "probe", check=False, env=selected)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        self.assertEqual(len(self.records()), 1)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "set CHAINMAN_TEST_CONTAINER to execute the real container engine",
    )
    def test_real_container_linked_worktree_forwarding_and_literal_options(self):
        # The temporary fixture is an ordinary local repository, never a consumer checkout.
        repository = self.root / "original checkout"
        repository.mkdir()
        subprocess.run(["git", "init", "-q", str(repository)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "fixture",
            ],
            check=True,
        )
        worktree = self.root / "linked checkout"
        subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "worktree",
                "add",
                "-q",
                "--detach",
                str(worktree),
            ],
            check=True,
        )
        for path in (
            self.root / "scripts",
            self.root / "justfile",
            self.root / "chainman.lock",
        ):
            if path.is_dir():
                shutil.copytree(path, worktree / path.name)
            else:
                shutil.copy2(path, worktree / path.name)
        (worktree / "chainman.toml").write_text('[environment]\npass=["DEMO_*"]\n')
        options = worktree / "options"
        persistent_home = worktree / ".cache/container-home"
        persistent_home.mkdir(parents=True)
        options.write_text(
            "--label\nchainman.fixture=literal value\n--hostname\nchainman-fixture\n"
            f"--mount\ntype=bind,src={persistent_home},dst=/tmp/chainman-home\n"
        )
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            CHAINMAN_PROJECT_ROOT=str(worktree),
            CHAINMAN_CONTAINER_OPTIONS_FILE=str(options),
            DEMO_TEST_VALUE="value with spaces",
            DEMO_TEST_CACHE="fixture-" + worktree.parent.name,
        )
        result = run_captured(
            ["just", "--justfile", str(worktree / "justfile"), "chainman", "status"],
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads(next(worktree.glob("record-*.json")).read_text())
        self.assertEqual(record["demo"], "value with spaces")
        self.assertEqual(record["container"], "1")
        self.assertEqual(record["root"], str(worktree))
        self.assertEqual(record["git_root"], str(worktree))
        self.assertEqual(record["cache_hits"], 1)
        self.assertEqual((persistent_home / "home-marker").read_text(), "persistent")
        result = run_captured(
            ["just", "--justfile", str(worktree / "justfile"), "chainman", "status"],
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            max(
                json.loads(p.read_text())["cache_hits"]
                for p in worktree.glob("record-*.json")
            ),
            2,
        )

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_CONTAINER") in ("docker", "podman"),
        "set CHAINMAN_TEST_CONTAINER to execute the real container engine",
    )
    def test_nested_consumer_does_not_mount_or_inherit_enclosing_repository(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "config", "user.name", "Enclosing policy"],
            check=True,
        )
        global_config = self.root / "global-config"
        global_config.write_text("[user]\nname = Global policy\n")
        nested = self.root / "nested example"
        nested.mkdir()
        for path in (
            self.root / "scripts",
            self.root / "justfile",
            self.root / "chainman.lock",
        ):
            if path.is_dir():
                shutil.copytree(path, nested / path.name)
            else:
                shutil.copy2(path, nested / path.name)
        env = dict(
            self.env,
            CHAINMAN_MODE="container-nix",
            CHAINMAN_CONTAINER_ENGINE=os.environ["CHAINMAN_TEST_CONTAINER"],
            CHAINMAN_PROJECT_ROOT=str(nested),
            CHAINMAN_FORWARD_ENV="DEMO_*",
            DEMO_TEST_ADMIN=str(self.root / ".git"),
            GIT_CONFIG_GLOBAL=str(global_config),
        )
        result = run_captured(
            ["just", "--justfile", str(nested / "justfile"), "chainman", "status"],
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads(next(nested.glob("record-*.json")).read_text())
        self.assertFalse(record["parent_admin_visible"])
        self.assertEqual(record["git_name"], "")


if __name__ == "__main__":
    unittest.main()
