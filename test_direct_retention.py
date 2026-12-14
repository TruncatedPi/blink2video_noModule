"""Tests for Live Recordings (Blink_Direct) retention rules (discard after X days, delete after Y days)."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["BLINK_BOOTSTRAP"] = "none"
_TEST_HOME = tempfile.TemporaryDirectory(prefix="blink-direct-retention-")
os.environ["BLINK_HOME"] = _TEST_HOME.name

import merge_daily as md  # noqa: E402
import runtime  # noqa: E402
import serve  # noqa: E402

_MINIMAL_MP4 = (
    struct.pack(">I4s", 20, b"ftyp") + b"isom\x00\x00\x02\x00isom"
    + struct.pack(">I4s", 8, b"moov")
    + struct.pack(">I4s", 8, b"mdat")
)


class TestDirectRetention(unittest.TestCase):
    def setUp(self) -> None:
        self.app_tmp = tempfile.TemporaryDirectory(prefix="b2v_ret_app_")
        self.media_tmp = tempfile.TemporaryDirectory(prefix="b2v_ret_media_")
        self.app_dir = Path(self.app_tmp.name)
        self.media_root = Path(self.media_tmp.name)
        self.paths = {
            "input": self.media_root / "clips",
            "normalized": self.media_root / "normalized",
            "excluded": self.media_root / "excluded",
            "thumbs": self.media_root / "thumbs",
            "direct": self.media_root / "direct",
            "output": self.media_root / "daily",
            "weekly_output": self.media_root / "weekly",
            "monthly_output": self.media_root / "monthly",
        }
        for path in self.paths.values():
            path.mkdir(parents=True, exist_ok=True)
        self.patch_app_dir = mock.patch.object(runtime, "app_dir", return_value=self.app_dir)
        self.patch_app_dir.start()
        self.addCleanup(self.patch_app_dir.stop)

    def tearDown(self) -> None:
        self.app_tmp.cleanup()
        self.media_tmp.cleanup()

    def _write_direct_video(self, camera: str, created_utc: dt.datetime, suffix: str = "abcd1234ef01") -> Path:
        month_dir = self.paths["direct"] / camera / created_utc.strftime("%Y-%m")
        month_dir.mkdir(parents=True, exist_ok=True)
        ts = created_utc.strftime("%Y-%m-%d_%H-%M-%SZ")
        epoch = int(created_utc.timestamp())
        path = month_dir / f"{ts}_{camera}_{epoch}_{suffix}.mp4"
        path.write_bytes(_MINIMAL_MP4)
        return path

    def _build_handler(self) -> serve.Handler:
        handler = serve.Handler.__new__(serve.Handler)
        handler.paths = self.paths
        handler.ffmpeg = ""
        handler.timezone = serve.ZoneInfo("UTC")
        handler.initial_setup = False
        handler.headers = {
            "Host": "127.0.0.1",
            "X-Blink-Token": serve.TOKEN,
        }
        return handler

    def _call_get(self, handler: serve.Handler, path: str) -> tuple[int, dict]:
        handler.path = path
        responses = []
        handler.send_json = lambda payload, code=200: responses.append((code, payload))
        handler.do_GET()
        return responses[0]

    def _call_post(self, handler: serve.Handler, path: str, payload: dict) -> tuple[int, dict]:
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

    def test_defaults_and_persistence_roundtrip(self) -> None:
        self.assertEqual(serve._lire_retention_directs(), {"discard_days": 10, "delete_days": 20})
        saved = serve._ecrire_retention_directs({"discard_days": 7, "delete_days": 14})
        self.assertEqual(saved, {"discard_days": 7, "delete_days": 14})
        self.assertEqual(serve._lire_retention_directs(), {"discard_days": 7, "delete_days": 14})

    def test_validation_rejects_invalid_values_and_order(self) -> None:
        for bad in (
            {"discard_days": -1, "delete_days": 20},
            {"discard_days": 10, "delete_days": -5},
            {"discard_days": True, "delete_days": 20},
            {"discard_days": 10.5, "delete_days": 20},
            {"discard_days": "", "delete_days": 20},
            {"discard_days": "abc", "delete_days": 20},
            {"discard_days": 4000, "delete_days": 20},
            {"discard_days": 20, "delete_days": 10},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    serve._valider_retention_directs(bad)

    def test_appliquer_retention_discards_and_deletes_accurately(self) -> None:
        now = dt.datetime(2026, 12, 14, 12, 0, 0, tzinfo=dt.timezone.utc)
        v_recent = self._write_direct_video("FrontDoor", now - dt.timedelta(days=5), "111111111111")
        v_discard = self._write_direct_video("FrontDoor", now - dt.timedelta(days=12), "222222222222")
        v_already_discarded = self._write_direct_video("FrontDoor", now - dt.timedelta(days=15), "333333333333")
        v_delete = self._write_direct_video("BackDoor", now - dt.timedelta(days=25), "444444444444")

        self.assertTrue(md.valid_mp4(v_recent))

        rel_already = f"FrontDoor/{v_already_discarded.relative_to(self.paths['direct'] / 'FrontDoor').as_posix()}"
        rel_discard = f"FrontDoor/{v_discard.relative_to(self.paths['direct'] / 'FrontDoor').as_posix()}"
        rel_delete = f"BackDoor/{v_delete.relative_to(self.paths['direct'] / 'BackDoor').as_posix()}"
        serve._ecrire_exclusion_directe(self.paths, {rel_already, rel_delete})

        thumb_delete = (self.paths["thumbs"] / "direct" / rel_delete).with_suffix(".jpg")
        thumb_delete.parent.mkdir(parents=True, exist_ok=True)
        thumb_delete.write_bytes(b"thumb")

        res = serve.appliquer_retention_directs(
            self.paths, {"discard_days": 10, "delete_days": 20}, now=now
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["scanned"], 4)
        self.assertEqual(res["discarded"], 1)
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(res["errors"], 0)

        self.assertTrue(v_recent.is_file())
        self.assertTrue(v_discard.is_file())
        self.assertTrue(v_already_discarded.is_file())
        self.assertFalse(v_delete.exists())
        self.assertFalse(thumb_delete.exists())
        self.assertFalse((self.paths["direct"] / "BackDoor").exists())

        exclusions = serve._lire_exclusion_directe(self.paths)
        self.assertEqual(exclusions, {rel_already, rel_discard})

    def test_zero_disables_discard_or_delete_independently(self) -> None:
        now = dt.datetime(2026, 12, 14, 12, 0, 0, tzinfo=dt.timezone.utc)
        v_old = self._write_direct_video("FrontDoor", now - dt.timedelta(days=30), "555555555555")

        res_no_del = serve.appliquer_retention_directs(
            self.paths, {"discard_days": 10, "delete_days": 0}, now=now
        )
        self.assertEqual((res_no_del["discarded"], res_no_del["deleted"]), (1, 0))
        self.assertTrue(v_old.is_file())

        serve._ecrire_exclusion_directe(self.paths, set())
        res_no_discard = serve.appliquer_retention_directs(
            self.paths, {"discard_days": 0, "delete_days": 20}, now=now
        )
        self.assertEqual((res_no_discard["discarded"], res_no_discard["deleted"]), (0, 1))
        self.assertFalse(v_old.exists())

    def test_http_endpoints_and_collect_include_retention(self) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        self._write_direct_video("FrontDoor", now - dt.timedelta(days=12), "666666666666")
        self._write_direct_video("FrontDoor", now - dt.timedelta(days=25), "777777777777")
        handler = self._build_handler()

        code, cfg = self._call_get(handler, "/api/direct-retention")
        self.assertEqual(code, 200)
        self.assertEqual(cfg, {"discard_days": 10, "delete_days": 20})

        code, bad_res = self._call_post(
            handler, "/api/direct-retention", {"discard_days": 20, "delete_days": 10}
        )
        self.assertEqual(code, 400)
        self.assertIn("error", bad_res)

        code, save_res = self._call_post(
            handler, "/api/direct-retention", {"discard_days": 8, "delete_days": 18, "apply_now": False}
        )
        self.assertEqual(code, 200)
        self.assertEqual(save_res, {"ok": True, "discard_days": 8, "delete_days": 18})

        code, apply_res = self._call_post(
            handler, "/api/direct-retention", {"discard_days": 10, "delete_days": 20, "apply_now": True}
        )
        self.assertEqual(code, 200)
        self.assertEqual(apply_res["scanned"], 2)
        self.assertEqual(apply_res["discarded"], 1)
        self.assertEqual(apply_res["deleted"], 1)

        with mock.patch.object(serve, "probe_duration_cached", return_value=5.0):
            collected = serve.collect(self.paths, serve.ZoneInfo("UTC"), "")
        self.assertEqual(collected["direct_retention"], {"discard_days": 10, "delete_days": 20})

    def test_barre_retention_directs_in_node(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node introuvable")
        source = (Path(__file__).parent / "serve_app.js").read_text(encoding="utf-8")
        patterns = [
            r"^const I18N = \{.*?^\};",
            r"^function t\(k\) \{[^\n]*\}$",
            r"^function barreRetentionDirects\(\) \{.*?^\}",
        ]
        code = "\n".join(re.search(p, source, re.M | re.S).group(0) for p in patterns)
        script = f"""
