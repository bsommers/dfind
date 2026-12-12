"""Unit tests for dfind."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from dfind import cli  # noqa: E402


SAMPLE_CATALOG = {
    "schema_version": "1.0",
    "tools": [
        {
            "name": "win-devvm",
            "path": "~/src/infra/win-devvm",
            "remote": "github.com/acme/win-devvm",
            "owner": "acme",
            "category": "cross-platform-vm",
            "capabilities": ["windows-vm", "msvc-build"],
            "lifecycle_phases": ["build", "test", "ci", "release"],
            "tags": ["windows", "vm", "kvm", "msvc"],
            "summary": "Unattended Windows 11 dev VM provisioner with MSVC and Rust.",
        },
        {
            "name": "cvm",
            "path": "~/src/ai/projects/cvm",
            "remote": "github.com/bsommers/cvm",
            "category": "vm-sandbox",
            "capabilities": ["sandbox", "snapshot"],
            "lifecycle_phases": ["plan", "build", "execute", "test"],
            "tags": ["vm", "kvm", "docker"],
            "summary": "Code Virtual Machine automated VM and container sandbox runner.",
        },
        {
            "name": "flowscope",
            "path": "~/src/sec/flowscope",
            "remote": "github.com/secops/flowscope",
            "owner": "secops",
            "category": "static-analysis",
            "capabilities": ["sast", "taint-analysis"],
            "lifecycle_phases": ["build", "test", "ci"],
            "tags": ["security", "sarif", "scanner"],
            "summary": "Static analysis security scanner emitting SARIF.",
        },
    ],
}


class DfindTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.catalog_file = self.tmp_path / "catalog.json"
        self.catalog_file.write_text(json.dumps(SAMPLE_CATALOG), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resolve_catalog_order_dboot_and_seed_fallback(self) -> None:
        fake_home = self.tmp_path / "home"
        dboot_path = fake_home / ".local" / "share" / "dboot" / "catalog.json"
        seed_path = fake_home / "src" / "swe-skills-2" / "docs" / "tool-registry.seed.json"
        seed_path.parent.mkdir(parents=True)
        seed_path.write_text(json.dumps(SAMPLE_CATALOG), encoding="utf-8")

        with patch.object(Path, "home", return_value=fake_home), patch.dict(
            os.environ, {}, clear=True
        ):
            self.assertEqual(cli.resolve_catalog_path(), seed_path)
            dboot_path.parent.mkdir(parents=True)
            dboot_path.write_text(json.dumps(SAMPLE_CATALOG), encoding="utf-8")
            self.assertEqual(cli.resolve_catalog_path(), dboot_path)

    def test_deterministic_scoring_windows_build_vm_no_llm(self) -> None:
        with patch("dfind.cli.subprocess.run") as mock_run:
            payload = cli.run_search(
                "windows build vm", catalog_path=self.catalog_file, top=3
            )
        mock_run.assert_not_called()
        self.assertEqual(payload["mode"], "deterministic")
        self.assertIsNone(payload["provider"])
        self.assertLess(payload["elapsed_ms"], 100.0)
        self.assertGreaterEqual(len(payload["matches"]), 1)
        self.assertEqual(payload["matches"][0]["name"], "win-devvm")

    def test_scoring_fields_capabilities_owner_remote(self) -> None:
        p_cap = cli.run_search("taint-analysis", catalog_path=self.catalog_file, no_agentic=True)
        self.assertEqual(p_cap["matches"][0]["name"], "flowscope")
        self.assertIn("capabilities", p_cap["matches"][0]["matched_fields"])

        # Owner derived from remote when explicit owner is absent (cvm -> bsommers)
        p_owner = cli.run_search("bsommers", catalog_path=self.catalog_file, no_agentic=True)
        self.assertEqual(p_owner["matches"][0]["name"], "cvm")
        self.assertIn("owner", p_owner["matches"][0]["matched_fields"])

    def test_filters_cap_phase_owner(self) -> None:
        p1 = cli.run_search(
            "",
            catalog_path=self.catalog_file,
            caps=["kvm"],
            phases=["release"],
            owner="acme",
        )
        self.assertEqual([m["name"] for m in p1["matches"]], ["win-devvm"])

        # Derived owner filter via remote
        p2 = cli.run_search("", catalog_path=self.catalog_file, owner="bsommers")
        self.assertEqual([m["name"] for m in p2["matches"]], ["cvm"])

    def test_no_agentic_suppresses_fallback_on_zero_hits(self) -> None:
        with patch("dfind.cli.subprocess.run") as mock_run:
            payload = cli.run_search(
                "nonexistent quantum compiler",
                catalog_path=self.catalog_file,
                no_agentic=True,
            )
        mock_run.assert_not_called()
        self.assertEqual(payload["mode"], "deterministic")
        self.assertEqual(payload["matches"], [])

    def test_agentic_fallback_on_zero_hits_and_grounding(self) -> None:
        def fake_which(name: str) -> str | None:
            return f"/usr/local/bin/{name}" if name in {"claude", "cursor-agent"} else None

        fake_stdout = json.dumps(
            {
                "matches": [
                    {"name": "flowscope", "reason": "Static taint scanner"},
                    {"name": "hallucinated-tool", "reason": "Not in catalog"},
                ]
            }
        )
        completed = subprocess.CompletedProcess(
            args=["claude"], returncode=0, stdout=fake_stdout, stderr=""
        )

        with patch("dfind.cli.shutil.which", side_effect=fake_which), patch(
            "dfind.cli.subprocess.run", return_value=completed
        ) as mock_run:
            payload = cli.run_search(
                "audit tainted dataflow",
                catalog_path=self.catalog_file,
                provider="auto",
                top=5,
            )

        self.assertEqual(payload["mode"], "agentic")
        self.assertEqual(payload["provider"], "claude")
        self.assertEqual([m["name"] for m in payload["matches"]], ["flowscope"])
        self.assertEqual(payload["matches"][0]["reason"], "Static taint scanner")
        called_cmd = mock_run.call_args[0][0]
        self.assertEqual(called_cmd[:2], ["claude", "-p"])
        self.assertEqual(called_cmd[3:], ["--output-format", "text"])

    def test_forced_agentic_provider_priority_and_top25_cap(self) -> None:
        many = {
            "tools": [
                {"name": f"tool-{i:02d}", "summary": f"Summary {i}"} for i in range(40)
            ]
        }
        many_file = self.tmp_path / "many.json"
        many_file.write_text(json.dumps(many), encoding="utf-8")

        def fake_which(name: str) -> str | None:
            return f"/usr/bin/{name}" if name in {"agy", "claude"} else None

        completed = subprocess.CompletedProcess(
            args=["agy"],
            returncode=0,
            stdout='```json\n{"matches":[{"name":"tool-00","reason":"Best"}]}\n```',
            stderr="",
        )
        with patch("dfind.cli.shutil.which", side_effect=fake_which), patch(
            "dfind.cli.subprocess.run", return_value=completed
        ) as mock_run:
            payload = cli.run_search(
                "tool-00",
                catalog_path=many_file,
                agentic=True,
                provider="auto",
            )

        self.assertEqual(payload["mode"], "agentic")
        self.assertEqual(payload["provider"], "agy")
        self.assertEqual(payload["matches"][0]["name"], "tool-00")
        prompt_arg = mock_run.call_args[0][0][2]
        catalog_part = prompt_arg.split("Catalog: ", 1)[1]
        self.assertEqual(len(json.loads(catalog_part)), 25)

    def test_cursor_provider_alias_and_cli_exit_codes(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["cursor-agent"],
            returncode=0,
            stdout='{"matches":[{"name":"cvm","reason":"VM sandbox"}]}',
            stderr="",
        )
        with patch(
            "dfind.cli.shutil.which",
            side_effect=lambda b: "/usr/bin/cursor-agent" if b == "cursor-agent" else None,
        ), patch("dfind.cli.subprocess.run", return_value=completed):
            rc = cli.main(
                [
                    "sandbox",
                    "--catalog",
                    str(self.catalog_file),
                    "--agentic",
                    "--provider",
                    "cursor",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)

        self.assertEqual(cli.main([]), 2)
        self.assertEqual(cli.main(["vm", "--top", "0"]), 2)

    def test_seed_catalog_integration(self) -> None:
        seed = Path.home() / "src" / "swe-skills-2" / "docs" / "tool-registry.seed.json"
        if not seed.is_file():
            self.skipTest("seed catalog not present")
        payload = cli.run_search("windows build vm", catalog_path=seed, top=5)
        self.assertEqual(payload["mode"], "deterministic")
        self.assertLess(payload["elapsed_ms"], 100.0)
        names = [m["name"] for m in payload["matches"]]
        self.assertIn("win-devvm", names[:3])
        self.assertIn("prov-vms", names[:4])


if __name__ == "__main__":
    unittest.main()
