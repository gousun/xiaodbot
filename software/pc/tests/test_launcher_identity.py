"""R14-8: one-click identity — never reuse a port just because it answers 200.

The launcher may only reuse a port when the payload proves *our* service or
*our* model file; anything else is refused as an unknown occupant (nothing is
killed). The maintained desktop entry uses the same identity checks before
reusing an existing service.
"""
from __future__ import annotations

import sys
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import one_click  # noqa: E402
import run_agent  # noqa: E402
import service as service_module  # noqa: E402



class FakeChild:
    def __init__(self) -> None:
        self.terminated = 0
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated += 1
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def service_spec():
    return one_click.ServiceSpec(
        name="pc_service", argv=("python", "service.py", "--serve"), port=8080,
        health_path="/api/agent/identity",
        expect_service=one_click.SERVICE_ID,
        expect_protocol=one_click.SERVICE_PROTOCOL)


def model_spec(model_path: str = "F:/models/qwen.gguf"):
    return one_click.ServiceSpec(
        name="local_model", argv=("llama-server.exe",), port=8081,
        health_path="/v1/models", expect_alias="xiaod-action",
        expect_model_path=model_path)


class IdentityConstantsTests(unittest.TestCase):
    def test_launcher_and_service_agree_on_the_identity(self) -> None:
        self.assertEqual(one_click.SERVICE_ID, service_module.SERVICE_ID)
        self.assertEqual(one_click.SERVICE_PROTOCOL,
                         service_module.SERVICE_PROTOCOL)

    def test_default_specs_use_the_identity_endpoint(self) -> None:
        specs = {spec.name: spec for spec in one_click.default_specs(
            ".", python_exe="python", model_port=9101, api_port=9102,
            model_file="F:/models/qwen.gguf")}
        pc = specs["pc_service"]
        self.assertEqual(pc.health_path, "/api/agent/identity")
        self.assertEqual(pc.expect_service, one_click.SERVICE_ID)
        self.assertEqual(pc.expect_protocol, one_click.SERVICE_PROTOCOL)
        model = specs["local_model"]
        self.assertEqual(model.expect_model_path, "F:/models/qwen.gguf")
        self.assertEqual(model.expect_alias, "xiaod-action")


class ServiceIdentityProbeTests(unittest.TestCase):
    def test_our_service_is_reused(self) -> None:
        def probe(host, port, path):
            return {"ok": True, "service": one_click.SERVICE_ID,
                    "protocol": one_click.SERVICE_PROTOCOL}

        pops = []
        launcher = one_click.Launcher(
            probe=probe, popen=lambda *a, **k: pops.append(a) or FakeChild())
        result = launcher.start([service_spec()])
        self.assertTrue(result["ok"])
        self.assertEqual(result["reused"], ["pc_service"])
        self.assertEqual(pops, [])

    def test_a_plain_200_is_not_reused(self) -> None:
        def probe(host, port, path):
            return {"ok": True}          # e.g. an old trial_no_memory server

        pops = []
        launcher = one_click.Launcher(
            probe=probe, popen=lambda *a, **k: pops.append(a) or FakeChild())
        result = launcher.start([service_spec()])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "port_conflict")
        self.assertEqual(pops, [], "an unknown occupant is never replaced")
        self.assertEqual(launcher.check([service_spec()])["services"][0]["state"],
                         "unknown_occupant")

    def test_a_different_protocol_is_not_reused(self) -> None:
        def probe(host, port, path):
            return {"ok": True, "service": one_click.SERVICE_ID,
                    "protocol": "xiaod.final.service/1"}

        launcher = one_click.Launcher(probe=probe, popen=lambda *a, **k: FakeChild())
        plan = launcher.check([service_spec()])
        self.assertEqual(plan["services"][0]["state"], "unknown_occupant")


class ModelIdentityProbeTests(unittest.TestCase):
    def test_matching_alias_and_model_path_is_reused(self) -> None:
        def probe(host, port, path):
            if path == "/props":
                return {"model_path": "F:/MODELS/qwen.gguf"}
            return {"data": [{"id": "xiaod-action"}]}

        launcher = one_click.Launcher(probe=probe,
                                      popen=lambda *a, **k: FakeChild())
        result = launcher.start([model_spec()])
        self.assertTrue(result["ok"])
        self.assertEqual(result["reused"], ["local_model"])

    def test_wrong_model_file_is_refused(self) -> None:
        def probe(host, port, path):
            if path == "/props":
                return {"model_path": "F:/models/other.gguf"}
            return {"data": [{"id": "xiaod-action"}]}

        pops = []
        launcher = one_click.Launcher(
            probe=probe, popen=lambda *a, **k: pops.append(a) or FakeChild())
        result = launcher.start([model_spec()])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "port_conflict")
        self.assertEqual(pops, [])

    def test_missing_model_identity_is_refused(self) -> None:
        def probe(host, port, path):
            if path == "/props":
                return {"model_alias": "xiaod-action"}
            return {"data": [{"id": "xiaod-action"}]}

        launcher = one_click.Launcher(probe=probe,
                                      popen=lambda *a, **k: FakeChild())
        plan = launcher.check([model_spec()])
        self.assertEqual(plan["services"][0]["state"], "unknown_occupant")


class LaunchPassThroughTests(unittest.TestCase):
    def test_launcher_passes_the_model_url_and_name_to_the_service(self) -> None:
        captured = {}

        class FakeLauncher:
            def __init__(self, *args, **kwargs):
                pass

            def start(self, specs, dry_run=False):
                captured["specs"] = specs
                return {"ok": True, "dry_run": True, "services": [], "reused": [],
                        "would_start": []}

        with unittest.mock.patch.object(one_click, "Launcher", FakeLauncher):
            code = run_agent.main(["--dry-run", "--model-port", "9301",
                                   "--port", "9302"])
        self.assertEqual(code, 0)
        pc = [spec for spec in captured["specs"] if spec.name == "pc_service"][0]
        argv = list(pc.argv)
        self.assertEqual(argv[argv.index("--model-url") + 1],
                         "http://127.0.0.1:9301/v1")
        self.assertEqual(argv[argv.index("--model-name") + 1], "xiaod-action")
        self.assertEqual(pc.port, 9302)


if __name__ == "__main__":
    unittest.main()
