import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine.lumen.service import dispatch


class APFSLayoutTests(unittest.TestCase):
    def query(self, answers, system=True):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state"
            with patch("engine.lumen.apfs_layout._plist", side_effect=lambda *args: answers.get(args)) as calls:
                layout = dispatch(state, {"cmd": "startup_disk_layout"}, local_home=Path(folder), include_system=system)
            self.assertFalse(state.exists())
            return layout, calls

    def test_reports_auxiliary_volumes_and_snapshot_evidence_without_combining_bytes(self):
        layout, calls = self.query({
            ("info", "-plist", "/System/Volumes/Data"): {
                "DeviceIdentifier": "disk3s5", "APFSContainerReference": "disk3",
            },
            ("info", "-plist", "/"): {"DeviceIdentifier": "disk3s1s1"},
            ("apfs", "list", "-plist", "disk3"): {"Containers": [
                {"ContainerReference": "disk3", "CapacityCeiling": 1200, "CapacityFree": 200, "Volumes": [
                    {"DeviceIdentifier": "disk3s1", "Name": "Mac", "Roles": ["System"], "CapacityInUse": 120},
                    {"DeviceIdentifier": "disk3s5", "Name": "Data", "Roles": ["Data"], "CapacityInUse": 700},
                    {"DeviceIdentifier": "disk3s2", "Name": "Preboot", "Roles": ["Preboot"], "CapacityInUse": 132},
                    {"DeviceIdentifier": "disk3s4", "Name": "VM", "Roles": ["VM"]},
                ]},
                {"ContainerReference": "disk8", "Volumes": [{"DeviceIdentifier": "disk8s1"}]},
            ]},
            ("apfs", "listSnapshots", "-plist", "disk3s1"): {
                "Snapshots": [{"SnapshotName": "system-update", "Purgeable": False}],
            },
            ("apfs", "listSnapshots", "-plist", "disk3s5"): {
                "Snapshots": [{"SnapshotName": "local-backup", "SnapshotPurgeable": True},
                              {"SnapshotName": "manual-backup", "SnapshotPrivateSize": 17}],
            },
        })
        self.assertEqual(layout["status"], "ok")
        self.assertEqual((layout["container"], layout["total_bytes"], layout["free_bytes"]), ("disk3", 1200, 200))
        data, system, preboot, vm = layout["volumes"]
        self.assertEqual([volume["scope"] for volume in layout["volumes"]], ["data", "system", "auxiliary", "auxiliary"])
        self.assertEqual(preboot["used_bytes"], 132)
        self.assertIsNone(vm["used_bytes"])
        self.assertEqual(data["snapshot_count"], 2)
        self.assertTrue(data["snapshots"][0]["purgeable"])
        self.assertIsNone(data["snapshots"][0]["private_bytes"])
        self.assertEqual(data["snapshots"][1]["private_bytes"], 17)
        self.assertEqual(system["snapshot_status"], "ok")
        self.assertEqual(vm["snapshot_status"], "not_requested")
        self.assertNotIn("disk8", str(calls.call_args_list))

    def test_handles_isolation_and_missing_or_malformed_data(self):
        layout, calls = self.query({}, system=False)
        self.assertEqual(layout["status"], "isolated")
        calls.assert_not_called()
        layout, calls = self.query({("info", "-plist", "/System/Volumes/Data"): {
            "APFSContainerReference": "-plist injected", "DeviceIdentifier": "disk3s5",
        }})
        self.assertEqual(layout["status"], "unavailable")
        self.assertEqual(calls.call_count, 1)

    def test_distinguishes_empty_snapshot_list_from_unavailable(self):
        answers = {
            ("info", "-plist", "/System/Volumes/Data"): {
                "DeviceIdentifier": "disk3s5", "APFSContainerReference": "disk3",
            },
            ("apfs", "list", "-plist", "disk3"): {"Containers": [{
                "ContainerReference": "disk3",
                "Volumes": [{"DeviceIdentifier": "disk3s5", "Roles": ["Data"]}],
            }]},
        }
        volume, = self.query(answers)[0]["volumes"]
        self.assertEqual(volume["snapshot_status"], "unavailable")
        self.assertIsNone(volume["snapshot_count"])
        answers[("apfs", "listSnapshots", "-plist", "disk3s5")] = {"Snapshots": []}
        volume, = self.query(answers)[0]["volumes"]
        self.assertEqual(volume["snapshot_status"], "ok")
        self.assertEqual(volume["snapshot_count"], 0)
