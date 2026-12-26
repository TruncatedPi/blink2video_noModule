"""Événements explicites Blink, jamais déduits d'un relevé de caméra.
(Explicit Blink events, never inferred from camera status polls.)

``homescreen.updated_at`` date aussi les heartbeats et changements de
configuration. ``enabled`` commande la détection : aucun des deux n'est une
preuve de mouvement ou d'appui. Les événements réseau et les médias portent,
eux, un type/source et une date de création. Toute source inconnue est ignorée.
(homescreen.updated_at also timestamps heartbeats and config changes.
enabled toggles motion detection: neither proves button press or motion.
Network events and media carry an explicit type/source and creation timestamp.
Any unknown source is ignored.)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import time
from urllib.parse import urlencode

import runtime

LIBELLES = {
    "fr": {
        "media_indisponible": "Inventaire des événements média indisponible",
        "reseau_indisponible": "Inventaire des événements réseau indisponible",
        "aucun_inventaire": "Blink n'a fourni aucun inventaire d'événements valide",
    },
    "en": {
        "media_indisponible": "Media event inventory unavailable",
        "reseau_indisponible": "Network event inventory unavailable",
        "aucun_inventaire": "Blink provided no valid event inventory",
    },
}


def msg(cle: str, **valeurs) -> str:
    return runtime.traduire(LIBELLES, cle, **valeurs)


from blinkpy import api
from blinkpy.auth import TokenRefreshFailed, UnauthorizedError


RING_SOURCES = frozenset({"ring", "ding", "button", "button_press", "button_pressed",
                          "doorbell", "doorbell_button", "doorbell_press",
                          "doorbell_ring"})
MOTION_SOURCES = frozenset({"motion", "motion_detected", "pir", "cv_motion"})
LIVE_SOURCES = frozenset({"liveview", "live_view", "live", "manual", "thumbnail"})
EVENT_MAX_AGE_SECONDS = 120
EVENT_V4_MAX_PAGES = 4


def event_time(value) -> dt.datetime | None:
    try:
        if not isinstance(value, str) or not value:
            return None
        instant = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            return None
        return instant.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def event_type(entry: dict) -> str | None:
    sources = {str(entry.get(key) or "").strip().lower()
               for key in ("source", "motion_source", "event_type")}
    declared_type = str(entry.get("type") or "").strip().lower()
    # « doorbell » peut seulement décrire le matériel. Une source explicite
    # du même nom désigne un appui ; le type du matériel seul ne le prouve pas.
    # ("doorbell" can describe the hardware type. An explicit source of the
    # same name indicates a button press; the device type alone does not prove it.)
    if declared_type != "doorbell":
        sources.add(declared_type)
    if sources & LIVE_SOURCES:
        return None
    if sources & RING_SOURCES:
        return "ring"
    if sources & MOTION_SOURCES:
        return "motion"
    return None


def normalize_event(entry, doorbells: list[dict], network_id: str = "",
                    now: float | None = None) -> dict | None:
    if not isinstance(entry, dict) or entry.get("deleted"):
        return None
    kind = event_type(entry)
    instant = event_time(entry.get("created_at"))
    if kind is None or instant is None:
        return None
    now = time.time() if now is None else now
    age = now - instant.timestamp()
    if age < -60 or age > EVENT_MAX_AGE_SECONDS:
        return None
    nid = str(entry.get("network_id") or network_id or "")
    cid = str(entry.get("device_id") or entry.get("camera_id") or "")
    candidates = [db for db in doorbells
                  if str(db.get("network_id")) == nid
                  and (str(db.get("id")) == cid if cid else
                       str(db.get("name")) == str(entry.get("camera_name")
                                                  or entry.get("device_name") or ""))]
    if len(candidates) != 1:
        return None
    camera = candidates[0]
    cid = str(camera["id"])
    timestamp = instant.isoformat()
    # Le même événement peut paraître dans le réseau puis comme média cloud.
    # Une identité commune empêche de filmer/carillonner deux fois.
    # (The same event can appear in sync network events and then as cloud media.
    # A shared deterministic identity prevents double recording or double chiming.)
    identity = hashlib.sha256(json.dumps(
        [nid, cid, kind, timestamp], separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    return {"source_event_id": identity, "camera_id": cid, "network_id": nid,
            "camera": str(camera.get("name") or cid), "type": kind,
            "timestamp": timestamp, "verified": True}


async def request_event_media_v4(blink, since_ts: float,
                                 max_pages: int = EVENT_V4_MAX_PAGES) -> list[dict] | None:
    """Inventaire v4, seul à renvoyer encore les alertes récentes depuis le 23/11/2026.
    (API v4 inventory, newest first, returning recent alerts since Nov 23, 2026.)

    Retourne ``None`` si la v4 ne peut pas être interrogée ou ne fournit pas
    de liste exploitable (ce qui déclenche le repli ``v2``/``v1``). Une liste
    vide ``[]`` signifie une réponse v4 valide sans aucun événement.
    """
    base = getattr(getattr(blink, "urls", None), "base_url", None)
    account = getattr(blink, "account_id", None)
    if not base or account in (None, ""):
        return None
    base_url = f"{base}/api/v4/accounts/{account}/media"
    collected: list[dict] = []
    key = None
    seen_keys = set()
    for _ in range(max_pages):
        url = base_url if key is None else f"{base_url}?pagination_key={key}"
        response = await api.http_get(blink, url)
        if not isinstance(response, dict) or not isinstance(response.get("media"), list):
            return collected or None
        entries = response["media"]
        if not entries:
            return collected
        dicts = [m for m in entries if isinstance(m, dict)]
        collected.extend(dicts)
        instants = [event_time(m.get("created_at")) for m in dicts]
        if dicts and all(instant is not None and instant.timestamp() < since_ts
                         for instant in instants):
            return collected
        next_key = response.get("pagination_key")
        if not next_key or next_key in seen_keys:
            return collected
        seen_keys.add(next_key)
        key = next_key
    return collected


async def request_event_media(blink, time: float, page: int) -> dict:
    """La v2 inclut les alertes sans vidéo (type=event), même sans abonnement.
    (API v2 includes alerts without clips, type=event, even without subscription.)

    La v1 de blinkpy n'inventorie que les médias enregistrés. Garder ce repli
    pour les anciens comptes, mais ne pas l'utiliser si la v2 répond vide.
    Windows peut appliquer son fuseau local au strftime(gmtime, "%z") de
    blinkpy : dater explicitement en UTC évite une fenêtre située dans le futur.
    (blinkpy v1 only inventories recorded media clips. Keep this fallback for
    older accounts, but don't fall back if v2 answers empty.
    Windows can apply local timezone in blinkpy's strftime(gmtime, "%z"):
    formatting explicitly in UTC prevents query windows in the future.)
    """
    since = dt.datetime.fromtimestamp(time, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urlencode({"since": since, "page": page})
    for version in (2, 1):
        url = (f"{blink.urls.base_url}/api/v{version}/accounts/{blink.account_id}"
               f"/media/changed?{query}")
        response = await api.http_get(blink, url)
        if isinstance(response, dict) and isinstance(response.get("media"), list):
            return response
    raise RuntimeError(msg("media_indisponible"))  # Media event inventory unavailable


async def poll(blink) -> list[dict]:
    await blink.get_homescreen()
    home = getattr(blink, "homescreen", None)
    if not isinstance(home, dict):
        raise RuntimeError(msg("aucun_inventaire"))
    has_inventory = any(
        k in home for k in ("doorbells", "cameras", "owls", "networks", "sync_modules")
    )
    if not has_inventory:
        code = home.get("code")
        message = str(home.get("message") or "").strip()
        if code in (101, 401) or "unauthorized" in message.lower():
            raise UnauthorizedError(message or "Unauthorized")
        if message or code is not None:
            raise RuntimeError(message or msg("aucun_inventaire"))
    doorbells = [db for db in (home.get("doorbells") or []) if isinstance(db, dict)]
    if not doorbells:
        return []
    now = time.time()
    result = {}
    successes = 0
    errors = []
    for network in sorted({str(db.get("network_id")) for db in doorbells}):
        try:
            response = await api.request_sync_events(blink, network)
            entries = response.get("event") if isinstance(response, dict) else None
            if not isinstance(entries, list):
                raise RuntimeError(msg("reseau_indisponible"))  # Network event inventory unavailable
            successes += 1
            for entry in entries:
                event = normalize_event(entry, doorbells, network, now)
                if event:
                    result[event["source_event_id"]] = event
        except (UnauthorizedError, TokenRefreshFailed):
            raise
        except Exception as error:
            errors.append(error)
    # Certains comptes ne publient plus le vieux flux /events/network. L'inventaire
    # média v4 (/api/v4/accounts/<id>/media) est interrogé en priorité depuis la
    # coupure du 23/11/2026 sur /media/changed ; v2/v1 restent en repli explicite.
    # (Some accounts no longer publish /events/network. Media v4 is queried first
    # after the Nov 23, 2026 /media/changed cutoff; v2/v1 remain as fallback.)
    try:
        v4_entries = await request_event_media_v4(
            blink, since_ts=now - EVENT_MAX_AGE_SECONDS)
        if v4_entries is not None:
            successes += 1
            for entry in v4_entries:
                event = normalize_event(entry, doorbells, now=now)
                if event:
                    result[event["source_event_id"]] = event
        else:
            for page in range(1, 5):
                response = await request_event_media(
                    blink, time=now - EVENT_MAX_AGE_SECONDS, page=page)
                entries = response.get("media") if isinstance(response, dict) else None
                if not isinstance(entries, list):
                    raise RuntimeError(msg("media_indisponible"))  # Media event inventory unavailable
                successes += 1
                for entry in entries:
                    event = normalize_event(entry, doorbells, now=now)
                    if event:
                        result[event["source_event_id"]] = event
                if not entries:
                    break
    except (UnauthorizedError, TokenRefreshFailed):
        raise
    except Exception as error:
        errors.append(error)
    if not successes:
        raise RuntimeError(msg("aucun_inventaire")) from errors[-1]  # Blink provided no valid event inventory
    return sorted(result.values(), key=lambda event: event["timestamp"])
