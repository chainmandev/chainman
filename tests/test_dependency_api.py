"""Independent acceptance for shared update ordering and the public query boundary."""

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dependency_api as api
import registry


NOW = datetime(2026, 9, 7, tzinfo=timezone.utc)


class PlanTests(unittest.TestCase):
    def test_nix_recipe_group_reconciles_manager_and_sdk_locks_in_order(self):
        import recipes

        with tempfile.TemporaryDirectory(prefix="coordinated SDK update ") as directory:
            root = Path(directory).resolve()
            (root / "chainman.toml").write_text("""schema=3
[updates.target_groups]
nix=["nix","pnpm","flutter"]
[updates.adapters.nix]
adapter="nix"
inputs=[]
[updates.adapters.pnpm]
adapter="toolchain"
tools=[]
[updates.adapters.js]
adapter="javascript"
[updates.adapters.flutter]
adapter="flutter"
directories=["."]
[updates.adapters.github]
adapter="actions"
files=[]
[[updates.steps]]
resolve="nix"
[[updates.steps]]
resolve="pnpm"
[[updates.steps]]
resolve="js"
[[updates.steps]]
resolve="flutter"
[[updates.steps]]
resolve="github"
""")
            cfg = api.tc.config(root)
            action = recipes.actions(cfg)["deps-update-nix"]
            self.assertEqual(action, [["deps-update", "targets=nix"]])
            arguments = recipes.selection_options(action[0][1:])
            selected, _, adapters = api.plan_steps(root, api.policy(root), arguments)
            self.assertEqual(selected, {"nix", "pnpm", "flutter"})
            self.assertEqual(list(adapters), ["nix", "pnpm", "flutter"])
            observed = []
            profile = {"pnpm": "1.0.0"}
            pin = root / "package.json"
            pin.write_text('{"packageManager":"pnpm@1.0.0"}')

            def implementation(spec):
                kind = spec["adapter"]

                def snapshot(root, spec):
                    observed.append(("snapshot", kind))
                    return {"manager": profile["pnpm"]}

                def resolve(root, spec, policy, now, *, before=None):
                    observed.append(("resolve", kind))
                    if kind == "nix":
                        profile["pnpm"] = "2.0.0"
                    elif kind == "toolchain":
                        self.assertEqual(before["manager"], "1.0.0")
                        pin.write_text(
                            json.dumps({"packageManager": "pnpm@" + profile["pnpm"]})
                        )
                    else:
                        self.assertEqual(
                            json.loads(pin.read_text())["packageManager"], "pnpm@2.0.0"
                        )

                def audit(root, spec, before, policy, now):
                    observed.append(("audit", kind))
                    self.assertEqual(
                        json.loads(pin.read_text())["packageManager"], "pnpm@2.0.0"
                    )

                return api.Adapter(snapshot, resolve, audit)

            with patch.object(api, "implementation", side_effect=implementation):
                api.run_steps(root, api.policy(root), NOW, arguments)
            self.assertEqual(
                observed,
                [
                    (phase, kind)
                    for phase in ("snapshot", "resolve", "audit")
                    for kind in ("nix", "toolchain", "flutter")
                ],
            )

    def test_ungrouped_nix_target_keeps_exact_selection(self):
        settings = {
            "adapters": {"nix": {}, "pnpm": {}, "js": {}, "flutter": {}},
            "target_groups": {"sdk": ["nix", "pnpm", "flutter"]},
        }
        self.assertEqual(api.selection(settings, ["--targets", "nix"])[0], {"nix"})
        self.assertEqual(
            api.selection(settings, ["--targets", "sdk"])[0], {"nix", "pnpm", "flutter"}
        )

    def test_runtime_resolver_honors_selection_when_every_adapter_is_explicit(self):
        import chainman_updates
        import source_updates

        with tempfile.TemporaryDirectory(prefix="explicit update ") as directory:
            root = Path(directory).resolve()
            (root / "chainman.toml").write_text("""schema=3
[updates.adapters.sdk]
adapter="go"
explicit_only=true
[[updates.steps]]
resolve="sdk"
""")
            observed = []

            def snapshot(root, spec):
                observed.append("snapshot")
                return {"identities": [], "fixture": "before"}

            def resolve(root, spec, policy, now):
                self.assertEqual(spec["mode"], "compatible")
                observed.append("resolve")
                return {"fixture": "resolved"}

            def audit(root, spec, before, policy, now):
                self.assertEqual(
                    before,
                    {
                        "identities": [],
                        "fixture": "before",
                        "resolution": {"fixture": "resolved"},
                    },
                )
                self.assertEqual(spec["mode"], "compatible")
                observed.append("verify")

            with (
                patch.object(chainman_updates.tc, "environment", return_value={}),
                patch.object(source_updates, "snapshot", side_effect=snapshot),
                patch.object(source_updates, "resolve", side_effect=resolve),
                patch.object(source_updates, "audit", side_effect=audit),
            ):
                chainman_updates.resolve_current(
                    root,
                    api.policy(root),
                    NOW,
                    ["--targets", "sdk", "--target-policy", "sdk=compatible"],
                )
            self.assertEqual(observed, ["snapshot", "resolve", "verify"])

    def test_public_plan_checks_unselected_adapters_without_running_hooks(self):
        with tempfile.TemporaryDirectory(prefix="consumer plan ") as directory:
            root = Path(directory).resolve()
            config = root / "chainman.toml"
            body = """schema=1
[updates]
minimum_age_days=30
[updates.adapters.core]
adapter="rust"
directories=["."]
[updates.adapters.sdk-sources]
adapter="artifact"
explicit_only=true
entries=[]
[[updates.steps]]
resolve="core"
[[updates.steps]]
resolve="sdk-sources"
[[updates.steps]]
commands=[["sh", "-c", "touch unexpected-hook"]]
"""
            for adapter, expected in (("artifact", 0), ("artifacts", 1)):
                with self.subTest(adapter=adapter):
                    config.write_text(
                        body.replace('adapter="artifact"', f'adapter="{adapter}"')
                    )
                    result = subprocess.run(
                        [
                            sys.executable,
                            str(Path(api.__file__).with_name("chainman.py")),
                            "--root",
                            str(root),
                            "deps-check",
                            "--targets",
                            "core",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if expected:
                        self.assertIn("Unknown dependency adapter", result.stderr)
                    else:
                        self.assertEqual(json.loads(result.stdout)["targets"], ["core"])
                    self.assertEqual(
                        sorted(p.name for p in root.iterdir()), ["chainman.toml"]
                    )


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dependency queries ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / "chainman.toml").write_text(
            "schema=1\n[updates]\nminimum_age_days=30\n"
        )

    def test_batch_preserves_order_and_one_eligibility_instant(self):
        def inventory(provider, package):
            return [
                registry.Release("1.0.0", NOW - timedelta(days=90)),
                registry.Release(
                    "2.0.0" if package == "first" else "3.0.0", NOW - timedelta(days=31)
                ),
                registry.Release("4.0.0", NOW - timedelta(days=29)),
            ]

        request = {
            "schema": 1,
            "operation": "batch",
            "requests": [
                {
                    "schema": 1,
                    "operation": "select",
                    "provider": "npm",
                    "package": name,
                    "current": "1.0.0",
                }
                for name in ("first", "second")
            ],
        }
        with (
            patch.object(api, "instant", side_effect=[NOW]),
            patch.object(registry, "releases", side_effect=inventory),
        ):
            result = api.query(self.root, request)
        self.assertEqual(
            [item["version"] for item in result["results"]], ["2.0.0", "3.0.0"]
        )

    def test_invalid_batch_is_rejected_before_registry_requests(self):
        for entries in (
            [],
            [{}],
            [{"schema": 1, "operation": "batch", "requests": []}],
            [{}] * 129,
        ):
            with (
                self.subTest(entries=len(entries)),
                patch.object(registry, "releases") as fetch,
            ):
                with self.assertRaises(ValueError):
                    api.query(
                        self.root,
                        {"schema": 1, "operation": "batch", "requests": entries},
                        now=NOW,
                    )
                fetch.assert_not_called()

    def test_batch_does_not_return_partial_success_after_query_failure(self):
        request = {
            "schema": 1,
            "operation": "batch",
            "requests": [
                {
                    "schema": 1,
                    "operation": "select",
                    "provider": "npm",
                    "package": name,
                    "current": "1.0.0",
                }
                for name in ("first", "second")
            ],
        }
        with patch.object(
            registry,
            "releases",
            side_effect=[
                [registry.Release("2.0.0", NOW - timedelta(days=40))],
                ValueError("registry evidence missing"),
            ],
        ):
            with self.assertRaisesRegex(ValueError, "registry evidence missing"):
                api.query(self.root, request, now=NOW)

    def test_selects_new_major_only_after_maturity_window(self):
        inventory = [
            registry.Release("1.0.0", NOW - timedelta(days=90)),
            registry.Release("2.0.0", NOW - timedelta(days=31)),
            registry.Release("3.0.0", NOW - timedelta(days=29)),
        ]
        with patch.object(registry, "releases", return_value=inventory):
            result = api.query(
                self.root,
                {
                    "schema": 1,
                    "operation": "select",
                    "provider": "npm",
                    "package": "sample",
                    "current": "1.0.0",
                },
                now=NOW,
            )
        self.assertEqual(result["version"], "2.0.0")
        self.assertEqual(result["disposition"], "selected")

    def test_npm_query_conjunction_cannot_drop_an_outer_bound(self):
        inventory = [
            registry.Release(value, NOW - timedelta(days=90))
            for value in ("5.1.0", "6.0.0")
        ]
        request = {
            "schema": 1,
            "operation": "select",
            "provider": "npm",
            "package": "sample",
            "constraint": {
                "range": ["^5 || ^6", "<6"],
                "reason": "Required interface intersection",
            },
        }
        with patch.object(registry, "releases", return_value=inventory):
            self.assertEqual(api.query(self.root, request, now=NOW)["version"], "5.1.0")
            request["constraint"]["range"] = ["^5", "^6"]
            with self.assertRaises(ValueError):
                api.query(self.root, request, now=NOW)
            request["constraint"]["range"] = ["^1", "not-a-range"]
            with self.assertRaises(ValueError):
                api.query(self.root, request, now=NOW)

    def test_retention_requires_request_and_configured_compatibility(self):
        inventory = [
            registry.Release(value, NOW - timedelta(days=90))
            for value in ("5.1.0", "6.0.0")
        ]
        request = {
            "schema": 1,
            "operation": "select",
            "provider": "npm",
            "package": "sample",
            "current": "6.0.0",
        }
        for bound in ("<6", ["^5 || ^6", "<6"]):
            for source in ("request", "configured"):
                with self.subTest(bound=bound, source=source):
                    settings = {"minimum_age_days": 30}
                    scoped = dict(request)
                    rule = {"range": bound, "reason": "Supported application ABI"}
                    if source == "request":
                        scoped["constraint"] = rule
                    else:
                        settings["constraints"] = {"npm:sample": rule}
                    with (
                        patch.object(api, "policy", return_value=settings),
                        patch.object(registry, "releases", return_value=inventory),
                        self.assertRaisesRegex(ValueError, "Retained.*compatibility"),
                    ):
                        api.query(self.root, scoped, now=NOW)

    def test_retention_checks_both_present_bounds_independently(self):
        for request_range, configured_range in (
            ("^5 || ^6", [">=5", "<6"]),
            ([">=5", "<6"], "^5 || ^6"),
        ):
            with self.subTest(request=request_range, configured=configured_range):
                request = {
                    "schema": 1,
                    "operation": "select",
                    "provider": "npm",
                    "package": "sample",
                    "current": "6.0.0",
                    "constraint": {"range": request_range, "reason": "Request ABI"},
                }
                settings = {
                    "constraints": {
                        "npm:sample": {
                            "range": configured_range,
                            "reason": "Project ABI",
                        }
                    }
                }
                with (
                    patch.object(api, "policy", return_value=settings),
                    patch.object(
                        registry,
                        "releases",
                        return_value=[
                            registry.Release("5.1.0", NOW - timedelta(days=90))
                        ],
                    ),
                    self.assertRaisesRegex(ValueError, "Retained.*compatibility"),
                ):
                    api.query(self.root, request, now=NOW)

    def test_compatible_retention_does_not_invent_age_evidence_or_downgrade(self):
        request = {
            "schema": 1,
            "operation": "select",
            "provider": "npm",
            "package": "sample",
            "current": "5.2.0",
            "constraint": {"range": ["^5 || ^6", "<6"], "reason": "Supported ABI"},
        }
        inventory = [
            registry.Release("5.1.0", NOW - timedelta(days=90)),
            registry.Release("5.2.0", NOW - timedelta(days=1)),
        ]
        with patch.object(registry, "releases", return_value=inventory):
            result = api.query(self.root, request, now=NOW)
        self.assertEqual(result["disposition"], "retained")
        self.assertEqual(result["version"], "5.2.0")
        self.assertEqual(result["eligible_candidate"]["version"], "5.1.0")
        self.assertNotIn("published", result)

    def test_retention_is_explicit_and_does_not_claim_baseline_eligibility(self):
        with patch.object(
            registry,
            "releases",
            return_value=[registry.Release("1.0.0", NOW - timedelta(days=90))],
        ):
            result = api.query(
                self.root,
                {
                    "schema": 1,
                    "operation": "select",
                    "provider": "npm",
                    "package": "sample",
                    "current": "2.0.0",
                },
                now=NOW,
            )
        self.assertEqual(result["disposition"], "retained")
        self.assertEqual(result["version"], "2.0.0")
        self.assertEqual(result["eligible_candidate"]["version"], "1.0.0")
        self.assertNotIn("published", result)

    def test_missing_registry_evidence_is_a_failure(self):
        with patch.object(
            registry,
            "releases",
            side_effect=ValueError("Missing registry publication age"),
        ):
            with self.assertRaisesRegex(ValueError, "publication age"):
                api.query(
                    self.root,
                    {
                        "schema": 1,
                        "operation": "select",
                        "provider": "npm",
                        "package": "sample",
                    },
                    now=NOW,
                )

    def test_public_audit_does_not_accept_a_claimed_baseline_exemption(self):
        identity = [
            "npm",
            "sample",
            "1.0.0",
            "https://registry.npmjs.org/sample/-/sample-1.0.0.tgz",
            "sha256:" + "a" * 64,
        ]
        candidate = registry.Release(
            "1.0.0",
            NOW - timedelta(days=1),
            artifacts=(
                registry.Artifact(identity[3], identity[4], NOW - timedelta(days=1)),
            ),
        )
        with (
            patch.object(registry, "releases", return_value=[candidate]),
            self.assertRaisesRegex(ValueError, "not mature"),
        ):
            api.query(
                self.root,
                {
                    "schema": 1,
                    "operation": "audit",
                    "artifacts": [identity],
                    "before": [identity],
                },
                now=NOW,
            )

    def test_docker_public_queries_bind_selected_manifest_not_unselected_history(self):
        identity = "sha256:" + "b" * 64
        inventory = [
            {
                "name": "1.0.0",
                "last_updated": (NOW - timedelta(days=90)).isoformat(),
                "digest": None,
            },
            {
                "name": "2.0.0",
                "last_updated": (NOW - timedelta(days=30)).isoformat(),
                "digest": identity,
            },
            {
                "name": "3.0.0",
                "last_updated": (NOW - timedelta(days=29)).isoformat(),
                "digest": None,
            },
        ]
        request = {
            "schema": 1,
            "operation": "select",
            "provider": "docker",
            "package": "sample/tool",
        }
        with patch.object(registry, "data", return_value={"results": inventory}):
            result = api.query(self.root, request, now=NOW)
            self.assertEqual(
                (result["version"], result["identity"]), ("2.0.0", identity)
            )
            for version in ("1.0.0", "3.0.0"):
                with (
                    self.subTest(version=version),
                    self.assertRaisesRegex(ValueError, "digest"),
                ):
                    api.query(
                        self.root,
                        {**request, "operation": "metadata", "version": version},
                        now=NOW,
                    )
        inventory[1]["digest"] = None
        with patch.object(registry, "data", return_value={"results": inventory}):
            for current in ("1.0.0", "4.0.0"):
                with (
                    self.subTest(current=current),
                    self.assertRaisesRegex(ValueError, "digest"),
                ):
                    api.query(self.root, {**request, "current": current}, now=NOW)

    def test_docker_public_discovery_rejects_cross_repository_and_cyclic_pagination(
        self,
    ):
        prefix = "https://hub.docker.com/v2/repositories/sample/tool/tags?page_size=100"
        for target in (
            prefix,
            "https://hub.docker.com/v2/repositories/other/tool/tags?page=2",
            [prefix],
            [],
            False,
            "",
        ):
            with (
                self.subTest(target=target),
                patch.object(
                    registry, "data", return_value={"results": [], "next": target}
                ),
                self.assertRaisesRegex(ValueError, "pagination"),
            ):
                registry.releases("docker", "sample/tool")

    def test_docker_discovery_reads_both_ends_when_anonymous_pages_run_out(self):
        prefix = "https://hub.docker.com/v2/repositories/sample/tool/tags"
        digest = "sha256:" + "a" * 64

        def pages(names, count):
            tags = [
                {"name": n, "last_updated": NOW.isoformat(), "digest": digest}
                for n in names
            ]
            following = prefix + "?page=2&page_size=100"

            def read(url):
                if url == prefix + "?page_size=100":
                    return {"results": tags[:2], "next": following, "count": count}
                if url == prefix + "?page_size=100&ordering=-last_updated":
                    return {
                        "results": tags[:0:-1],
                        "next": following + "&ordering=-last_updated",
                        "count": count,
                    }
                raise registry.RegistryHTTPError(403, "hub.docker.com")

            return patch.object(registry, "data", side_effect=read)

        names = ["3.0.0", "2.0.0", "latest", "1.0.0"]
        with pages(names, 4):
            found = registry.releases("docker", "sample/tool")
        self.assertEqual({r.version for r in found}, {"1.0.0", "2.0.0", "3.0.0"})
        with pages(names, 5), self.assertRaisesRegex(ValueError, "incomplete"):
            registry.releases("docker", "sample/tool")
        refused = registry.RegistryHTTPError(403, "hub.docker.com")
        with (
            patch.object(registry, "data", side_effect=refused),
            self.assertRaises(registry.RegistryHTTPError),
        ):
            registry.releases("docker", "sample/tool")

    def test_schema_and_path_validation_precede_work(self):
        for request in (
            {},
            {"schema": True},
            {"schema": 2},
            {"schema": 1, "operation": "unknown"},
        ):
            with self.subTest(request=request), self.assertRaises(ValueError):
                api.query(self.root, request)
        with self.assertRaises(ValueError):
            api.configured(self.root, "../escape")

    def test_custom_resolve_requires_active_transaction(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(ValueError, "inside deps-update"),
        ):
            api.resolve_command(self.root, ["packages"])

    def test_metadata_is_exact_and_does_not_claim_maturity(self):
        with patch.object(
            registry,
            "releases",
            return_value=[registry.Release("2.0.0", NOW - timedelta(days=1))],
        ):
            request = {
                "schema": 1,
                "operation": "metadata",
                "provider": "npm",
                "package": "sample",
                "version": "2.0.0",
            }
            result = api.query(self.root, request, now=NOW)
            self.assertEqual(result["version"], "2.0.0")
            self.assertNotEqual(result.get("disposition"), "selected")
            with self.assertRaisesRegex(ValueError, "Exact release"):
                api.query(self.root, {**request, "version": "1.0.0"}, now=NOW)

    def swift_wire(self, versions):
        registry.fetch.cache_clear()
        self.addCleanup(registry.fetch.cache_clear)
        prefix = "https://api.github.com/repos/example/numerics"
        responses = {"/releases?per_page=100&page=1": []}
        for index, (tag, release_days, commit_days) in enumerate(versions, 1):
            identity = f"{index:040x}"
            responses["/releases?per_page=100&page=1"].append(
                {
                    "tag_name": tag,
                    "draft": False,
                    "prerelease": False,
                    "published_at": (NOW - timedelta(days=release_days)).isoformat(),
                }
            )
            responses["/git/ref/tags/" + tag] = {
                "object": {"type": "commit", "sha": identity}
            }
            responses["/commits/" + identity] = {
                "sha": identity,
                "commit": {
                    "committer": {
                        "date": (NOW - timedelta(days=commit_days)).isoformat()
                    }
                },
            }
        sent = []

        def send(request, timeout):
            self.assertEqual(timeout, 30)
            self.assertTrue(request.full_url.startswith(prefix))
            path = request.full_url.removeprefix(prefix)
            sent.append(path)
            self.assertIn(path, responses, "Unrequested release identity was fetched")
            response = io.BytesIO(json.dumps(responses[path]).encode())
            response.headers = {"Content-Type": "application/json"}
            return response

        self.enterContext(patch.object(registry, "urlopen", side_effect=send))
        return responses, sent

    def test_swift_metadata_queries_only_exact_identity_without_claiming_maturity(self):
        responses, sent = self.swift_wire(
            [("2.0.0", 90, 90), ("1.0.0", 90, 60), ("v1.0.0", 40, 1)]
        )
        # Unrelated release discovery stays visible, but its identity endpoint
        # must never be requested by an exact metadata operation.
        del responses["/git/ref/tags/2.0.0"]
        result = api.query(
            self.root,
            {
                "schema": 1,
                "operation": "metadata",
                "provider": "swift",
                "package": "example/numerics",
                "version": "1.0.0",
            },
            now=NOW,
        )
        self.assertEqual(
            result,
            {
                "schema": 1,
                "disposition": "metadata",
                "version": "1.0.0",
                "identity": "v1.0.0",
                "published": (NOW - timedelta(days=1)).isoformat(),
                "artifacts": [],
            },
        )
        self.assertEqual(
            sent,
            [
                "/releases?per_page=100&page=1",
                "/git/ref/tags/1.0.0",
                "/commits/" + f"{2:040x}",
                "/git/ref/tags/v1.0.0",
                "/commits/" + f"{3:040x}",
            ],
        )

    def test_swift_metadata_requires_a_canonical_exact_version_before_transport(self):
        _, sent = self.swift_wire([])
        request = {
            "schema": 1,
            "operation": "metadata",
            "provider": "swift",
            "package": "example/numerics",
        }
        for value in (None, False, 1, "", "v1.0.0", "main", "1.0.0-beta.1"):
            with self.subTest(version=value), self.assertRaises(ValueError):
                api.query(self.root, {**request, "version": value}, now=NOW)
        self.assertEqual(sent, [])
        with self.assertRaisesRegex(
            ValueError, "Exact release metadata is unavailable"
        ):
            api.query(self.root, {**request, "version": "1.0.0"}, now=NOW)
        self.assertEqual(sent, ["/releases?per_page=100&page=1"])

    def test_swift_selection_and_artifact_audit_still_enrich_the_full_inventory(self):
        _, sent = self.swift_wire(
            [("1.0.0", 90, 90), ("2.0.0", 60, 31), ("3.0.0", 90, 29)]
        )
        request = {
            "schema": 1,
            "operation": "select",
            "provider": "swift",
            "package": "example/numerics",
        }
        self.assertEqual(api.query(self.root, request, now=NOW)["version"], "2.0.0")
        self.assertEqual(len(sent), 7)
        self.assertIn("/git/ref/tags/3.0.0", sent)
        constrained = {
            **request,
            "constraint": {"range": "<2.0.0", "reason": "Supported interface"},
        }
        self.assertEqual(api.query(self.root, constrained, now=NOW)["version"], "1.0.0")
        good = [
            "swift",
            "example/numerics",
            "2.0.0",
            "https://github.com/example/numerics",
            "git:" + f"{2:040x}",
        ]
        self.assertEqual(
            api.query(
                self.root,
                {"schema": 1, "operation": "audit", "artifacts": [good]},
                now=NOW,
            )["disposition"],
            "audited",
        )
        for version, identity in (("2.0.0", "f" * 40), ("3.0.0", f"{3:040x}")):
            with self.subTest(version=version), self.assertRaises(ValueError):
                api.query(
                    self.root,
                    {
                        "schema": 1,
                        "operation": "audit",
                        "artifacts": [[*good[:2], version, good[3], "git:" + identity]],
                    },
                    now=NOW,
                )

    def test_query_constraint_is_never_a_fallback_hint(self):
        request = {
            "schema": 1,
            "operation": "select",
            "provider": "npm",
            "package": "sample",
            "mode": "compatible",
        }
        with patch.object(
            registry,
            "releases",
            return_value=[registry.Release("3.0.0", NOW - timedelta(days=90))],
        ):
            with self.assertRaisesRegex(ValueError, "actual constraint"):
                api.query(self.root, request, now=NOW)
            with self.assertRaisesRegex(ValueError, "No eligible"):
                api.query(
                    self.root,
                    {
                        **request,
                        "constraint": {"range": "^2", "reason": "Required API version"},
                    },
                    now=NOW,
                )

    def test_old_github_release_with_new_tag_contents_is_ineligible(self):
        import source_updates

        with (
            patch.object(
                registry,
                "releases",
                return_value=[registry.Release("1.0.0", NOW - timedelta(days=90))],
            ),
            patch.object(registry, "github_commit", return_value="a" * 40),
            patch.object(
                source_updates, "commit_time", return_value=NOW - timedelta(days=1)
            ),
        ):
            with self.assertRaisesRegex(ValueError, "eligible|mature"):
                api.query(
                    self.root,
                    {
                        "schema": 1,
                        "operation": "select",
                        "provider": "github",
                        "package": "example/package",
                    },
                    now=NOW,
                )

    def test_wrapped_github_tags_keep_actual_identity_and_constraint(self):
        import source_github

        values = [
            registry.Release("6.1.0", NOW - timedelta(days=90), "swift-6.1-RELEASE"),
            registry.Release("7.0.0", NOW - timedelta(days=60), "swift-7.0-RELEASE"),
        ]
        request = {
            "schema": 1,
            "operation": "select",
            "provider": "github",
            "package": "example/compiler",
            "tag_pattern": r"^swift-(?P<version>\d+\.\d+(?:\.\d+)?)-RELEASE$",
            "constraint": {"range": "^6", "reason": "Selected SDK ABI"},
        }
        with (
            patch.object(source_github, "releases", return_value=values),
            patch.object(
                source_github,
                "bind",
                side_effect=lambda repo, item: registry.Release(
                    item.version, item.published, "a" * 40
                ),
            ),
        ):
            result = api.query(self.root, request, now=NOW)
            self.assertEqual(result["version"], "6.1.0")
            self.assertEqual(result["tag"], "swift-6.1-RELEASE")
            self.assertEqual(result["identity"], "a" * 40)
            result = api.query(
                self.root,
                {**request, "operation": "metadata", "version": "swift-7.0-RELEASE"},
                now=NOW,
            )
            self.assertEqual(result["version"], "7.0.0")

    def test_tag_pattern_cannot_change_another_provider_contract(self):
        with self.assertRaisesRegex(ValueError, "only for GitHub"):
            api.query(
                self.root,
                {
                    "schema": 1,
                    "operation": "select",
                    "provider": "npm",
                    "package": "sample",
                    "tag_pattern": "bad",
                },
                now=NOW,
            )


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ordered dependencies ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / "chainman.toml").write_text("schema=1\n")
        self.events = []
        self.settings = {
            "minimum_age_days": 30,
            "adapters": {"tools": {"adapter": "nix"}, "packages": {"adapter": "rust"}},
            "steps": [
                {"resolve": "tools"},
                {"resolve": "packages"},
                {"commands": [["generate"]], "targets": ["packages"]},
            ],
        }
        parent = self

        class Engine:
            @staticmethod
            def snapshot(root, spec):
                parent.events.append(("snapshot", spec["adapter"]))
                return {"old": spec["adapter"]}

            @staticmethod
            def resolve(root, spec, policy, now, **kwargs):
                parent.events.append(("resolve", spec["adapter"]))
                parent.assertEqual(api.instant(), NOW)
                if spec["adapter"] == "toolchain":
                    parent.assertEqual(kwargs, {"before": {"old": "toolchain"}})
                else:
                    parent.assertEqual(kwargs, {})

            @staticmethod
            def audit(root, spec, before, policy, now):
                parent.events.append(("audit", spec["adapter"]))
                parent.assertEqual(before, {"old": spec["adapter"]})

        self.engine = Engine

    def run_pipeline(self, extra=()):
        with (
            patch.object(api, "implementation", return_value=self.engine),
            patch.object(
                api.chainman,
                "run_hook",
                side_effect=lambda *a, **k: self.events.append(
                    ("generate", k["env"]["TOOLCHAIN_FRESH"])
                ),
            ),
            patch.object(api.tc, "environment", return_value={}),
        ):
            api.run_steps(self.root, self.settings, NOW, list(extra))

    def test_all_baselines_precede_mutation_and_all_audits_follow_generators(self):
        self.run_pipeline()
        self.assertEqual(
            self.events,
            [
                ("snapshot", "nix"),
                ("snapshot", "rust"),
                ("resolve", "nix"),
                ("resolve", "rust"),
                ("generate", "1"),
                ("audit", "nix"),
                ("audit", "rust"),
            ],
        )

    def test_sdk_receives_observation_from_before_nix_resolution(self):
        self.settings["adapters"]["sdk"] = {"adapter": "toolchain"}
        self.settings["steps"].insert(1, {"resolve": "sdk"})
        self.run_pipeline()
        self.assertLess(
            self.events.index(("snapshot", "toolchain")),
            self.events.index(("resolve", "nix")),
        )

    def test_sdk_resolve_command_passes_its_own_pre_update_observation(self):
        self.settings["adapters"]["sdk"] = {"adapter": "toolchain"}
        with (
            patch.dict(
                os.environ,
                CHAINMAN_UPDATE_ACTIVE="1",
                CHAINMAN_UPDATE_AT=NOW.isoformat(),
            ),
            patch.object(api, "policy", return_value=self.settings),
            patch.object(api, "implementation", return_value=self.engine),
        ):
            api.resolve_command(self.root, ["sdk"])
        self.assertEqual(
            self.events,
            [
                ("snapshot", "toolchain"),
                ("resolve", "toolchain"),
                ("audit", "toolchain"),
            ],
        )

    def test_target_selection_skips_unrelated_generators(self):
        self.run_pipeline(["--targets", "tools"])
        self.assertEqual(
            self.events, [("snapshot", "nix"), ("resolve", "nix"), ("audit", "nix")]
        )

    def test_explicit_only_adapters_require_named_selection_or_group(self):
        self.settings["adapters"]["packages"]["explicit_only"] = True
        self.settings["target_groups"] = {"optional": ["packages"]}
        self.assertEqual(api.selection(self.settings, [])[0], {"tools"})
        self.assertEqual(
            api.selection(self.settings, ["--targets", "all"])[0], {"tools"}
        )
        self.assertEqual(
            api.selection(self.settings, ["--targets", "packages"])[0], {"packages"}
        )
        self.assertEqual(
            api.selection(self.settings, ["--targets", "optional"])[0], {"packages"}
        )
        self.settings["adapters"]["packages"]["explicit_only"] = "false"
        with self.assertRaisesRegex(ValueError, "boolean"):
            api.selection(self.settings, [])

    def test_named_project_hook_does_not_require_a_package_adapter(self):
        self.settings["targets"] = ["assets"]
        self.settings["steps"].append({"commands": [["assets"]], "targets": ["assets"]})
        self.run_pipeline(
            ["--targets", "assets", "--target-policy", "assets=compatible"]
        )
        self.assertEqual(self.events, [("generate", "1")])

    def test_declared_hook_requires_a_selected_step(self):
        self.settings["targets"] = ["assets"]
        with self.assertRaisesRegex(ValueError, "missing"):
            self.run_pipeline(["--targets", "assets"])
        self.assertEqual(self.events, [])

    def test_bad_order_duplicate_and_missing_steps_fail_before_mutation(self):
        for steps in (
            [{"resolve": "packages"}, {"resolve": "tools"}],
            [{"resolve": "tools"}, {"resolve": "tools"}, {"resolve": "packages"}],
            [{"resolve": "tools"}],
        ):
            self.settings["steps"] = steps
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                self.run_pipeline()
            self.assertEqual(self.events, [])

    def test_audit_failure_is_not_hidden(self):
        with (
            patch.object(
                self.engine,
                "audit",
                side_effect=ValueError("Generator replaced selected artifact"),
            ),
            self.assertRaisesRegex(ValueError, "replaced"),
        ):
            self.run_pipeline()

    def test_environment_restored_after_failure(self):
        with (
            patch.dict(os.environ, {"CHAINMAN_UPDATE_AT": "previous"}),
            self.assertRaises(RuntimeError),
        ):
            with api.transaction_environment(self.root, NOW):
                raise RuntimeError("interruption")
        self.assertNotEqual(os.environ.get("CHAINMAN_UPDATE_AT"), NOW.isoformat())

    def test_unknown_target_or_policy_fails(self):
        for extra in (
            ["--targets", "missing"],
            ["--targets", "tools", "--target-policy", "packages=compatible"],
        ):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.run_pipeline(extra)


if __name__ == "__main__":
    unittest.main()
