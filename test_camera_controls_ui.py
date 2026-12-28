"""Tests for always-visible Arm/Disarm status bar and per-camera settings API/UI."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ["BLINK_BOOTSTRAP"] = "none"
_TEST_HOME = tempfile.TemporaryDirectory(prefix="blink-camera-controls-")
os.environ["BLINK_HOME"] = _TEST_HOME.name

import serve  # noqa: E402
import watch  # noqa: E402


class _FakeCamera:
    def __init__(self, *, product_type="lotus", camera_type="doorbell",
                 night_vision_res=None, set_nv_res=None,
                 floodlight_enabled=None, set_fl_res=None):
        self.product_type = product_type
        self.camera_type = camera_type
        self._night_vision_res = night_vision_res
        self._set_nv_res = set_nv_res
        self.floodlight_enabled = floodlight_enabled
        self._set_fl_res = set_fl_res
        self.nv_calls = []
        self.fl_calls = []

    async def night_vision(self):
        return self._night_vision_res

    async def async_set_night_vision(self, value):
        self.nv_calls.append(value)
        if self._set_nv_res is not None and value in ("off", "on", "auto"):
            self._night_vision_res = {"illuminator_enable": value}
        return self._set_nv_res

    async def async_set_floodlight(self, enable):
        self.fl_calls.append(enable)
        if self._set_fl_res is not None:
            self.floodlight_enabled = bool(enable)
        return self._set_fl_res


class TestCameraConfigAPI(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="blink_camcfg_")
        self.root = Path(self.tmp_dir.name)
        self.paths = {
            "input": self.root / "clips",
            "normalized": self.root / "normalized",
            "excluded": self.root / "excluded",
            "thumbs": self.root / "thumbs",
            "direct": self.root / "direct",
        }
        for path in self.paths.values():
            path.mkdir(parents=True, exist_ok=True)
        self.blink = SimpleNamespace(sync={})
        self.patch_call = mock.patch.object(
            serve.BLINK, "call",
            side_effect=lambda factory, timeout=60.0: asyncio.run(factory(self.blink)),
        )
        self.patch_call.start()
        self.addCleanup(self.patch_call.stop)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def build_handler(self, *, system_armed=True, camera_armed=True, model="Blink Doorbell"):
        handler = serve.Handler.__new__(serve.Handler)
        handler.paths = self.paths
        handler.initial_setup = False
        handler.timezone = "UTC"
        handler.headers = {
            "Host": "127.0.0.1",
            "X-Blink-Token": serve.TOKEN,
        }
        handler.system_state = lambda: {
            "systems": [{
                "name": "Home",
                "key": "sys-1",
                "armed": system_armed,
                "cameras": [{
                    "name": "Front Door",
                    "key": "cam-1",
                    "armed": camera_armed,
                    "offline": False,
                    "model": model,
                }],
            }],
        }
        return handler

    def call_get(self, handler, path):
        handler.path = path
        responses = []
        handler.send_json = lambda payload, code=200: responses.append((code, payload))
        handler.do_GET()
        return responses[0]

    def call_post(self, handler, path, payload):
        body = json.dumps(payload).encode("utf-8")
        handler.path = path
        handler.headers = {
            **handler.headers,
            "Content-Length": str(len(body)),
            "Content-Type": "application/json",
            "X-Blink-Token": serve.TOKEN,
        }
        handler.rfile = io.BytesIO(body)
        responses = []
        handler.send_json = lambda payload, code=200: responses.append((code, payload))
        handler.do_POST()
        return responses[0]

    def test_get_camera_config_requires_name(self):
        handler = self.build_handler()
        code, res = self.call_get(handler, "/api/camera-config")
        self.assertEqual(code, 400)
        self.assertIn("error", res)

    def test_get_camera_config_unknown_camera_returns_503(self):
        handler = self.build_handler()
        with mock.patch.object(serve.BLINK, "find_camera", side_effect=RuntimeError("Unknown camera")):
            code, res = self.call_get(handler, "/api/camera-config?name=missing")
        self.assertEqual(code, 503)
        self.assertIn("Unknown camera", res["error"])

    def test_get_camera_config_lotus_doorbell(self):
        handler = self.build_handler()
        cam = _FakeCamera(product_type="lotus", camera_type="doorbell")
        with mock.patch.object(serve.BLINK, "find_camera", return_value=(None, cam)):
            code, res = self.call_get(handler, "/api/camera-config?name=cam-1")
        self.assertEqual(code, 200)
        self.assertEqual(res["config"]["product_type"], "lotus")
        self.assertFalse(res["config"]["supports_night_vision"])
        self.assertFalse(res["config"]["supports_floodlight"])
        self.assertEqual(res["camera"]["key"], "cam-1")
        self.assertTrue(res["system"]["armed"])

    def test_get_camera_config_owl_and_catalina_night_vision(self):
        for ptype in ("owl", "catalina"):
            with self.subTest(product_type=ptype):
                handler = self.build_handler(model=ptype)
                cam = _FakeCamera(
                    product_type=ptype,
                    camera_type="mini" if ptype == "owl" else "default",
                    night_vision_res={"illuminator_enable": "auto"},
                )
                with mock.patch.object(serve.BLINK, "find_camera", return_value=(None, cam)):
                    code, res = self.call_get(handler, "/api/camera-config?name=cam-1")
                self.assertEqual(code, 200)
                self.assertTrue(res["config"]["supports_night_vision"])
                self.assertEqual(res["config"]["night_vision"], "auto")
                self.assertFalse(res["config"]["supports_floodlight"])

    def test_get_camera_config_superior_floodlight(self):
        handler = self.build_handler(model="superior")
        cam = _FakeCamera(product_type="superior", camera_type="default", floodlight_enabled=True)
        with mock.patch.object(serve.BLINK, "find_camera", return_value=(None, cam)):
            code, res = self.call_get(handler, "/api/camera-config?name=cam-1")
        self.assertEqual(code, 200)
        self.assertTrue(res["config"]["supports_floodlight"])
        self.assertIs(res["config"]["floodlight_enabled"], True)

    def test_post_camera_config_validations(self):
        handler = self.build_handler()
        for payload in (
            {},
            {"name": "cam-1"},
            {"name": "cam-1", "night_vision": "bright"},
            {"name": "cam-1", "floodlight": "yes"},
        ):
            with self.subTest(payload=payload):
                code, res = self.call_post(handler, "/api/camera-config", payload)
                self.assertEqual(code, 400)
                self.assertIn("error", res)

    def test_post_camera_config_unsupported_model_returns_503(self):
        handler = self.build_handler()
        cam = _FakeCamera(product_type="lotus", camera_type="doorbell")
        with mock.patch.object(serve.BLINK, "find_camera", return_value=(None, cam)):
            code1, _ = self.call_post(handler, "/api/camera-config", {"name": "cam-1", "night_vision": "on"})
            code2, _ = self.call_post(handler, "/api/camera-config", {"name": "cam-1", "floodlight": True})
        self.assertEqual(code1, 503)
        self.assertEqual(code2, 503)

    def test_post_camera_config_updates_night_vision_and_floodlight(self):
        handler = self.build_handler(model="owl")
        owl_cam = _FakeCamera(
            product_type="owl", camera_type="mini",
            night_vision_res={"illuminator_enable": "off"},
            set_nv_res={"ok": True},
        )
        with mock.patch.object(serve.BLINK, "find_camera", return_value=(None, owl_cam)):
            code, res = self.call_post(handler, "/api/camera-config", {"name": "cam-1", "night_vision": "on"})
        self.assertEqual(code, 200)
        self.assertEqual(owl_cam.nv_calls, ["on"])
        self.assertEqual(res["config"]["night_vision"], "on")

        sup_cam = _FakeCamera(
            product_type="superior", camera_type="default",
            floodlight_enabled=False, set_fl_res={"id": 1},
        )
        with mock.patch.object(serve.BLINK, "find_camera", return_value=(None, sup_cam)):
            code, res = self.call_post(handler, "/api/camera-config", {"name": "cam-1", "floodlight": True})
        self.assertEqual(code, 200)
        self.assertEqual(sup_cam.fl_calls, [True])
        self.assertIs(res["config"]["floodlight_enabled"], True)

    def test_post_camera_config_none_refusal_returns_503(self):
        handler = self.build_handler(model="catalina")
        cam = _FakeCamera(
            product_type="catalina", camera_type="default",
            night_vision_res={"illuminator_enable": "auto"},
            set_nv_res=None,
        )
        with mock.patch.object(serve.BLINK, "find_camera", return_value=(None, cam)):
            code, res = self.call_post(handler, "/api/camera-config", {"name": "cam-1", "night_vision": "off"})
        self.assertEqual(code, 503)
        self.assertIn("error", res)


class TestCameraControlsUI(unittest.TestCase):
    def test_html_elements_present_in_page(self):
        for marker in (
            'id="systemStatusBar"',
            'id="cameraSettingsDialog"',
            'id="cameraSettingsStatus"',
            'id="cameraSettingsControls"',
            'id="cameraSettingsExtras"',
            'id="cameraSettingsRefresh"',
            'id="cameraSettingsClose"',
        ):
            self.assertIn(marker, serve.PAGE)

    def test_render_system_status_bar_behavior_in_node(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node introuvable")
        source = (Path(__file__).parent / "serve_app.js").read_text(encoding="utf-8")
        patterns = [
            r"^const I18N = \{.*?^\};",
            r"^function t\(k\) \{[^\n]*\}$",
            r"^function renderSystemStatusBar\(\) \{.*?^\}",
        ]
        code = "\n".join(re.search(p, source, re.M | re.S).group(0) for p in patterns)
        script = f"""
