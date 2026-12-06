"""B&O multiroom helper — får A9'en til at følge med M5'en uanset hvilken kilde
M5'en spiller (Spotify, DLNA, …)."""
import asyncio

import httpx

BEO_M5_IP = "192.168.86.21"
BEO_A9_IP = "192.168.86.20"
BEO_M5_JID = "2714.1200298.33798625@products.bang-olufsen.com"
M5_SPOTIFY_SOURCE = f"spotify:{BEO_M5_JID}"

_http = httpx.AsyncClient(timeout=4.0)


async def add_spotify_user(user_name: str, access_token: str) -> bool:
    """Bind this Spotify account to M5 so Web API play can see the speaker."""
    if not user_name or not access_token:
        return False
    try:
        r = await _http.post(
            f"http://{BEO_M5_IP}/api/stream/spotify:zeroconf",
            data={
                "action": "addUser",
                "userName": user_name,
                "blob": access_token,
                "clientKey": "",
                "tokenType": "accesstoken",
                "loginId": "ejdersted",
                "deviceName": "Ejdersted",
                "deviceId": "ejdersted-hub",
                "version": "2.9.0",
            },
            timeout=15.0,
        )
        data = r.json() if r.content else {}
        ok = r.status_code == 200 and int(data.get("status") or 0) == 101 and int(data.get("spotifyError") or 0) == 0
        print(f"[BeoLink] M5 addUser status={data.get('status')} err={data.get('spotifyError')} ok={ok}")
        return ok
    except Exception as e:
        print(f"[BeoLink] M5 addUser failed: {e}")
        return False


async def ensure_m5_spotify(user_name: str = "", access_token: str = "") -> str | None:
    """M5 is always on. Select Spotify, bind the account, return Connect id."""
    try:
        await _http.put(
            f"http://{BEO_M5_IP}:8080/BeoDevice/powerManagement/standby",
            json={"standby": {"powerState": "on"}},
        )
        src = await _http.post(
            f"http://{BEO_M5_IP}:8080/BeoZone/Zone/ActiveSourceType",
            json={"sourceType": {"type": "SPOTIFY"}},
        )
        if src.status_code >= 300:
            print(f"[BeoLink] M5 Spotify source failed: {src.status_code} {src.text}")
        await _nudge_m5_volume()
        if user_name and access_token:
            await add_spotify_user(user_name, access_token)
            await asyncio.sleep(1)
        for _ in range(6):
            info = await _http.get(
                f"http://{BEO_M5_IP}/api/stream/spotify:zeroconf",
                params={"action": "getInfo"},
            )
            if info.status_code == 200:
                data = info.json() if info.content else {}
                device_id = str(data.get("deviceID") or "").strip()
                if device_id and int(data.get("spotifyError") or 0) == 0:
                    print(f"[BeoLink] M5 Connect {data.get('remoteName') or 'M5'} id={device_id}")
                    return device_id
            await asyncio.sleep(0.8)
    except Exception as e:
        print(f"[BeoLink] M5 Spotify wake failed: {e}")
    return None


async def _nudge_m5_volume() -> None:
    vol = await _http.get(f"http://{BEO_M5_IP}:8080/BeoZone/Zone/Sound/Volume")
    if vol.status_code != 200:
        return
    level = (vol.json().get("volume") or {}).get("speaker", {}).get("level", 45)
    await _http.put(
        f"http://{BEO_M5_IP}:8080/BeoZone/Zone/Sound/Volume/Speaker/Level",
        json={"level": level},
    )


