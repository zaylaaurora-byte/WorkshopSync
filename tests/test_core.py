"""Unit, live Steam API, preset/manifest, and PySide6 GUI smoke tests."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6 import QtWidgets  # noqa: E402

import app as gui_app  # noqa: E402
from game_presets import detect_game_mod_dir, list_preset_choices  # noqa: E402
from steam_api import (  # noqa: E402
    CollectionResult,
    WorkshopItem,
    clean_mod_title,
    extract_workshop_ids,
    format_speed,
    resolve_input,
)
from steamcmd_runner import (  # noqa: E402
    _get_dir_size_bytes,
    _move_game_native_mod,
    _tail_new_lines,
    build_runscript,
    check_items_local_status,
    compute_item_destinations,
    compute_sync_code,
    delete_installed_mod,
    load_manifest,
    parse_steamcmd_line,
    sanitize_folder_name,
    save_manifest,
)


class TestCoreHelpers(unittest.TestCase):
    def test_extract_workshop_ids_urls_and_bare(self) -> None:
        raw = (
            "https://steamcommunity.com/sharedfiles/filedetails/?id=3725160942\n"
            "https://steamcommunity.com/workshop/filedetails/?id=3396446795&searchtext=moodle, "
            "3543229299 3725160942"
        )
        self.assertEqual(
            extract_workshop_ids(raw),
            ["3725160942", "3396446795", "3543229299"],
        )
        self.assertEqual(extract_workshop_ids(""), [])

    def test_clean_mod_title(self) -> None:
        self.assertEqual(clean_mod_title("[B42]Project RV Interior"), "Project RV Interior")
        self.assertEqual(clean_mod_title("Mod Options (Build 41/42)"), "Mod Options")
        self.assertEqual(clean_mod_title("NeatUI Framework [B42] [UPDATED]"), "NeatUI Framework")
        self.assertEqual(clean_mod_title("[B42]"), "[B42]")

    def test_sanitize_folder_name_and_reserved(self) -> None:
        self.assertEqual(
            sanitize_folder_name('  [B42] Cool: "Mod" <v1.0>?..  '),
            "[B42] Cool Mod v1.0",
        )
        self.assertEqual(sanitize_folder_name("///..."), "WorkshopMod")
        self.assertEqual(sanitize_folder_name("CON"), "_CON")
        self.assertEqual(sanitize_folder_name("lpt1.txt"), "_lpt1.txt")

    def test_format_speed(self) -> None:
        self.assertEqual(format_speed(0), "0.0 MB/s")
        self.assertEqual(format_speed(512), "512 B/s")
        self.assertEqual(format_speed(512 * 1024), "512 KB/s")
        self.assertEqual(format_speed(4.5 * 1024 * 1024), "4.5 MB/s")

    def test_build_runscript_order_tuples_and_validate(self) -> None:
        script = build_runscript(
            staging_dir=Path(r"C:\mods\staging"),
            app_id="108600",
            item_ids=["3396446795", ("4000", "3543229299")],
            validate=True,
        )
        lines = script.strip().splitlines()
        self.assertEqual(lines[0], "@ShutdownOnFailedCommand 0")
        self.assertEqual(lines[1], "@NoPromptForPassword 1")
        self.assertTrue(lines[2].startswith("force_install_dir "))
        self.assertEqual(lines[3], "login anonymous")
        self.assertLess(
            lines.index(lines[2]),
            lines.index("login anonymous"),
            "force_install_dir must precede login",
        )
        self.assertEqual(lines[4], "workshop_download_item 108600 3396446795 validate")
        self.assertEqual(lines[5], "workshop_download_item 4000 3543229299 validate")
        self.assertEqual(lines[-1], "quit")

    def test_parse_steamcmd_line(self) -> None:
        self.assertEqual(
            parse_steamcmd_line("Downloading item 3396446795 ..."),
            ("downloading", "3396446795", ""),
        )
        self.assertEqual(
            parse_steamcmd_line(
                'Success. Downloaded item 3396446795 to "C:\\mods\\3396446795" (180592 bytes)'
            ),
            ("downloaded", "3396446795", ""),
        )
        self.assertEqual(
            parse_steamcmd_line("ERROR! Timeout downloading item 3543229299"),
            ("timeout", "3543229299", "Timeout"),
        )
        self.assertEqual(
            parse_steamcmd_line("ERROR! Download item 123456789 failed (No subscription)"),
            ("error", "123456789", "No subscription"),
        )

    def test_tail_new_lines_and_dir_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_file = root / "console_log.txt"
            self.assertEqual(_tail_new_lines(log_file, 0), ([], 0))

            log_file.write_bytes(b"line one\nline two\npart")
            lines, off = _tail_new_lines(log_file, 0)
            self.assertEqual(lines, ["line one", "line two"])
            self.assertEqual(off, len(b"line one\nline two\n"))

            lines_p, off_p = _tail_new_lines(log_file, off, include_partial=True)
            self.assertEqual(lines_p, ["part"])
            self.assertEqual(off_p, log_file.stat().st_size)

            log_file.write_bytes(b"new\n")
            lines_r, off_r = _tail_new_lines(log_file, off_p)
            self.assertEqual(lines_r, ["new"])
            self.assertEqual(off_r, 4)

            sub = root / "sub"
            sub.mkdir()
            (sub / "a.bin").write_bytes(b"12345")
            (sub / "b.bin").write_bytes(b"1234567")
            self.assertEqual(_get_dir_size_bytes(sub), 12)


class TestPresetsManifestAndUnwrap(unittest.TestCase):
    def test_game_presets_and_custom_override(self) -> None:
        choices = list_preset_choices({"999999": {"name": "My Game", "dest_dir": "C:/mods"}})
        self.assertEqual(choices[0][0], "custom")
        self.assertTrue(any(pid == "999999" for pid, _ in choices))
        self.assertTrue(any(pid == "108600" for pid, _ in choices))

        gname, dpath, preset = detect_game_mod_dir(
            "999999",
            {"999999": {"name": "My Game", "dest_dir": "C:/my_mods", "layout": "clean_name"}},
        )
        self.assertEqual(gname, "My Game")
        self.assertEqual(dpath, Path("C:/my_mods"))
        self.assertIsNotNone(preset)
        self.assertEqual(preset.default_layout, "clean_name")

    def test_clean_name_collision_and_game_native_unwrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "dest"
            dest.mkdir()
            items = [
                WorkshopItem("111", "[B42] Cool Mod", "108600", 100, time_updated=500),
                WorkshopItem("222", "Cool Mod (Build 41)", "108600", 200, time_updated=600),
                WorkshopItem("333", "Unique Mod", "108600", 300, time_updated=700),
            ]
            dmap = compute_item_destinations(dest, "108600", items, "clean_name")
            self.assertEqual(dmap["111"].name, "Cool Mod [111]")
            self.assertEqual(dmap["222"].name, "Cool Mod [222]")
            self.assertEqual(dmap["333"].name, "Unique Mod")

            # Test game_native unwrap (mods/<SubMod>)
            staged = Path(tmp) / "staged" / "333"
            (staged / "mods" / "UniqueModFolder").mkdir(parents=True)
            (staged / "mods" / "UniqueModFolder" / "mod.info").write_text("id=Unique", encoding="utf-8")
            installed = _move_game_native_mod(staged, dest, dmap["333"], ("mods",))
            self.assertEqual(len(installed), 1)
            self.assertTrue((dest / "UniqueModFolder" / "mod.info").is_file())

            # Test manifest save/load, update detection, sync code, and delete
            save_manifest(
                dest,
                {
                    "333": {
                        "title": "Unique Mod",
                        "time_updated": 650,
                        "paths": ["UniqueModFolder"],
                    }
                },
            )
            loaded = load_manifest(dest)
            self.assertIn("333", loaded)

            status_map = check_items_local_status(dest, "108600", items, "game_native")
            self.assertEqual(status_map["333"][0], "update_available")
            self.assertEqual(status_map["111"][0], "missing")

            code_a = compute_sync_code(items, status_map)
            status_map_b = dict(status_map)
            status_map_b["111"] = ("installed", [dest / "Cool Mod [111]"])
            code_b = compute_sync_code(items, status_map_b)
            self.assertTrue(code_a.startswith("SYNC-"))
            self.assertNotEqual(code_a, code_b)

            delete_installed_mod(dest, "333", installed)
            self.assertFalse((dest / "UniqueModFolder").exists())
            self.assertNotIn("333", load_manifest(dest))


class TestLiveSteamAPI(unittest.TestCase):
    def test_resolve_collection_3725160942(self) -> None:
        res = resolve_input("https://steamcommunity.com/sharedfiles/filedetails/?id=3725160942")
        self.assertTrue(res.is_collection)
        self.assertEqual(res.app_id, "108600")
        self.assertEqual(len(res.items), 190)
        self.assertTrue(all(it.title and it.app_id == "108600" for it in res.items))
        self.assertTrue(any(it.file_size > 0 for it in res.items))

    def test_resolve_single_item_3396446795(self) -> None:
        res = resolve_input("3396446795")
        self.assertFalse(res.is_collection)
        self.assertEqual(res.app_id, "108600")
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.items[0].item_id, "3396446795")
        self.assertIn("Moodle", res.items[0].title)


class TestGuiSmoke(unittest.TestCase):
    def test_pyside_dashboard_and_sync_dialog_smoke(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        win = gui_app.MainWindow()
        try:
            qapp.processEvents()
            self.assertEqual(win.watermark_label.text(), "Owned by Off-Script Studios")
            self.assertEqual(gui_app.BUY_ME_A_COFFEE_URL, "https://buymeacoffee.com/zaylaaurorq")
            self.assertEqual(gui_app.GITHUB_URL, "https://github.com/zaylaaurora-byte/WorkshopSync")
            self.assertIn("WorkshopSync", win.windowTitle())
            self.assertIsInstance(win.speed_chart, gui_app.SpeedAreaChart)
            self.assertIsInstance(win.batch_chart, gui_app.BatchPillBarChart)
            self.assertGreaterEqual(win.preset_combo.count(), 10)
            self.assertEqual(win.mods_table.columnCount(), 7)

            sample_res = CollectionResult(
                "3725160942",
                "B42 STABLE - Essential Mods",
                "108600",
                True,
                [WorkshopItem("3396446795", "Moodle Framework", "108600", 180592, 100)],
            )
            win._populate_table(sample_res)
            self.assertIn("B42 STABLE - Essential Mods", win.active_collection_label.text())
            self.assertIn("B42 STABLE - Essential Mods", win.windowTitle())

            dlg = gui_app.SyncCheckDialog(
                win,
                sample_res,
                {"3396446795": ("missing", [])},
                {"3396446795": "Timeout"},
                "SYNC-123456",
            )
            self.assertEqual(len(dlg.fix_items), 1)
            self.assertIn("SYNC-123456", dlg.sync_code_pill.text())
            dlg.close()
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