let _lang = "en";
const bar = {{ hidden: true, innerHTML: "" }};
const $ = (id) => (id === "systemStatusBar" ? bar : null);
const h = (v) => String(v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const estMasquee = (name) => name === "HiddenCam";
const comparerCamerasDirect = (a, b) => String(a.name).localeCompare(String(b.name));
let system = null;
let _systemNotice = null;
{code}

const out = {{}};
renderSystemStatusBar();
out.emptyHidden = bar.hidden;

system = {{
  systems: [{{
    name: "Home",
    key: "sys-1",
    armed: true,
    cameras: [
      {{ name: "Front Door", key: "cam-door", armed: true, offline: false }},
      {{ name: "Backyard", key: "cam-back", armed: false, offline: true }},
      {{ name: "HiddenCam", key: "cam-hidden", armed: true, offline: false }},
    ],
  }}]
}};
renderSystemStatusBar();
out.armedShown = !bar.hidden;
out.armedHtml = bar.innerHTML;

system.systems[0].armed = false;
_systemNotice = {{ kind: "warning", text: "No Cameras Enabled for Motion" }};
renderSystemStatusBar();
out.warningHtml = bar.innerHTML;

_systemNotice = {{ kind: "error", text: "System is busy" }};
renderSystemStatusBar();
out.errorHtml = bar.innerHTML;

_systemNotice = null;
renderSystemStatusBar();
out.disarmedHtml = bar.innerHTML;

console.log(JSON.stringify(out));
"""
        proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", check=True)
        out = json.loads(proc.stdout)
        self.assertTrue(out["emptyHidden"])
        self.assertTrue(out["armedShown"])
        self.assertIn("Armed", out["armedHtml"])
        self.assertIn(">Disarm</button>", out["armedHtml"])
        self.assertIn("Motion: ON", out["armedHtml"])
        self.assertIn("Motion: OFF", out["armedHtml"])
        self.assertIn("OFFLINE", out["armedHtml"])
        self.assertIn('data-action="camera-settings"', out["armedHtml"])
        self.assertNotIn("HiddenCam", out["armedHtml"])
        self.assertNotIn("sysNotice", out["armedHtml"])
        self.assertIn("sysNotice warning", out["warningHtml"])
        self.assertIn("Blink: No Cameras Enabled for Motion", out["warningHtml"])
        self.assertIn('data-action="dismiss-notice"', out["warningHtml"])
        self.assertIn("sysNotice error", out["errorHtml"])
        self.assertIn("Blink: System is busy", out["errorHtml"])
        self.assertIn("Disarmed", out["disarmedHtml"])
        self.assertIn(">Arm</button>", out["disarmedHtml"])
        self.assertIn("no effect, system disarmed", out["disarmedHtml"])
        self.assertNotIn("sysNotice", out["disarmedHtml"])


class TestSyncLessArmedState(unittest.TestCase):
    def test_system_state_uses_homescreen_networks_armed_over_stale_sync_arm(self):
        cam = SimpleNamespace(
            name="Doorbell",
            device_id="167612",
            network_id="498256",
            motion_enabled=True,
            attributes={},
        )
        sync = SimpleNamespace(
            name="Doorbell",
            network_id="498256",
            sync_id="167612",
            arm=True,
            cameras={"Doorbell": cam},
            get_network_info=mock.AsyncMock(return_value=True),
        )
        for net_armed in (False, True):
            with self.subTest(net_armed=net_armed):
                blink = SimpleNamespace(
                    sync={"Doorbell": sync},
                    homescreen={
                        "networks": [{"id": 498256, "armed": net_armed}],
                        "doorbells": [{
                            "id": 167612,
                            "network_id": 498256,
                            "name": "Doorbell",
                            "enabled": True,
                            "status": "online",
                        }],
                    },
                    get_homescreen=mock.AsyncMock(),
                )
                handler = serve.Handler.__new__(serve.Handler)
                handler.paths = {}
                handler.timezone = serve.ZoneInfo("UTC")
                with mock.patch.object(serve, "read_entries", return_value=[]), \
                     mock.patch.object(serve, "provenances", return_value={}), \
                     mock.patch.object(serve.runtime, "passages", return_value={}), \
                     mock.patch.object(serve.runtime, "lire_reglages", return_value={}), \
                     mock.patch.object(serve.BLINK, "call", side_effect=lambda fn, timeout=60.0: asyncio.run(fn(blink))):
                    state = handler.system_state()
                self.assertEqual(state["systems"][0]["armed"], net_armed)

    def test_system_state_falls_back_to_sync_arm_without_networks_entry(self):
        sync = SimpleNamespace(
            name="Home",
            network_id="701",
            sync_id="901",
            arm=True,
            cameras={},
            get_network_info=mock.AsyncMock(return_value=True),
        )
        blink = SimpleNamespace(
            sync={"Home": sync},
            homescreen={},
            get_homescreen=mock.AsyncMock(),
        )
        handler = serve.Handler.__new__(serve.Handler)
        handler.paths = {}
        handler.timezone = serve.ZoneInfo("UTC")
        with mock.patch.object(serve, "read_entries", return_value=[]), \
             mock.patch.object(serve, "provenances", return_value={}), \
             mock.patch.object(serve.runtime, "passages", return_value={}), \
             mock.patch.object(serve.runtime, "lire_reglages", return_value={}), \
             mock.patch.object(serve.BLINK, "call", side_effect=lambda fn, timeout=60.0: asyncio.run(fn(blink))):
            state = handler.system_state()
        self.assertIs(state["systems"][0]["armed"], True)

    def test_set_armed_system_raises_on_blink_error_dict_and_post_returns_503(self):
        sync = SimpleNamespace(
            name="Doorbell",
            network_id="498256",
            sync_id="167612",
            arm=True,
            cameras={},
            async_arm=mock.AsyncMock(return_value={"code": 307, "message": "System is busy"}),
            get_network_info=mock.AsyncMock(return_value=True),
        )
        blink = SimpleNamespace(sync={"Doorbell": sync})
        handler = serve.Handler.__new__(serve.Handler)
        handler.paths = {}
        handler.headers = {"Host": "127.0.0.1", "X-Blink-Token": serve.TOKEN}
        with mock.patch.object(serve.BLINK, "find_system", return_value=sync), \
             mock.patch.object(serve.BLINK, "call", side_effect=lambda fn, timeout=60.0: asyncio.run(fn(blink))):
            with self.assertRaisesRegex(RuntimeError, "System is busy"):
                handler.set_armed("system", "sys-key", False)

            body = json.dumps({"scope": "system", "name": "sys-key", "armed": False}).encode("utf-8")
            handler.path = "/api/arm"
            handler.headers = {**handler.headers, "Content-Length": str(len(body)), "Content-Type": "application/json"}
            handler.rfile = io.BytesIO(body)
            responses = []
            handler.send_json = lambda payload, code=200: responses.append((code, payload))
            handler.do_POST()
        self.assertEqual(responses, [(503, {"error": "System is busy"})])

    def test_watch_photos_cameras_reads_system_armed_from_homescreen_networks(self):
        cam = SimpleNamespace(
            device_id="167612",
            network_id="498256",
            motion_enabled=True,
            attributes={},
        )
        sync = SimpleNamespace(network_id="498256", arm=True, cameras={"Doorbell": cam})
        blink = SimpleNamespace(sync={"Doorbell": sync})
        home = {
            "networks": [{"id": 498256, "armed": False}],
            "doorbells": [{
                "id": 167612,
                "network_id": 498256,
                "name": "Doorbell",
                "enabled": True,
                "status": "online",
                "battery": "ok",
            }],
        }
        photos = watch._photos_cameras(blink, home)
        self.assertIs(photos["Doorbell"]["system_armed"], False)
        self.assertIs(photos["Doorbell"]["armed"], True)

    def test_post_arm_returns_200_with_warning_when_state_actually_changed_despite_blink_message(self):
        sync = SimpleNamespace(
            name="Doorbell",
            network_id="498256",
            sync_id="167612",
            arm=True,
            cameras={},
            async_arm=mock.AsyncMock(return_value={"message": "No Cameras Enabled for Motion"}),
            get_network_info=mock.AsyncMock(return_value=True),
        )
        blink = SimpleNamespace(
            sync={"Doorbell": sync},
            homescreen={"networks": [{"id": 498256, "armed": False}]},
            get_homescreen=mock.AsyncMock(),
        )
        handler = serve.Handler.__new__(serve.Handler)
        handler.paths = {}
        handler.timezone = serve.ZoneInfo("UTC")
        handler.headers = {"Host": "127.0.0.1", "X-Blink-Token": serve.TOKEN}
        with mock.patch.object(serve, "read_entries", return_value=[]), \
             mock.patch.object(serve, "provenances", return_value={}), \
             mock.patch.object(serve.runtime, "passages", return_value={}), \
             mock.patch.object(serve.runtime, "lire_reglages", return_value={}), \
             mock.patch.object(serve.BLINK, "find_system", return_value=sync), \
             mock.patch.object(serve.BLINK, "call", side_effect=lambda fn, timeout=60.0: asyncio.run(fn(blink))):
            body = json.dumps({"scope": "system", "name": "sys-key", "armed": False}).encode("utf-8")
            handler.path = "/api/arm"
            handler.headers = {**handler.headers, "Content-Length": str(len(body)), "Content-Type": "application/json"}
            handler.rfile = io.BytesIO(body)
            responses = []
            handler.send_json = lambda payload, code=200: responses.append((code, payload))
            handler.do_POST()
        self.assertEqual(len(responses), 1)
        code, res = responses[0]
        self.assertEqual(code, 200)
        self.assertEqual(res["warning"], "No Cameras Enabled for Motion")
        self.assertIs(res["systems"][0]["armed"], False)

    def test_set_armed_system_wakes_syncless_doorbell_with_snap_picture(self):
        for armed, reponse in (
            (True, {"id": 100}),
            (False, {"id": 101}),
            (True, {"message": "No Cameras Enabled for Motion"}),
            (False, {"message": "No Cameras Enabled for Motion"}),
        ):
            with self.subTest(armed=armed, reponse=reponse):
                cam = SimpleNamespace(
                    name="Doorbell",
                    camera_type="doorbell",
                    product_type="lotus",
                    snap_picture=mock.AsyncMock(return_value={"id": 200, "command": "thumbnail"}),
                )
                sync = SimpleNamespace(
                    name="Doorbell",
                    network_id="498256",
                    sync_id="167612",
                    arm=not armed,
                    cameras={"Doorbell": cam},
                    async_arm=mock.AsyncMock(return_value=reponse),
                    get_network_info=mock.AsyncMock(return_value=True),
                )
                blink = SimpleNamespace(
                    sync={"Doorbell": sync},
                    homescreen={"networks": [{"id": 498256, "armed": armed}], "sync_modules": []},
                    get_homescreen=mock.AsyncMock(),
                )
                handler = serve.Handler.__new__(serve.Handler)
                handler.paths = {}
                with mock.patch.object(serve.BLINK, "find_system", return_value=sync), \
                     mock.patch.object(serve.BLINK, "call", side_effect=lambda fn, timeout=60.0: asyncio.run(fn(blink))):
                    warning = handler.set_armed("system", "sys-key", armed)
                cam.snap_picture.assert_awaited_once()
                if "message" in reponse:
                    self.assertEqual(warning, reponse["message"])
                else:
                    self.assertIsNone(warning)

    def test_set_armed_system_skips_snap_when_sync_module_present(self):
        cam = SimpleNamespace(
            name="Doorbell",
            camera_type="doorbell",
            product_type="lotus",
            snap_picture=mock.AsyncMock(),
        )
        sync = SimpleNamespace(
            name="Home",
            network_id="498256",
            sync_id="900",
            arm=False,
            cameras={"Doorbell": cam},
            async_arm=mock.AsyncMock(return_value={"id": 100}),
            get_network_info=mock.AsyncMock(return_value=True),
        )
        blink = SimpleNamespace(
            sync={"Home": sync},
            homescreen={
                "networks": [{"id": 498256, "armed": True}],
                "sync_modules": [{"id": 900, "network_id": 498256}],
            },
            get_homescreen=mock.AsyncMock(),
        )
        handler = serve.Handler.__new__(serve.Handler)
        handler.paths = {}
        with mock.patch.object(serve.BLINK, "find_system", return_value=sync), \
             mock.patch.object(serve.BLINK, "call", side_effect=lambda fn, timeout=60.0: asyncio.run(fn(blink))):
            warning = handler.set_armed("system", "sys-key", True)
        self.assertIsNone(warning)
        cam.snap_picture.assert_not_awaited()

    def test_set_armed_system_ignores_snap_picture_failure_after_arm_succeeds(self):
        for exc in (RuntimeError("timeout"), asyncio.TimeoutError()):
            with self.subTest(exc=type(exc).__name__):
                cam = SimpleNamespace(
                    name="Doorbell",
                    camera_type="doorbell",
                    product_type="lotus",
                    snap_picture=mock.AsyncMock(side_effect=exc),
                )
                sync = SimpleNamespace(
                    name="Doorbell",
                    network_id="498256",
                    sync_id="167612",
                    arm=False,
                    cameras={"Doorbell": cam},
                    async_arm=mock.AsyncMock(return_value={"id": 100}),
                    get_network_info=mock.AsyncMock(return_value=True),
                )
                blink = SimpleNamespace(
                    sync={"Doorbell": sync},
                    homescreen={"networks": [{"id": 498256, "armed": True}], "sync_modules": []},
                    get_homescreen=mock.AsyncMock(),
                )
                handler = serve.Handler.__new__(serve.Handler)
                handler.paths = {}
                with mock.patch.object(serve.BLINK, "find_system", return_value=sync), \
                     mock.patch.object(serve.BLINK, "call", side_effect=lambda fn, timeout=60.0: asyncio.run(fn(blink))), \
                     mock.patch.object(serve, "_journal_direct") as journal:
                    warning = handler.set_armed("system", "sys-key", True)
                self.assertIsNone(warning)
                cam.snap_picture.assert_awaited_once()
                journal.assert_called_once()

    def test_set_armed_system_does_not_snap_when_arm_failed(self):
        cam = SimpleNamespace(
            name="Doorbell",
            camera_type="doorbell",
            product_type="lotus",
            snap_picture=mock.AsyncMock(),
        )
        sync = SimpleNamespace(
            name="Doorbell",
            network_id="498256",
            sync_id="167612",
            arm=True,
            cameras={"Doorbell": cam},
            async_arm=mock.AsyncMock(return_value={"code": 307, "message": "System is busy"}),
            get_network_info=mock.AsyncMock(return_value=True),
        )
        blink = SimpleNamespace(
            sync={"Doorbell": sync},
            homescreen={"networks": [{"id": 498256, "armed": True}], "sync_modules": []},
            get_homescreen=mock.AsyncMock(),
        )
        handler = serve.Handler.__new__(serve.Handler)
        handler.paths = {}
        with mock.patch.object(serve.BLINK, "find_system", return_value=sync), \
             mock.patch.object(serve.BLINK, "call", side_effect=lambda fn, timeout=60.0: asyncio.run(fn(blink))):
            with self.assertRaisesRegex(RuntimeError, "System is busy"):
                handler.set_armed("system", "sys-key", False)
        cam.snap_picture.assert_not_awaited()

    def test_set_armed_system_updates_armed_state_cache_to_avoid_double_snap(self):
        cam = SimpleNamespace(
            name="Doorbell",
            camera_type="doorbell",
            product_type="lotus",
            snap_picture=mock.AsyncMock(return_value={"id": 200, "command": "thumbnail"}),
        )
        sync = SimpleNamespace(
            name="Doorbell",
            network_id="498256",
            sync_id="167612",
            arm=True,
            cameras={"Doorbell": cam},
            async_arm=mock.AsyncMock(return_value={"id": 100}),
            get_network_info=mock.AsyncMock(return_value=True),
        )
        blink = SimpleNamespace(
            sync={"Doorbell": sync},
            homescreen={"networks": [{"id": 498256, "armed": False}], "sync_modules": []},
            get_homescreen=mock.AsyncMock(),
        )
        handler = serve.Handler.__new__(serve.Handler)
        handler.paths = {}
        armed_cache = {}
        with mock.patch.object(serve, "DOORBELL_NETWORK_ARMED_STATE", armed_cache), \
             mock.patch.object(serve.BLINK, "find_system", return_value=sync), \
             mock.patch.object(serve.BLINK, "call", side_effect=lambda fn, timeout=60.0: asyncio.run(fn(blink))):
            warning = handler.set_armed("system", "sys-key", False)
            self.assertIsNone(warning)
            self.assertIs(armed_cache["498256"], False)
            self.assertEqual(cam.snap_picture.await_count, 1)
            asyncio.run(serve._synchroniser_changement_armement_sonnettes(blink))
            self.assertEqual(cam.snap_picture.await_count, 1)


if __name__ == "__main__":
    unittest.main()
