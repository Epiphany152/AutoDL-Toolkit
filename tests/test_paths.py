"""Unified user-data directory resolution and module wiring.

Verifies defaults, environment overrides, and that the Grab and SSH backends use
the external data root instead of the previous per-user AppData directories.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app_paths  # noqa: E402
import grab.app as grab_app  # noqa: E402
from sshmgr import config as ssh_config  # noqa: E402
from sshmgr import store, tunnel  # noqa: E402

EXPECTED_ROOT = (ROOT.parent / "AutoDLToolkit-Data").resolve()


class DefaultPathTests(unittest.TestCase):
    def test_default_root_sits_next_to_the_project(self):
        root, grab, manager, logs = app_paths.resolve({})
        self.assertEqual(root, EXPECTED_ROOT)
        self.assertEqual(grab, EXPECTED_ROOT / "grab")
        self.assertEqual(manager, EXPECTED_ROOT / "manager")
        self.assertEqual(logs, EXPECTED_ROOT / "logs")

    def test_module_constants_match_resolved_defaults(self):
        self.assertEqual(app_paths.DATA_ROOT, EXPECTED_ROOT)
        self.assertEqual(app_paths.GRAB_DATA_DIR, EXPECTED_ROOT / "grab")
        self.assertEqual(app_paths.MANAGER_DATA_DIR, EXPECTED_ROOT / "manager")
        self.assertEqual(app_paths.LOG_DIR, EXPECTED_ROOT / "logs")

    def test_data_root_is_outside_the_repository(self):
        self.assertNotEqual(app_paths.DATA_ROOT, ROOT)
        self.assertNotIn(ROOT, app_paths.DATA_ROOT.parents)

    def test_default_paths_do_not_fall_back_to_appdata(self):
        for path in (app_paths.DATA_ROOT, app_paths.GRAB_DATA_DIR,
                     app_paths.MANAGER_DATA_DIR, app_paths.LOG_DIR):
            self.assertNotIn("AutoDLManager", str(path))
            self.assertNotIn("AppData", str(path))
        self.assertEqual(ssh_config.APP_ROOT, app_paths.MANAGER_DATA_DIR)
        self.assertEqual(ssh_config.LOG_DIR, app_paths.LOG_DIR)


class OverridePathTests(unittest.TestCase):
    def test_root_override_moves_all_module_directories(self):
        root, grab, manager, logs = app_paths.resolve({"AUTODL_TOOLKIT_DATA_DIR": r"E:\Custom\Data"})
        self.assertEqual(root, Path(r"E:\Custom\Data"))
        self.assertEqual((grab, manager, logs),
                         (root / "grab", root / "manager", root / "logs"))

    def test_module_overrides_take_precedence_over_root(self):
        env = {
            "AUTODL_TOOLKIT_DATA_DIR": r"E:\Custom\Data",
            "AUTODLGRAB_DATA": r"E:\Elsewhere\grab",
            "AUTODL_MANAGER_DATA_DIR": r"E:\Elsewhere\manager",
            "AUTODL_TOOLKIT_LOG_DIR": r"E:\Elsewhere\logs",
        }
        root, grab, manager, logs = app_paths.resolve(env)
        self.assertEqual(root, Path(r"E:\Custom\Data"))
        self.assertEqual(grab, Path(r"E:\Elsewhere\grab"))
        self.assertEqual(manager, Path(r"E:\Elsewhere\manager"))
        self.assertEqual(logs, Path(r"E:\Elsewhere\logs"))

    def test_relative_overrides_resolve_against_the_project(self):
        root, grab, manager, logs = app_paths.resolve({"AUTODL_TOOLKIT_DATA_DIR": "local-data"})
        self.assertEqual(root, (ROOT / "local-data").resolve())
        self.assertEqual(grab, (ROOT / "local-data" / "grab").resolve())

    def test_blank_values_are_ignored(self):
        root, grab, manager, logs = app_paths.resolve({
            "AUTODL_TOOLKIT_DATA_DIR": "   ",
            "AUTODLGRAB_DATA": "",
            "AUTODL_MANAGER_DATA_DIR": "",
            "AUTODL_TOOLKIT_LOG_DIR": "",
        })
        self.assertEqual(root, EXPECTED_ROOT)
        self.assertEqual(grab, EXPECTED_ROOT / "grab")


class ModuleWiringTests(unittest.TestCase):
    def test_grab_uses_the_external_data_directory(self):
        self.assertEqual(grab_app.DATA, app_paths.GRAB_DATA_DIR)
        self.assertEqual(grab_app.DATA.name, "grab")
        self.assertNotIn("AppData", str(grab_app.DATA))

    def test_ssh_instance_record_uses_manager_directory(self):
        self.assertEqual(ssh_config.INSTANCES_FILE,
                         app_paths.MANAGER_DATA_DIR / "config" / "instances.json")
        self.assertEqual(ssh_config.CONFIG_DIR, app_paths.MANAGER_DATA_DIR / "config")

    def test_tunnel_pid_record_uses_manager_directory(self):
        instance = store.new_instance("root", "a.example.com", 1000, "Box")
        paths = tunnel._paths(instance)
        self.assertEqual(paths["pid"].parent, app_paths.MANAGER_DATA_DIR / "tunnels")
        self.assertEqual(paths["log"].parent, app_paths.LOG_DIR)


if __name__ == "__main__":
    unittest.main()
