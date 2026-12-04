"""Read-only APFS topology for the startup container."""
import plistlib
import re
import subprocess
import time
from xml.parsers.expat import ExpatError


DEVICE = re.compile(r"disk[0-9]+(?:s[0-9]+)*")
SNAPSHOT_LIMIT = 40


def _plist(*args):
    try:
        output = subprocess.check_output(
            ["/usr/sbin/diskutil", *args], stderr=subprocess.DEVNULL,
            env={"LC_ALL": "C"}, timeout=3,
        )
        value = plistlib.loads(output)
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ExpatError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _device(value):
    return value if isinstance(value, str) and DEVICE.fullmatch(value) else None


def _bytes(value):
    return value if type(value) is int and value >= 0 else None


def _rows(value, key):
    items = value.get(key) if value else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        return None
    return items


def _text(value):
    return value if isinstance(value, str) else ""


def _snapshot(row):
    purgeable = row.get("SnapshotPurgeable", row.get("Purgeable"))
    return {
        "name": _text(row.get("SnapshotName")) or _text(row.get("Name")),
        "purgeable": purgeable if isinstance(purgeable, bool) else None,
        "private_bytes": _bytes(row.get("SnapshotPrivateSize", row.get("PrivateSize"))),
    }


def _snapshot_data(device, scope):
    if scope == "auxiliary":
        return dict(snapshot_status="not_requested", snapshot_count=None, snapshots=[])
    rows = _rows(_plist("apfs", "listSnapshots", "-plist", device), "Snapshots")
    if rows is None:
        return dict(snapshot_status="unavailable", snapshot_count=None, snapshots=[])
    return dict(snapshot_status="ok", snapshot_count=len(rows),
                snapshots=[_snapshot(row) for row in rows[:SNAPSHOT_LIMIT]])


def startup_layout(system):
    if not system:
        return {"status": "isolated"}
    data = _plist("info", "-plist", "/System/Volumes/Data") or {}
    container = _device(data.get("APFSContainerReference"))
    data_device = _device(data.get("DeviceIdentifier"))
    if not container or not data_device:
        return {"status": "unavailable"}
    layouts = _rows(_plist("apfs", "list", "-plist", container), "Containers") or ()
    layout = next((item for item in layouts if item.get("ContainerReference") == container), {})
    volumes = _rows(layout, "Volumes") or ()
    if not any(row.get("DeviceIdentifier") == data_device for row in volumes):
        return {"status": "unavailable"}

    boot = _plist("info", "-plist", "/") or {}
    boot_device = _device(boot.get("DeviceIdentifier")) or ""
    recorded = []
    for volume in volumes:
        device = _device(volume.get("DeviceIdentifier"))
        if not device:
            continue
        roles = volume.get("Roles")
        roles = [role for role in roles if isinstance(role, str)] if isinstance(roles, list) else []
        if device == data_device:
            scope = "data"
        elif "System" in roles and (boot_device == device or boot_device.startswith(device + "s")):
            scope = "system"
        else:
            scope = "auxiliary"
        recorded.append({
            "device": device, "name": _text(volume.get("Name")), "roles": roles, "scope": scope,
            "used_bytes": _bytes(volume.get("CapacityInUse")), **_snapshot_data(device, scope),
        })
    order = {"data": 0, "system": 1, "auxiliary": 2}
    return {
        "status": "ok", "container": container, "volumes": sorted(recorded, key=lambda row: (order[row["scope"]], row["device"])),
        "observed_at": int(time.time()),
        "total_bytes": _bytes(layout.get("CapacityCeiling")), "free_bytes": _bytes(layout.get("CapacityFree")),
    }