async def expand_to_a9(source_prefix: str) -> None:
    """A9 skal joine M5'en på en specifik kilde (fx 'spotify' eller 'dlna').

    Mozart can sit in standby while the cabinet still looks awake. Wake A9
    before the join; otherwise ActiveSources returns 2xx and the speaker
    never becomes a listener. Then nudge M5 volume so the stream actually
    reaches A9 (old B&O quirk).
    """
    full_source_id = f"{source_prefix}:{BEO_M5_JID}"
    try:
        await _http.put(
            f"http://{BEO_A9_IP}:8080/BeoDevice/powerManagement/standby",
            json={"standby": {"powerState": "on"}},
        )
        r = await _http.post(
            f"http://{BEO_A9_IP}:8080/BeoZone/Zone/ActiveSources",
            json={
                "primaryExperience": {
                    "source": {
                        "id": full_source_id,
                        "product": {
                            "jid": BEO_M5_JID,
                            "friendlyName": "Beoplay M5",
                        },
                    }
                }
            },
        )
        if r.status_code < 300:
            print(f"[BeoLink] A9 joined M5 source: {source_prefix}")
        else:
            print(f"[BeoLink] A9 join failed ({source_prefix}): {r.status_code} {r.text}")

        await asyncio.sleep(0.5)
        await _nudge_m5_volume()
    except Exception as e:
        print(f"[BeoLink] expand error ({source_prefix}): {e}")


async def quiet_house() -> dict:
    """Airbnb mode: log this account off the M5's Spotify Connect, then put
    both speakers in standby. Guests can still wake them and use AirPlay."""
    result: dict = {}
    try:
        r = await _http.post(
            f"http://{BEO_M5_IP}/api/stream/spotify:zeroconf",
            data={"action": "resetUsers"},
            timeout=8.0,
        )
        data = r.json() if r.content else {}
        result["resetUsers"] = r.status_code == 200 and int(data.get("status") or 0) == 101
    except Exception as e:
        result["resetUsers"] = False
        print(f"[BeoLink] M5 resetUsers failed: {e}")
    for name, ip in (("m5", BEO_M5_IP), ("a9", BEO_A9_IP)):
        try:
            r = await _http.put(
                f"http://{ip}:8080/BeoDevice/powerManagement/standby",
                json={"standby": {"powerState": "standby"}},
            )
            result[f"{name}Standby"] = r.status_code < 300
        except Exception as e:
            result[f"{name}Standby"] = False
            print(f"[BeoLink] {name} standby failed: {e}")
    print(f"[BeoLink] quiet house {result}")
    return result


async def set_bluetooth_open(ip: str, open_: bool) -> bool:
    """Open: anyone nearby can pair and connect (guests during a stay).
    Closed: no pairing or reconnect without the speaker's own button."""
    url = f"http://{ip}:8080/BeoDevice/bluetoothSettings/deviceSettings"
    try:
        current = (await _http.get(url)).json().get("deviceSettings") or {}
        body = {
            "deviceSettings": {
                "deviceName": current.get("deviceName") or "",
                "bluetoothOn": bool(current.get("bluetoothOn", True)),
                "alwaysOpen": open_,
                "discoverabilityMode": "discoverable" if open_ else "notDiscoverable",
                "reconnectMode": "manual" if open_ else "disabled",
            }
        }
        r = await _http.put(url, json=body)
        return r.status_code < 300
    except Exception as e:
        print(f"[BeoLink] bluetooth open={open_} on {ip} failed: {e}")
        return False


async def forget_all_bluetooth(ip: str) -> list[str]:
    """Unpair every device on one speaker. Returns the names removed."""
    from urllib.parse import quote
    removed: list[str] = []
    try:
        data = (await _http.get(f"http://{ip}:8080/BeoDevice/bluetoothSettings")).json()
    except Exception as e:
        print(f"[BeoLink] bluetooth list on {ip} failed: {e}")
        return removed
    devices: list[dict] = []

    def walk(node):
        if isinstance(node, dict):
            if "deviceAddress" in node:
                devices.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    for device in devices:
        address = str(device.get("deviceAddress") or "")
        if not address:
            continue
        try:
            r = await _http.delete(
                f"http://{ip}:8080/BeoDevice/bluetoothSettings/device/{quote(address, safe='')}"
            )
            if r.status_code < 300:
                removed.append(str(device.get("deviceName") or address))
        except Exception as e:
            print(f"[BeoLink] forget {address} on {ip} failed: {e}")
    return removed