let _lang = "en";
const h = (v) => String(v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
let data = {{ direct_retention: {{ discard_days: 10, delete_days: 20 }} }};
let _directRetentionMessage = null;
{code}
const out = {{}};
out.defaultHtml = barreRetentionDirects();
data.direct_retention = {{ discard_days: 7, delete_days: 30 }};
_directRetentionMessage = {{ text: "4 scanned · 1 discarded · 1 deleted", isError: false }};
out.customHtml = barreRetentionDirects();
console.log(JSON.stringify(out));
"""
        proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", check=True)
        out = json.loads(proc.stdout)
        self.assertIn('id="directDiscardDays"', out["defaultHtml"])
        self.assertIn('value="10"', out["defaultHtml"])
        self.assertIn('id="directDeleteDays"', out["defaultHtml"])
        self.assertIn('value="20"', out["defaultHtml"])
        self.assertIn('data-action="direct-retention-save"', out["defaultHtml"])
        self.assertIn('data-action="direct-retention-apply"', out["defaultHtml"])
        self.assertIn('value="7"', out["customHtml"])
        self.assertIn('value="30"', out["customHtml"])
        self.assertIn("4 scanned · 1 discarded · 1 deleted", out["customHtml"])


if __name__ == "__main__":
    unittest.main()
