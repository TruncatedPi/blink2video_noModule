"""Régressions de la passerelle synchrone vers la boucle Blink du serveur."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


os.environ["BLINK_BOOTSTRAP"] = "none"
_TEST_HOME = tempfile.TemporaryDirectory(prefix="blink-session-")
os.environ["BLINK_HOME"] = _TEST_HOME.name

import serve  # noqa: E402 - environnement isolé avant import


class BlinkSessionTests(unittest.TestCase):
    def test_connexion_absente_ou_refusee_ferme_session_http_avant_reessai(self):
        for outcome in (None, RuntimeError("connexion refusée")):
            with self.subTest(outcome=outcome):
                session = serve.BlinkSession()
                clients = [SimpleNamespace(close=mock.AsyncMock()),
                           SimpleNamespace(close=mock.AsyncMock())]
                with mock.patch.object(serve.blink_auth, "session_http", side_effect=clients), \
                     mock.patch.object(serve.blink_auth, "connect_saved", new=mock.AsyncMock(
                         side_effect=outcome if isinstance(outcome, Exception) else None,
                         return_value=None)):
                    try:
                        for _ in range(2):
                            with self.assertRaises(RuntimeError):
                                session.call(mock.AsyncMock())
                        for client in clients:
                            client.close.assert_awaited_once()
                        self.assertIsNone(session.session)
                    finally:
                        if session.loop:
                            session.loop.call_soon_threadsafe(session.loop.stop)
                            deadline = time.monotonic() + 2
                            while session.loop.is_running() and time.monotonic() < deadline:
                                time.sleep(0.001)
                            session.loop.close()

    def test_timeout_annule_la_coroutine_avant_son_effet(self):
        session = serve.BlinkSession()
        session.blink = object()
        effet = threading.Event()

        async def operation(_blink):
            await asyncio.sleep(0.15)
            effet.set()

        try:
            with self.assertRaises(concurrent.futures.TimeoutError):
                session.call(lambda blink: operation(blink), timeout=0.01)
            time.sleep(0.2)
            self.assertFalse(effet.is_set())
        finally:
            if session.loop is not None:
                session.loop.call_soon_threadsafe(session.loop.stop)

    def test_module_xr_est_resolu_par_ids_du_registre(self):
        from test_xr_local_storage import compte_avec_stockage_local

        blink, ancien_appareil = compte_avec_stockage_local()
        module = serve.BlinkSession().find_sync_module(
            blink,
            {"network_id": "7", "sync_id": "900", "camera": "Porte d'entrée"},
        )

        self.assertIsNot(module, ancien_appareil)
        self.assertEqual(str(module.sync_id), "900")
        self.assertEqual(str(module.network_id), "7")

    def test_nom_duplique_n_est_jamais_resolu_arbitrairement(self):
        camera_a = object()
        camera_b = object()
        blink = SimpleNamespace(sync={
            "Maison": SimpleNamespace(cameras={"Entrée": camera_a}),
            "Garage": SimpleNamespace(cameras={"Entrée": camera_b}),
        })

        with self.assertRaisesRegex(RuntimeError, "ambigu"):
            serve.BlinkSession().find_camera(blink, "Entrée")

    def _stop_loop(self, session):
        if session.loop is not None:
            session.loop.call_soon_threadsafe(session.loop.stop)
            deadline = time.monotonic() + 2
            while session.loop.is_running() and time.monotonic() < deadline:
                time.sleep(0.001)
            session.loop.close()

    def _write_auth(self, config: Path, **fields) -> None:
        base = {
            "username": "user@example.com",
            "token": "tok-old",
            "refresh_token": "ref-old",
            "expires_in": 3600,
            "expiration_date": 1000.0,
            "account_id": "42",
            "region_id": "u001",
            "host": "rest-u001.immedia-semi.com",
            "updated_at": 100.0,
        }
        base.update(fields)
        config.write_text(json.dumps(base), encoding="utf-8")

    def _make_fake_blink(self, **auth_fields):
        data = {
            "token": "tok-old",
            "refresh_token": "ref-old",
            "expires_in": 3600,
            "expiration_date": 1000.0,
            "account_id": "42",
            "region_id": "u001",
            "host": "rest-u001.immedia-semi.com",
            "_blink2video_updated_at": 100.0,
        }
        data.update(auth_fields)
        auth = SimpleNamespace(**data, is_errored=False, data=dict(data))
        return SimpleNamespace(auth=auth, sync={})

    def test_synchronisation_jetons_disque_en_place_sans_reconnexion(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "blink_auth.json"
            self._write_auth(config, token="tok-new", refresh_token="ref-new",
                             expiration_date=9999.0, updated_at=200.0)
            session = serve.BlinkSession()
            session.blink = self._make_fake_blink()
            http_client = SimpleNamespace(close=mock.AsyncMock())
            session.session = http_client
            with mock.patch.object(serve.blink_auth, "CONFIG", config), \
                 mock.patch.object(serve.blink_auth, "connect_saved",
                                   new=mock.AsyncMock()) as connect_saved:
                try:
                    result = session.call(lambda blink: asyncio.sleep(0, result=(
                        blink.auth.token, blink.auth.refresh_token)))
                    self.assertEqual(result, ("tok-new", "ref-new"))
                    self.assertEqual(session.blink.auth.data["token"], "tok-new")
                    self.assertEqual(session.blink.auth.data["refresh_token"], "ref-new")
                    connect_saved.assert_not_awaited()
                    http_client.close.assert_not_awaited()
                finally:
                    self._stop_loop(session)

    def test_erreur_auth_avec_jeton_disque_plus_recent_synchronise_et_reessaie(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "blink_auth.json"
            self._write_auth(config, token="tok-old", refresh_token="ref-old",
                             expiration_date=1000.0, updated_at=100.0)
            session = serve.BlinkSession()
            session.blink = self._make_fake_blink()
            session._auth_stat = session._stat_fichier_auth()
            calls = []

            async def op(blink):
                calls.append(blink.auth.token)
                if len(calls) == 1:
                    self._write_auth(config, token="tok-rotated", refresh_token="ref-rotated",
                                     expiration_date=9999.0, updated_at=300.0)
                    raise serve.blink_auth.UnauthorizedError()
                return blink.auth.token

            with mock.patch.object(serve.blink_auth, "CONFIG", config), \
                 mock.patch.object(serve.blink_auth, "connect_saved",
                                   new=mock.AsyncMock()) as connect_saved:
                try:
                    self.assertEqual(session.call(op), "tok-rotated")
                    self.assertEqual(calls, ["tok-old", "tok-rotated"])
                    connect_saved.assert_not_awaited()
                finally:
                    self._stop_loop(session)

    def test_erreur_auth_sans_nouveau_jeton_reconnecte_puis_remonte_si_session_expiree(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "blink_auth.json"
            self._write_auth(config)
            session = serve.BlinkSession()
            session.blink = self._make_fake_blink()
            fresh_blink = self._make_fake_blink(token="tok-fresh", refresh_token="ref-fresh")
            old_client = SimpleNamespace(close=mock.AsyncMock())
            new_client = SimpleNamespace(close=mock.AsyncMock())
            session.session = old_client
            attempts = []

            async def op(blink):
                attempts.append(blink.auth.token)
                if blink is not fresh_blink:
                    raise serve.blink_auth.TokenRefreshFailed()
                return "ok"

            with mock.patch.object(serve.blink_auth, "CONFIG", config), \
                 mock.patch.object(serve.blink_auth, "session_http", return_value=new_client), \
                 mock.patch.object(serve.blink_auth, "connect_saved",
                                   new=mock.AsyncMock(return_value=fresh_blink)) as connect_saved:
                try:
                    self.assertEqual(session.call(op), "ok")
                    self.assertEqual(attempts, ["tok-old", "tok-fresh"])
                    connect_saved.assert_awaited_once_with(new_client)
                    old_client.close.assert_awaited_once()
                finally:
                    self._stop_loop(session)

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "blink_auth.json"
            self._write_auth(config)
            session = serve.BlinkSession()
            session.blink = self._make_fake_blink()
            old_client = SimpleNamespace(close=mock.AsyncMock())
            new_client = SimpleNamespace(close=mock.AsyncMock())
            session.session = old_client

            async def op(_blink):
                raise serve.blink_auth.UnauthorizedError()

            with mock.patch.object(serve.blink_auth, "CONFIG", config), \
                 mock.patch.object(serve.blink_auth, "session_http", return_value=new_client), \
                 mock.patch.object(serve.blink_auth, "connect_saved",
                                   new=mock.AsyncMock(return_value=None)):
                try:
                    with self.assertRaises(RuntimeError) as ctx:
                        session.call(op)
                    self.assertTrue(str(ctx.exception).strip())
                    self.assertIsNone(session.blink)
                    old_client.close.assert_awaited_once()
                    new_client.close.assert_awaited_once()
                finally:
                    self._stop_loop(session)

    def test_changement_compte_sur_disque_force_reconnexion(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "blink_auth.json"
            self._write_auth(config, account_id="99", updated_at=200.0)
            session = serve.BlinkSession()
            session.blink = self._make_fake_blink(account_id="42")
            fresh_blink = self._make_fake_blink(account_id="99", token="tok-99")
            old_client = SimpleNamespace(close=mock.AsyncMock())
            new_client = SimpleNamespace(close=mock.AsyncMock())
            session.session = old_client
            with mock.patch.object(serve.blink_auth, "CONFIG", config), \
                 mock.patch.object(serve.blink_auth, "session_http", return_value=new_client), \
                 mock.patch.object(serve.blink_auth, "connect_saved",
                                   new=mock.AsyncMock(return_value=fresh_blink)) as connect_saved:
                try:
                    result = session.call(lambda blink: asyncio.sleep(0, result=blink.auth.account_id))
                    self.assertEqual(result, "99")
                    self.assertIs(session.blink, fresh_blink)
                    connect_saved.assert_awaited_once_with(new_client)
                    old_client.close.assert_awaited_once()
                finally:
                    self._stop_loop(session)


if __name__ == "__main__":
    unittest.main()
