"""Unit, live Steam API, preset/manifest/reuse, and PySide6 GUI smoke tests."""

from __future__ import annotations

import ast
import builtins
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6 import QtWidgets  # noqa: E402

import app as gui_app  # noqa: E402
from game_presets import (  # noqa: E402
    detect_game_mod_dir,
    discover_installed_steam_games,
    list_preset_choices,
)
from steam_api import (  # noqa: E402
    CollectionResult,
    WorkshopItem,
    clean_mod_title,
    extract_workshop_ids,
    format_speed,
    resolve_input,
    resolve_share_code_data,
)
from modpacks import (  # noqa: E402
    CustomModpack,
    decode_share_code,
    delete_saved_pack,
    encode_share_code,
    export_syncpack,
    extract_share_code,
    import_syncpack,
    load_saved_packs,
    save_custom_pack,
)
from updater import (  # noqa: E402
    APP_VERSION,
    UpdateInfo,
    _pick_release_asset,
    check_for_update,
    create_windows_updater_script,
    download_update_asset,
    is_newer_version,
    parse_version,
)
from steamcmd_runner import (  # noqa: E402
    SteamCMDRunner,
    _dir_has_files,
    _find_pz_mod_roots,
    _get_dir_size_bytes,
    _install_paradox_mod,
    _is_pz_mod_root,
    _move_game_native_mod,
    _tail_new_lines,
    audit_installed_dependencies,
    build_runscript,
    check_items_local_status,
    compute_item_destinations,
    compute_sync_code,
    delete_installed_mod,
    heal_failed_item_state,
    install_existing_folder_to_game,
    load_manifest,
    parse_steamcmd_line,
    prepare_steamcmd_worker_dir,
    prune_empty_dirs,
    sanitize_folder_name,
    save_manifest,
)
from mod_vault import (  # noqa: E402
    ACTIVE_PROFILE_FILE,
    KEEP_MODS_FILE,
    _link_or_copy_tree,
    check_vault_status,
    clean_game_mods_folder,
    delete_collection_profile,
    deploy_collection_from_vault,
    export_pz_modlist_preset,
    get_default_vault_dir,
    get_vault_mod_path,
    import_existing_mods_to_vault,
    list_backups,
    list_collection_profiles,
    preview_clean_switch,
    prune_unused_vault_mods,
    read_active_game_profile,
    read_kept_mod_names,
    register_collection_profile,
    restore_backup,
    scan_installed_game_mods,
    set_kept_mod_names,
    store_mod_in_vault,
    vault_stats,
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

    def test_no_undefined_names_across_modules(self) -> None:
        for py_file in sorted(PROJECT_ROOT.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            defs = set(dir(builtins)) | {
                "__file__",
                "__name__",
                "__doc__",
                "__package__",
                "__spec__",
                "self",
                "cls",
            }
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defs.add(node.name)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                            defs.add(a.arg)
                        if node.args.vararg:
                            defs.add(node.args.vararg.arg)
                        if node.args.kwarg:
                            defs.add(node.args.kwarg.arg)
                elif isinstance(node, ast.Lambda):
                    for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                        defs.add(a.arg)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        defs.add(alias.asname or alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        defs.add(alias.asname or alias.name)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    defs.add(node.name)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    defs.add(node.id)

            ann_nodes: set[ast.AST] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.returns:
                        ann_nodes.update(ast.walk(node.returns))
                    for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                        if a.annotation:
                            ann_nodes.update(ast.walk(a.annotation))
                    if node.args.vararg and node.args.vararg.annotation:
                        ann_nodes.update(ast.walk(node.args.vararg.annotation))
                    if node.args.kwarg and node.args.kwarg.annotation:
                        ann_nodes.update(ast.walk(node.args.kwarg.annotation))
                elif isinstance(node, ast.AnnAssign) and node.annotation:
                    ann_nodes.update(ast.walk(node.annotation))

            undef = sorted(
                {
                    node.id
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Name)
                    and isinstance(node.ctx, ast.Load)
                    and node not in ann_nodes
                    and node.id not in defs
                }
            )
            self.assertEqual(undef, [], f"Undefined symbol(s) in {py_file.name}: {undef}")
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
    def test_game_presets_and_discovery(self) -> None:
        choices = list_preset_choices(
            {"999999": {"name": "My Game", "dest_dir": "C:/mods"}},
            include_discovered=False,
        )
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

        # Synthetic Steam appmanifest_*.acf discovery test
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "SteamLib"
            steamapps = lib / "steamapps"
            mod_dir = steamapps / "common" / "AwesomeGame" / "Mods"
            mod_dir.mkdir(parents=True)
            (steamapps / "appmanifest_777888.acf").write_text(
                '"AppState"\n{\n\t"appid"\t"777888"\n\t"name"\t"Awesome Game"\n\t"installdir"\t"AwesomeGame"\n}\n',
                encoding="utf-8",
            )
            discovered = discover_installed_steam_games([lib])
            self.assertIn("777888", discovered)
            self.assertEqual(discovered["777888"].guessed_mod_dir, mod_dir)

    def test_pz_b41_b42_multi_mod_unwrap_and_paradox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Multi-mod B42 item (like 1962761540)
            ws_item = root / "src" / "1962761540"
            (ws_item / "mods" / "ArmoredVestsPATCH" / "42").mkdir(parents=True)
            (ws_item / "mods" / "ArmoredVestsPATCH" / "common").mkdir(parents=True)
            (ws_item / "mods" / "ArmoredVestsPATCH" / "42" / "mod.info").write_text(
                "id=AVPatch\n", encoding="utf-8"
            )
            (ws_item / "mods" / "ArmoredVestsWORKSHOP").mkdir(parents=True)
            (ws_item / "mods" / "ArmoredVestsWORKSHOP" / "mod.info").write_text(
                "id=AVWork\n", encoding="utf-8"
            )

            roots = _find_pz_mod_roots(ws_item)
            self.assertEqual(
                {p.name for p in roots},
                {"ArmoredVestsPATCH", "ArmoredVestsWORKSHOP"},
            )

            pz_dest = root / "pz_mods"
            res = install_existing_folder_to_game(
                root / "src", pz_dest, app_id="108600", strategy="pz_mods", copy_mode=True
            )
            self.assertEqual(res["installed_folders"], 2)
            self.assertTrue(_is_pz_mod_root(pz_dest / "ArmoredVestsPATCH"))
            self.assertTrue((pz_dest / "ArmoredVestsPATCH" / "42" / "mod.info").is_file())
            self.assertTrue((pz_dest / "ArmoredVestsPATCH" / "common").is_dir())
            self.assertTrue(_is_pz_mod_root(pz_dest / "ArmoredVestsWORKSHOP"))

            # Paradox .mod descriptor generation
            pdx_src = root / "pdx_src" / "281990_item"
            pdx_src.mkdir(parents=True)
            (pdx_src / "descriptor.mod").write_text(
                'name="Tiny Outliner"\nversion="3.12.*"\n', encoding="utf-8"
            )
            pdx_dest = root / "pdx_mods"
            pdx_paths = _install_paradox_mod(pdx_src, pdx_dest, "1610578060", copy_only=True)
            self.assertTrue((pdx_dest / "1610578060" / "descriptor.mod").is_file())
            mod_file = pdx_dest / "1610578060.mod"
            self.assertIn(mod_file, pdx_paths)
            self.assertIn('path="mod/1610578060"', mod_file.read_text(encoding="utf-8"))

    def test_zero_redownload_local_cache_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_cache = root / "old_downloads"
            pz_item = old_cache / "3396446795" / "mods" / "MoodleFramework" / "42.0"
            pz_item.mkdir(parents=True)
            (pz_item / "mod.info").write_text("id=MoodleFramework\n", encoding="utf-8")

            game_mods = root / "Zomboid_mods"
            runner = SteamCMDRunner(steamcmd_dir=root / "steamcmd")
            item = WorkshopItem("3396446795", "Moodle Framework", "108600", 180592, 100)

            with mock.patch.object(
                runner, "ensure_steamcmd", side_effect=AssertionError("SteamCMD should not run!")
            ):
                summary = runner.download_items(
                    app_id="108600",
                    items=[item],
                    dest_dir=game_mods,
                    layout="game_native",
                    skip_existing=True,
                    strategy="pz_mods",
                    local_search_dirs=[old_cache],
                )
            self.assertEqual(summary.downloaded, 1)
            self.assertEqual(summary.failed_ids, [])
            self.assertTrue((game_mods / "MoodleFramework" / "42.0" / "mod.info").is_file())
            self.assertIn("3396446795", load_manifest(game_mods))

    def test_empty_dir_detection_pruning_and_dependency_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "mods"
            # Empty nested dir + 0-byte file should NOT count as installed
            empty_mod = dest / "EmptyMod" / "42"
            empty_mod.mkdir(parents=True)
            (empty_mod / "mod.info").write_bytes(b"")
            self.assertFalse(_dir_has_files(dest / "EmptyMod"))

            # Real mod requiring missing \damnlib
            real_mod = dest / "73nissanGTR" / "42.13"
            real_mod.mkdir(parents=True)
            (real_mod / "mod.info").write_text(
                "id=73nissanGTR\nrequire=\\damnlib\n", encoding="utf-8"
            )
            self.assertTrue(_dir_has_files(dest / "73nissanGTR"))

            items = [
                WorkshopItem("111", "EmptyMod", "108600", 100),
                WorkshopItem("222", "73nissanGTR", "108600", 100),
            ]
            smap = check_items_local_status(dest, "108600", items, "game_native")
            self.assertEqual(smap["111"][0], "empty_corrupted")
            self.assertEqual(smap["222"][0], "installed")

            # Audit missing PZ dependency
            pz_deps = audit_installed_dependencies(dest, "108600")
            self.assertEqual(len(pz_deps), 1)
            self.assertEqual(pz_deps[0]["dep_id"], "damnlib")

            # Prune removes EmptyMod but keeps 73nissanGTR
            removed = prune_empty_dirs(dest)
            self.assertEqual(removed, 1)
            self.assertFalse((dest / "EmptyMod").exists())
            self.assertTrue((dest / "73nissanGTR").exists())

            # RimWorld About.xml dependency audit extracting Workshop ID
            rw_dest = root / "rw_mods"
            rw_mod = rw_dest / "CoolMod" / "About"
            rw_mod.mkdir(parents=True)
            (rw_mod / "About.xml").write_text(
                "<ModMetaData><name>Cool Mod</name><packageId>user.coolmod</packageId>"
                "<modDependencies><li><packageId>brrainz.harmony</packageId>"
                "<displayName>Harmony</displayName>"
                "<steamWorkshopUrl>https://steamcommunity.com/sharedfiles/filedetails/?id=2009463077</steamWorkshopUrl>"
                "</li></modDependencies></ModMetaData>",
                encoding="utf-8",
            )
            rw_deps = audit_installed_dependencies(rw_dest, "294100")
            self.assertEqual(len(rw_deps), 1)
            self.assertEqual(rw_deps[0]["dep_id"], "Harmony")
            self.assertEqual(rw_deps[0]["workshop_id"], "2009463077")

    def test_clean_name_collision_and_manifest_sync_code(self) -> None:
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

            staged = Path(tmp) / "staged" / "333"
            (staged / "mods" / "UniqueModFolder").mkdir(parents=True)
            (staged / "mods" / "UniqueModFolder" / "mod.info").write_text("id=Unique", encoding="utf-8")
            installed = _move_game_native_mod(staged, dest, dmap["333"], ("mods",), app_id="108600")
            self.assertEqual(len(installed), 1)
            self.assertTrue((dest / "UniqueModFolder" / "mod.info").is_file())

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


class TestCustomModpacksAndSharing(unittest.TestCase):
    def test_share_code_round_trip_and_compactness(self) -> None:
        ids_190 = [str(2000000000 + i) for i in range(190)]
        code = encode_share_code(
            "Friday Night Zomboid Server",
            "108600",
            ids_190,
            author="Zayla",
            notes="Build 42 co-op pack",
            source_id="3725160942",
        )
        self.assertTrue(code.startswith("WSYNC1:"))
        self.assertLess(len(code), 1500)

        discord_msg = f"Hey guys paste this into WorkshopSync:\n```text\n{code}\n```\nReady to play!"
        self.assertEqual(extract_share_code(discord_msg), code)

        decoded = decode_share_code(discord_msg)
        self.assertEqual(decoded["n"], "Friday Night Zomboid Server")
        self.assertEqual(decoded["a"], "108600")
        self.assertEqual(decoded["by"], "Zayla")
        self.assertEqual(decoded["note"], "Build 42 co-op pack")
        self.assertEqual(decoded["src"], "3725160942")
        self.assertEqual(decoded["ids"], ids_190)

        with self.assertRaises(ValueError):
            decode_share_code("not a valid code")
        with self.assertRaises(ValueError):
            decode_share_code("WSYNC1:!!!corrupt!!!")

    def test_syncpack_file_and_local_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pack = CustomModpack(
                pack_id="my-pack-1",
                title="Custom Co-op Pack",
                app_id="108600",
                author="Host",
                notes="Load order verified",
                source_id="3725160942",
                items=[
                    WorkshopItem("111", "Mod A", "108600", 1024, time_updated=500),
                    WorkshopItem("222", "Mod B", "108600", 2048, time_updated=600, is_dependency=True),
                ],
            )
            exported = export_syncpack(pack, root / "custom.syncpack")
            self.assertTrue(exported.is_file())
            imported = import_syncpack(exported)
            self.assertEqual(imported.title, "Custom Co-op Pack")
            self.assertEqual(imported.app_id, "108600")
            self.assertEqual(imported.author, "Host")
            self.assertEqual([i.item_id for i in imported.items], ["111", "222"])
            self.assertTrue(imported.items[1].is_dependency)

            saved = save_custom_pack(root, pack)
            self.assertEqual(len(saved), 1)
            reloaded = load_saved_packs(root)
            self.assertEqual(len(reloaded), 1)
            self.assertEqual(reloaded[0].title, "Custom Co-op Pack")

            after_del = delete_saved_pack(root, "my-pack-1")
            self.assertEqual(after_del, [])

    def test_resolve_share_code_data_preserves_order(self) -> None:
        decoded = {
            "v": 1,
            "n": "Squad Pack",
            "a": "108600",
            "ids": ["222", "111"],
            "src": "999",
        }
        fake_details = {
            "111": {"title": "Alpha", "consumer_app_id": "108600", "file_size": 100, "time_updated": 1},
            "222": {"title": "Beta", "consumer_app_id": "108600", "file_size": 200, "time_updated": 2},
        }
        with mock.patch("steam_api.fetch_item_details", return_value=fake_details):
            res = resolve_share_code_data(decoded)
        self.assertEqual(res.title, "Squad Pack")
        self.assertEqual(res.app_id, "108600")
        self.assertEqual([it.item_id for it in res.items], ["222", "111"])


class TestModVaultAndCleanSwitch(unittest.TestCase):
    def test_vault_single_copy_cache_and_link_or_copy_deploy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault_dir = get_default_vault_dir(root)
            dest_dir = root / "Zomboid" / "mods"

            raw_mod = root / "raw" / "3396446795"
            mod42 = raw_mod / "mods" / "MoodleFramework" / "42"
            mod42.mkdir(parents=True)
            (mod42 / "mod.info").write_text("id=MoodleFramework\nname=Moodle Framework\n", encoding="utf-8")
            (mod42 / "payload.bin").write_bytes(b"MF_DATA_12345")

            item = WorkshopItem("3396446795", "Moodle Framework", "108600", 13, time_updated=500)
            cached_path = store_mod_in_vault(vault_dir, "108600", item, raw_mod)
            self.assertEqual(cached_path, vault_dir / "mods" / "108600" / "3396446795")
            self.assertEqual(get_vault_mod_path(vault_dir, "108600", "3396446795"), cached_path)

            # Remove original raw download to confirm Vault owns its independent cached copy
            import shutil

            shutil.rmtree(raw_mod)
            self.assertTrue((cached_path / "mods" / "MoodleFramework" / "42" / "mod.info").is_file())

            st_same = check_vault_status(vault_dir, "108600", [item])
            self.assertEqual(st_same["3396446795"][0], "cached")
            st_newer = check_vault_status(
                vault_dir,
                "108600",
                [WorkshopItem("3396446795", "Moodle Framework", "108600", 13, time_updated=600)],
            )
            self.assertEqual(st_newer["3396446795"][0], "update_available")
            st_miss = check_vault_status(
                vault_dir,
                "108600",
                [WorkshopItem("9999999", "Missing Mod", "108600", 10, time_updated=100)],
            )
            self.assertEqual(st_miss["9999999"][0], "missing")

            # Link-or-copy tree fallback when os.link raises OSError (e.g. cross-volume)
            fb_dst = root / "cross_vol_copy"
            with mock.patch("mod_vault.os.link", side_effect=OSError("EXDEV")):
                _link_or_copy_tree(cached_path, fb_dst)
            self.assertEqual(
                (fb_dst / "mods" / "MoodleFramework" / "42" / "payload.bin").read_bytes(),
                b"MF_DATA_12345",
            )

            col = CollectionResult("3725160942", "PZ Essential Pack", "108600", True, [item])
            deploy_res = deploy_collection_from_vault(
                vault_dir=vault_dir,
                dest_dir=dest_dir,
                result=col,
                layout="game_native",
                strategy="pz_mods",
                clean_switch=True,
            )
            self.assertEqual(deploy_res.deployed_ids, ["3396446795"])
            self.assertEqual(deploy_res.missing_ids, [])
            self.assertEqual(deploy_res.pz_mod_ids, ["MoodleFramework"])
            self.assertTrue((dest_dir / "MoodleFramework" / "42" / "mod.info").is_file())
            self.assertTrue((dest_dir / ACTIVE_PROFILE_FILE).is_file())

            active = read_active_game_profile(dest_dir)
            self.assertIsNotNone(active)
            self.assertEqual(active["collection_id"], "3725160942")
            self.assertEqual(active["pz_mod_ids"], ["MoodleFramework"])

    def test_clean_switch_pins_backups_restore_and_paradox_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault_dir = root / "vault"
            dest_dir = root / "pz_mods"

            # Cache two PZ collections in Vault
            src_a = root / "src_a"
            (src_a / "mods" / "ModAlpha").mkdir(parents=True)
            (src_a / "mods" / "ModAlpha" / "mod.info").write_text("id=ModAlpha\n", encoding="utf-8")
            item_a = WorkshopItem("111001", "Mod Alpha", "108600", 50, time_updated=100)
            store_mod_in_vault(vault_dir, "108600", item_a, src_a)

            src_b = root / "src_b"
            (src_b / "mods" / "ModBeta").mkdir(parents=True)
            (src_b / "mods" / "ModBeta" / "mod.info").write_text("id=ModBeta\n", encoding="utf-8")
            item_b = WorkshopItem("222002", "Mod Beta", "108600", 50, time_updated=100)
            store_mod_in_vault(vault_dir, "108600", item_b, src_b)

            col_a = CollectionResult("1000", "Pack A", "108600", True, [item_a])
            col_b = CollectionResult("2000", "Pack B", "108600", True, [item_b])

            deploy_collection_from_vault(vault_dir, dest_dir, col_a, layout="game_native", clean_switch=True)
            self.assertTrue((dest_dir / "ModAlpha").is_dir())

            # Add one untracked manual mod and one pinned manual mod
            (dest_dir / "ManualUntracked").mkdir()
            (dest_dir / "ManualUntracked" / "mod.info").write_text("id=ManualUntracked\n", encoding="utf-8")
            (dest_dir / "PinnedManual").mkdir()
            (dest_dir / "PinnedManual" / "mod.info").write_text("id=PinnedManual\n", encoding="utf-8")
            set_kept_mod_names(dest_dir, ["PinnedManual"])
            self.assertTrue((dest_dir / KEEP_MODS_FILE).is_file())
            self.assertEqual(read_kept_mod_names(dest_dir), ["PinnedManual"])

            preview = preview_clean_switch(dest_dir, "108600", [item_b], vault_dir)
            self.assertEqual([p.name for p in preview["remove_paths"]], ["ModAlpha"])
            self.assertEqual([p.name for p in preview["backup_paths"]], ["ManualUntracked"])
            self.assertEqual(preview["kept_names"], ["PinnedManual"])
            self.assertEqual(preview["vault_cached_ids"], ["222002"])

            res_b = deploy_collection_from_vault(
                vault_dir,
                dest_dir,
                col_b,
                layout="game_native",
                clean_switch=True,
                backup_untracked=True,
            )
            self.assertFalse((dest_dir / "ModAlpha").exists())
            self.assertTrue((dest_dir / "ModBeta").is_dir())
            self.assertTrue((dest_dir / "PinnedManual" / "mod.info").is_file())
            self.assertFalse((dest_dir / "ManualUntracked").exists())
            self.assertIsNotNone(res_b.clean_result)
            self.assertIsNotNone(res_b.clean_result.backup_dir)

            backups = list_backups(vault_dir, "108600")
            self.assertEqual(len(backups), 1)
            self.assertIn("ManualUntracked", backups[0]["items"])

            restored = restore_backup(Path(backups[0]["backup_dir"]), dest_dir)
            self.assertTrue(any(p.name == "ManualUntracked" for p in restored))
            self.assertTrue((dest_dir / "ManualUntracked" / "mod.info").is_file())

            # Paradox .mod descriptor cleanup, backup, and pin protection
            pdx_src = root / "pdx_src"
            pdx_src.mkdir()
            (pdx_src / "descriptor.mod").write_text('name="Tiny Outliner"\nversion="3.12.*"\n', encoding="utf-8")
            pdx_item = WorkshopItem("1610578060", "Tiny Outliner", "281990", 64, time_updated=100)
            store_mod_in_vault(vault_dir, "281990", pdx_item, pdx_src)

            pdx_dest = root / "Paradox" / "Stellaris" / "mod"
            pdx_col = CollectionResult("3000", "Stellaris Pack", "281990", True, [pdx_item])
            deploy_collection_from_vault(
                vault_dir, pdx_dest, pdx_col, layout="game_native", strategy="paradox_mod", clean_switch=True
            )
            self.assertTrue((pdx_dest / "1610578060" / "descriptor.mod").is_file())
            self.assertTrue((pdx_dest / "1610578060.mod").is_file())

            (pdx_dest / "LocalPdxMod").mkdir()
            (pdx_dest / "LocalPdxMod" / "descriptor.mod").write_text('name="Local"\n', encoding="utf-8")
            (pdx_dest / "LocalPdxMod.mod").write_text('name="Local"\npath="mod/LocalPdxMod"\n', encoding="utf-8")
            (pdx_dest / "PinnedPdxMod").mkdir()
            (pdx_dest / "PinnedPdxMod" / "descriptor.mod").write_text('name="Pinned"\n', encoding="utf-8")
            (pdx_dest / "PinnedPdxMod.mod").write_text('name="Pinned"\npath="mod/PinnedPdxMod"\n', encoding="utf-8")
            set_kept_mod_names(pdx_dest, ["PinnedPdxMod"])

            pdx_clean = clean_game_mods_folder(pdx_dest, "281990", vault_dir, backup_untracked=True)
            self.assertFalse((pdx_dest / "1610578060").exists())
            self.assertFalse((pdx_dest / "1610578060.mod").exists())
            self.assertFalse((pdx_dest / "LocalPdxMod").exists())
            self.assertFalse((pdx_dest / "LocalPdxMod.mod").exists())
            self.assertTrue((pdx_dest / "PinnedPdxMod").is_dir())
            self.assertTrue((pdx_dest / "PinnedPdxMod.mod").is_file())
            self.assertIsNotNone(pdx_clean.backup_dir)
            self.assertTrue((pdx_clean.backup_dir / "LocalPdxMod.mod").is_file())

    def test_collection_library_prune_import_and_pz_preset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault_dir = root / "vault"

            used_src = root / "used_src"
            used_src.mkdir()
            (used_src / "data.txt").write_bytes(b"USED" * 20)
            used_item = WorkshopItem("1001", "Used Mod", "108600", 80, time_updated=100)
            store_mod_in_vault(vault_dir, "108600", used_item, used_src)

            orphan_src = root / "orphan_src"
            orphan_src.mkdir()
            (orphan_src / "data.txt").write_bytes(b"ORPHAN" * 50)
            orphan_item = WorkshopItem("9999", "Orphan Mod", "108600", 300, time_updated=100)
            store_mod_in_vault(vault_dir, "108600", orphan_item, orphan_src)

            col = CollectionResult("7777", "Kept Collection", "108600", True, [used_item])
            register_collection_profile(vault_dir, col, source_url="https://steamcommunity.com/sharedfiles/filedetails/?id=7777")

            profiles = list_collection_profiles(vault_dir)
            self.assertEqual(len(profiles), 1)
            self.assertEqual(profiles[0]["cached_count"], 1)
            self.assertEqual(profiles[0]["missing_count"], 0)

            stats_before = vault_stats(vault_dir)
            self.assertEqual(stats_before["mod_count"], 2)
            self.assertEqual(stats_before["unused_count"], 1)
            self.assertEqual(stats_before["collection_count"], 1)

            removed_count, freed_bytes = prune_unused_vault_mods(vault_dir)
            self.assertEqual(removed_count, 1)
            self.assertGreater(freed_bytes, 0)
            self.assertIsNone(get_vault_mod_path(vault_dir, "108600", "9999"))
            self.assertIsNotNone(get_vault_mod_path(vault_dir, "108600", "1001"))

            self.assertTrue(delete_collection_profile(vault_dir, "7777"))
            self.assertEqual(list_collection_profiles(vault_dir), [])
            self.assertIsNotNone(get_vault_mod_path(vault_dir, "108600", "1001"))

            # import_existing_mods_to_vault across manifest, steamapps, [id] folder, and descriptor.mod
            import_src = root / "old_mods"
            (import_src / "ManifestMod").mkdir(parents=True)
            (import_src / "ManifestMod" / "mod.info").write_text("id=ManifestMod\n", encoding="utf-8")
            save_manifest(
                import_src,
                {
                    "55501": {
                        "title": "Manifest Mod",
                        "app_id": "108600",
                        "time_updated": 123,
                        "paths": ["ManifestMod"],
                    }
                },
            )
            (import_src / "steamapps" / "workshop" / "content" / "108600" / "55502").mkdir(parents=True)
            (import_src / "steamapps" / "workshop" / "content" / "108600" / "55502" / "a.txt").write_text("x", encoding="utf-8")
            (import_src / "Cool Stuff [55503]").mkdir(parents=True)
            (import_src / "Cool Stuff [55503]" / "b.txt").write_text("y", encoding="utf-8")
            (import_src / "PdxNamedFolder").mkdir(parents=True)
            (import_src / "PdxNamedFolder" / "descriptor.mod").write_text('remote_file_id="55504"\n', encoding="utf-8")

            imp_res = import_existing_mods_to_vault(vault_dir, import_src, "108600")
            self.assertEqual(imp_res["imported"], 4)
            self.assertEqual(set(imp_res["imported_ids"]), {"55501", "55502", "55503", "55504"})

            # export_pz_modlist_preset -> isolated <tmp>/Zomboid/Lua/saved_modlists.txt
            pz_root = root / "Zomboid"
            pz_mods = pz_root / "mods"
            (pz_mods / "CoolMod" / "42").mkdir(parents=True)
            (pz_mods / "CoolMod" / "42" / "mod.info").write_text("id=CoolModId\n", encoding="utf-8")
            preset_file = export_pz_modlist_preset(pz_mods, "Friday: Co-op; Pack")
            self.assertEqual(preset_file, pz_root / "Lua" / "saved_modlists.txt")
            self.assertIn("Friday Co-op Pack:CoolModId;", preset_file.read_text(encoding="utf-8"))

            export_pz_modlist_preset(pz_mods, "Other Pack", pz_mod_ids=["OtherMod"])
            export_pz_modlist_preset(pz_mods, "Friday: Co-op; Pack", pz_mod_ids=["ModA", "ModB"])
            lines = preset_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, ["Friday Co-op Pack:ModA;ModB;", "Other Pack:OtherMod;"])

    def test_steamcmd_runner_vault_instant_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault_dir = root / "vault"
            raw_mod = root / "raw" / "3396446795"
            (raw_mod / "mods" / "MoodleFramework" / "42").mkdir(parents=True)
            (raw_mod / "mods" / "MoodleFramework" / "42" / "mod.info").write_text(
                "id=MoodleFramework\n", encoding="utf-8"
            )
            item = WorkshopItem("3396446795", "Moodle Framework", "108600", 120, time_updated=500)
            store_mod_in_vault(vault_dir, "108600", item, raw_mod)

            game_mods = root / "game_mods"
            statuses: list[tuple[str, str]] = []
            runner = SteamCMDRunner(
                steamcmd_dir=root / "steamcmd",
                on_item_status=lambda iid, st: statuses.append((iid, st)),
            )
            with mock.patch.object(
                runner, "ensure_steamcmd", side_effect=AssertionError("SteamCMD should not run!")
            ):
                summary = runner.download_items(
                    app_id="108600",
                    items=[item],
                    dest_dir=game_mods,
                    layout="game_native",
                    skip_existing=True,
                    strategy="pz_mods",
                    vault_dir=vault_dir,
                )
            self.assertEqual(summary.downloaded, 1)
            self.assertEqual(summary.failed_ids, [])
            self.assertIn(("3396446795", "Installed (Vault)"), statuses)
            self.assertTrue((game_mods / "MoodleFramework" / "42" / "mod.info").is_file())
            self.assertIn("3396446795", load_manifest(game_mods))

    def test_scan_installed_mods_and_extra_keep_clean_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault_dir = root / "vault"
            game_mods = root / "Zomboid" / "mods"
            (game_mods / "ModOne" / "42").mkdir(parents=True)
            (game_mods / "ModOne" / "42" / "mod.info").write_text(
                "name=Friendly Mod One\nid=ModOneId\n", encoding="utf-8"
            )
            (game_mods / "OldPackMod").mkdir(parents=True)
            (game_mods / "OldPackMod" / "mod.info").write_text(
                "name=Old Tracked Mod\nid=OldPackId\n", encoding="utf-8"
            )
            save_manifest(
                game_mods,
                {
                    "101": {"title": "Friendly Mod One", "app_id": "108600", "time_updated": 1, "paths": ["ModOne"]},
                    "202": {"title": "Old Tracked Mod", "app_id": "108600", "time_updated": 1, "paths": ["OldPackMod"]},
                },
            )
            scanned = scan_installed_game_mods(game_mods, "108600")
            self.assertEqual(len(scanned), 2)
            by_folder = {r["folder_name"]: r for r in scanned}
            self.assertEqual(by_folder["ModOne"]["display_name"], "Friendly Mod One")
            self.assertEqual(by_folder["ModOne"]["workshop_id"], "101")
            self.assertTrue(by_folder["ModOne"]["is_tracked"])

            res = clean_game_mods_folder(
                game_mods,
                "108600",
                vault_dir,
                backup_untracked=True,
                extra_keep_names=["ModOne"],
            )
            self.assertTrue((game_mods / "ModOne").is_dir())
            self.assertFalse((game_mods / "OldPackMod").exists())
            self.assertIn("ModOne", res.kept_names)

    def test_parallel_workers_auth_guard_and_smart_auto_heal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary_cmd = root / "steamcmd"
            primary_cmd.mkdir(parents=True)
            (primary_cmd / "steamcmd.exe").write_bytes(b"MZ" + b"\x00" * 64)
            (primary_cmd / "steamclient.dll").write_bytes(b"DLL")
            (primary_cmd / "package").mkdir()
            (primary_cmd / "package" / "cfg.txt").write_text("ok", encoding="utf-8")

            worker_dir = prepare_steamcmd_worker_dir(primary_cmd, 1)
            self.assertTrue((worker_dir / "steamcmd.exe").is_file())
            self.assertTrue((worker_dir / "package" / "cfg.txt").is_file())

            # Test heal_failed_item_state removes partial folder + corrupt caches
            stg = root / "staging"
            part = stg / "steamapps" / "workshop" / "downloads" / "108600" / "999"
            part.mkdir(parents=True)
            (part / "chunk.tmp").write_bytes(b"partial")
            (primary_cmd / "appcache").mkdir()
            (primary_cmd / "appcache" / "bad.vdf").write_text("bad", encoding="utf-8")
            repairs = heal_failed_item_state(stg, primary_cmd, "108600", "999", "Timeout")
            self.assertFalse(part.exists())
            self.assertFalse((primary_cmd / "appcache").exists())
            self.assertGreaterEqual(len(repairs), 2)

            # Test parallel_workers=2 with 1st attempt failing item 222, then Auto-Heal rescuing it!
            dest = root / "dest"
            vault = root / "vault"
            items = [
                WorkshopItem("111", "Fast Mod A", "108600", 500, time_updated=10),
                WorkshopItem("222", "Flaky Mod B", "108600", 300, time_updated=20),
            ]
            attempts_for_222 = {"count": 0}
            tels: list[object] = []

            def _fake_run_process(runner_self, cmd, line_cb=None, tail_console_log=False, poll_cb=None):
                script_file = Path(cmd[cmd.index("+runscript") + 1])
                script_txt = script_file.read_text(encoding="utf-8")
                import re as _re
                m_dir = _re.search(r'force_install_dir\s+"?([^"\r\n]+)"?', script_txt)
                stg_path = Path(m_dir.group(1).strip())
                for fid in _re.findall(r"workshop_download_item\s+\d+\s+(\d+)", script_txt):
                    if fid == "222" and attempts_for_222["count"] == 0:
                        attempts_for_222["count"] += 1
                        if line_cb:
                            line_cb("ERROR! Timeout downloading item 222")
                        continue
                    mod_dir = stg_path / "steamapps" / "workshop" / "content" / "108600" / fid / "mods" / f"Mod_{fid}"
                    mod_dir.mkdir(parents=True, exist_ok=True)
                    (mod_dir / "mod.info").write_text(f"id=Mod_{fid}\n", encoding="utf-8")
                    if line_cb:
                        line_cb(f"Success. Downloaded item {fid}")
                return 0

            runner = SteamCMDRunner(
                steamcmd_dir=primary_cmd,
                on_telemetry=tels.append,
            )
            with (
                mock.patch.object(SteamCMDRunner, "_is_bootstrapped", return_value=True),
                mock.patch.object(SteamCMDRunner, "_run_process", autospec=True, side_effect=_fake_run_process),
                mock.patch("steamcmd_runner.time.sleep", return_value=None),
            ):
                summary = runner.download_items(
                    app_id="108600",
                    items=items,
                    dest_dir=dest,
                    layout="game_native",
                    batch_size=1,
                    max_retries=1,
                    parallel_workers=2,
                    vault_dir=vault,
                )
            self.assertEqual(summary.failed_ids, [])
            self.assertEqual(summary.auto_healed, 1)
            self.assertEqual(summary.downloaded, 2)
            self.assertTrue((dest / "Mod_111" / "mod.info").is_file())
            self.assertTrue((dest / "Mod_222" / "mod.info").is_file())
            self.assertTrue(any(getattr(t, "active_workers", 1) >= 2 for t in tels))

            # Verify non-anonymous Steam login clamps parallel_workers cleanly to 1
            logs: list[str] = []
            auth_runner = SteamCMDRunner(steamcmd_dir=primary_cmd, on_log=logs.append)
            with (
                mock.patch.object(SteamCMDRunner, "_is_bootstrapped", return_value=True),
                mock.patch.object(SteamCMDRunner, "_run_process", autospec=True, side_effect=_fake_run_process),
                mock.patch.object(auth_runner, "_run_parallel_workers", side_effect=AssertionError("Should clamp to 1!")),
            ):
                auth_sum = auth_runner.download_items(
                    app_id="108600",
                    items=[WorkshopItem("333", "Auth Mod", "108600", 100, time_updated=30)],
                    dest_dir=root / "auth_dest",
                    layout="game_native",
                    username="my_steam_user",
                    password="pw",
                    parallel_workers=3,
                )
            self.assertEqual(auth_sum.failed_ids, [])
            self.assertTrue(any("Using 1 SteamCMD worker" in ln for ln in logs))


class TestGuiSmoke(unittest.TestCase):
    def test_pyside_dashboard_and_dialogs_smoke(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.assertEqual(APP_VERSION, "2.0.1")
        self.assertTrue(callable(gui_app.clean_game_mods_folder))

        with tempfile.TemporaryDirectory() as tmp_env:
            env_root = Path(tmp_env)
            tmp_data = env_root / "appdata"
            tmp_data.mkdir(parents=True)
            tmp_settings = tmp_data / "settings.json"
            tmp_mods = env_root / "Zomboid" / "mods"
            tmp_mods.mkdir(parents=True)
            tmp_vault = env_root / "vault"

            with (
                mock.patch.object(gui_app, "DATA_DIR", tmp_data),
                mock.patch.object(gui_app, "SETTINGS_PATH", tmp_settings),
            ):
                win = gui_app.MainWindow()
                try:
                    qapp.processEvents()
                    self.assertEqual(win.watermark_label.text(), "Owned by Off-Script Studios")
                    self.assertEqual(gui_app.BUY_ME_A_COFFEE_URL, "https://buymeacoffee.com/zaylaaurorq")
                    self.assertEqual(gui_app.GITHUB_URL, "https://github.com/zaylaaurora-byte/WorkshopSync")
                    self.assertIn("WorkshopSync", win.windowTitle())
                    self.assertEqual(gui_app.LAYOUT_OPTIONS[0][0], "game_native")
                    self.assertIsInstance(win.speed_chart, gui_app.SpeedAreaChart)
                    self.assertIsInstance(win.batch_chart, gui_app.BatchPillBarChart)
                    self.assertGreaterEqual(win.preset_combo.count(), 15)
                    self.assertEqual(win.mods_table.columnCount(), 7)
                    self.assertEqual(win.packs_btn.text(), "Packs ▾")
                    self.assertEqual(win.tools_btn.text(), "Tools ▾")
                    self.assertEqual(win.select_menu_btn.text(), "Select ▾")
                    self.assertEqual(win.parallel_spin.value(), 2)
                    self.assertEqual(win.parallel_pill_btn.text(), "2x Parallel")
                    self.assertTrue(win.wizard_chk.isChecked())
                    self.assertEqual(win.add_mods_btn.text(), "+ Add Mods")
                    self.assertEqual(win.customize_share_btn.text(), "Customize && Share")

                    # v1.3.0 Vault & Clean Switch widgets
                    self.assertEqual(win.nav_vault_btn.toolTip(), "Vault & Profiles")
                    self.assertTrue(win.clean_switch_chk.isChecked())
                    self.assertEqual(win.clean_switch_chk.text(), "Clean Switch")
                    self.assertEqual(win.vault_switch_btn.text(), "⚡ Clean Switch && Install")
                    self.assertEqual(win.vault_collections_table.columnCount(), 5)
                    self.assertIsNotNone(win.vault_copy_pz_btn)
                    self.assertIsNotNone(win.vault_save_pz_btn)
                    self.assertIsNotNone(win.vault_pin_mods_btn)
                    self.assertIsNotNone(win.vault_restore_backup_btn)
                    self.assertIsNotNone(win.vault_load_dash_btn)
                    self.assertIsNotNone(win.vault_delete_prof_btn)
                    self.assertIsNotNone(win.vault_import_btn)
                    self.assertIsNotNone(win.vault_prune_btn)
                    self.assertIsNotNone(win.vault_dir_edit)

                    win._loading_settings = True
                    win.dest_edit.setText(str(tmp_mods))
                    win.vault_dir_edit.setText(str(tmp_vault))
                    win._loading_settings = False

                    sample_res = CollectionResult(
                        "3725160942",
                        "B42 STABLE - Essential Mods",
                        "108600",
                        True,
                        [
                            WorkshopItem("3396446795", "Moodle Framework", "108600", 180592, 100),
                            WorkshopItem("2169435993", "Mod Options", "108600", 52400, 200),
                        ],
                    )
                    register_collection_profile(tmp_vault, sample_res)
                    win._switch_page(2)
                    qapp.processEvents()
                    self.assertEqual(win.pages.currentIndex(), 2)
                    self.assertTrue(win.nav_vault_btn.isChecked())
                    self.assertEqual(win.vault_collections_table.rowCount(), 1)
                    self.assertIn("1 profile", win.vault_lib_count_label.text())
                    self.assertIn("Vault Storage:", win.vault_stats_label.text())
                    win._switch_page(0)

                    win._populate_table(sample_res)
                    self.assertIn("B42 STABLE - Essential Mods", win.active_collection_label.text())

                    # Test append deduplication, reorder, and remove
                    win._on_append_succeeded(
                        CollectionResult(
                            "custom",
                            "Extra",
                            "108600",
                            True,
                            [
                                WorkshopItem("2169435993", "Mod Options", "108600", 52400, 200),
                                WorkshopItem("2950902979", "True Music", "108600", 88000, 300),
                            ],
                        )
                    )
                    self.assertEqual([i.item_id for i in win._current_result.items], ["3396446795", "2169435993", "2950902979"])
                    win._move_item_in_pack("2950902979", -1)
                    self.assertEqual([i.item_id for i in win._current_result.items], ["3396446795", "2950902979", "2169435993"])
                    win._remove_item_from_pack("2169435993")
                    self.assertEqual([i.item_id for i in win._current_result.items], ["3396446795", "2950902979"])
                    self.assertEqual(win._row_by_id["2950902979"], 1)

                    cs_dlg = gui_app.CleanSwitchConfirmDialog(
                        win,
                        "Pack B",
                        tmp_mods,
                        {
                            "remove_paths": [tmp_mods / "OldMod"],
                            "backup_paths": [tmp_mods / "ManualMod"],
                            "kept_names": ["PinnedMod"],
                            "vault_cached_ids": ["3396446795"],
                            "download_ids": ["2950902979"],
                        },
                        total_items=2,
                    )
                    self.assertEqual(cs_dlg.remove_count_lbl.text(), "1")
                    self.assertEqual(cs_dlg.backup_count_lbl.text(), "1")
                    self.assertEqual(cs_dlg.vault_count_lbl.text(), "1")
                    self.assertEqual(cs_dlg.download_count_lbl.text(), "1")
                    self.assertEqual(cs_dlg.confirm_btn.text(), "⚡ Confirm Clean Switch && Install")
                    self.assertTrue(cs_dlg.backup_untracked())
                    cs_dlg.close()

                    pin_dlg = gui_app.PinManualModsDialog(win, tmp_mods, app_id="108600")
                    pin_dlg.close()
                    rst_dlg = gui_app.RestoreBackupDialog(win, tmp_vault, tmp_mods, app_id="108600")
                    rst_dlg.close()
                    imp_dlg = gui_app.ImportToVaultDialog(win, {}, initial_source=tmp_mods, initial_app_id="108600")
                    imp_dlg.close()

                    pack_dir = env_root / "packs"
                    pack = CustomModpack(
                        pack_id="smoke-pack",
                        title="Smoke Custom Pack",
                        app_id="108600",
                        items=list(win._current_result.items),
                    )
                    pack_dlg = gui_app.CustomizePackDialog(win, pack_dir, pack)
                    self.assertTrue(pack_dlg.code_preview.text().startswith("WSYNC1:"))
                    pack_dlg._on_save_clicked()
                    self.assertTrue(pack_dlg.did_save)
                    self.assertEqual(len(load_saved_packs(pack_dir)), 1)
                    pack_dlg.close()

                    sync_res = CollectionResult(
                        "3725160942",
                        "B42 STABLE - Essential Mods",
                        "108600",
                        True,
                        [WorkshopItem("3396446795", "Moodle Framework", "108600", 180592, 100)],
                    )
                    dlg = gui_app.SyncCheckDialog(
                        win,
                        sync_res,
                        {"3396446795": ("missing", [])},
                        {"3396446795": "Timeout"},
                        "SYNC-123456",
                    )
                    self.assertEqual(len(dlg.fix_items), 1)
                    self.assertIn("SYNC-123456", dlg.sync_code_pill.text())
                    dlg.close()

                    fix_dlg = gui_app.InstallToGameDialog(
                        win, {}, initial_source=tmp_mods, initial_app_id="108600"
                    )
                    self.assertIn("Project Zomboid", fix_dlg.game_combo.currentText())
                    fix_dlg.close()

                    (tmp_mods / "OldSampleMod").mkdir(parents=True, exist_ok=True)
                    (tmp_mods / "OldSampleMod" / "mod.info").write_text("name=Old Sample\n", encoding="utf-8")
                    wiz = gui_app.InstallWizardDialog(
                        win,
                        sample_res,
                        tmp_mods,
                        local_status_map={},
                        vault_status_map={"3396446795": ("cached", tmp_vault)},
                        clean_switch_default=True,
                        parallel_workers=2,
                    )
                    self.assertEqual(wiz.old_mods_table.rowCount(), 1)
                    self.assertEqual(wiz.new_mods_table.rowCount(), 2)
                    wiz._go_step(2)
                    self.assertEqual(wiz.sum_speed_lbl.text(), "2x Parallel")
                    wiz.close()

                    self.assertEqual(win.version_btn.text(), "v2.0.1")
                    self.assertEqual(win.version_btn.text(), f"v{APP_VERSION}")
                    self.assertTrue(win.update_pill_btn.isHidden())
                    self.assertEqual(win.check_update_btn.text(), "Check for Updates")

                    up_info = UpdateInfo(
                        current_version=APP_VERSION,
                        latest_version="9.9.9",
                        is_available=True,
                        release_name="WorkshopSync v9.9.9",
                        release_notes="New release notes",
                        html_url="https://github.com/zaylaaurora-byte/WorkshopSync/releases/tag/v9.9.9",
                        asset_name="WorkshopSync.exe",
                        asset_url="https://example.com/WorkshopSync.exe",
                        asset_size=1024,
                    )
                    up_dlg = gui_app.UpdateDialog(win, up_info)
                    self.assertIn("9.9.9", up_dlg.windowTitle())
                    self.assertIn("New release notes", up_dlg.notes_edit.toPlainText())
                    up_dlg.close()
                finally:
                    win.close()


class _FakeHTTPResp:
    def __init__(self, payload: bytes, headers: dict[str, str] | None = None) -> None:
        self._bio = io.BytesIO(payload)
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._bio.read(n)

    def __enter__(self) -> "_FakeHTTPResp":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class TestUpdater(unittest.TestCase):
    def test_version_parsing_and_comparison(self) -> None:
        self.assertEqual(parse_version("v1.2.0"), (1, 2, 0))
        self.assertEqual(parse_version("1.3.2-beta"), (1, 3, 2))
        self.assertTrue(is_newer_version("v1.3.0", "1.2.0"))
        self.assertFalse(is_newer_version("1.2.0", "1.2.0"))
        self.assertFalse(is_newer_version("v1.1.9", "1.2.0"))

    def test_check_for_update_mocked(self) -> None:
        release_json = {
            "tag_name": "v2.0.0",
            "name": "WorkshopSync v2.0.0",
            "body": "Faster updates",
            "html_url": "https://github.com/zaylaaurora-byte/WorkshopSync/releases/tag/v2.0.0",
            "assets": [
                {
                    "name": "WorkshopSync-Windows.zip",
                    "browser_download_url": "https://example.com/WorkshopSync-Windows.zip",
                    "size": 500,
                },
                {
                    "name": "WorkshopSync.exe",
                    "browser_download_url": "https://example.com/WorkshopSync.exe",
                    "size": 1234,
                },
            ],
        }
        raw = json.dumps(release_json).encode("utf-8")
        with mock.patch("updater.urllib.request.urlopen", return_value=_FakeHTTPResp(raw)):
            info = check_for_update(current_version="1.2.0")
        self.assertTrue(info.is_available)
        self.assertEqual(info.latest_version, "2.0.0")
        self.assertEqual(info.asset_name, "WorkshopSync.exe")
        self.assertEqual(info.asset_size, 1234)

        picked = _pick_release_asset(
            [
                {"name": "WorkshopSync-Setup.exe", "browser_download_url": "https://example.com/Setup.exe", "size": 9000},
                {"name": "WorkshopSync.exe", "browser_download_url": "https://example.com/WorkshopSync.exe", "size": 1234},
            ]
        )
        self.assertEqual(picked[0], "WorkshopSync.exe")

        same_raw = json.dumps({**release_json, "tag_name": "v1.2.0"}).encode("utf-8")
        with mock.patch("updater.urllib.request.urlopen", return_value=_FakeHTTPResp(same_raw)):
            same_info = check_for_update(current_version="1.2.0")
        self.assertFalse(same_info.is_available)

    def test_download_update_asset_validates_mz_and_creates_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid_bytes = b"MZ" + b"\x00" * 100
            info = UpdateInfo(
                current_version="1.2.0",
                latest_version="1.3.0",
                is_available=True,
                release_name="v1.3.0",
                release_notes="",
                html_url="https://example.com",
                asset_name="WorkshopSync.exe",
                asset_url="https://example.com/WorkshopSync.exe",
                asset_size=len(valid_bytes),
            )
            with mock.patch(
                "updater.urllib.request.urlopen",
                return_value=_FakeHTTPResp(valid_bytes),
            ):
                downloaded = download_update_asset(info, root / "dl")
            self.assertTrue(downloaded.is_file())
            self.assertEqual(downloaded.read_bytes(), valid_bytes)

            bad_info = UpdateInfo(**{**info.__dict__, "asset_size": 10})
            with mock.patch(
                "updater.urllib.request.urlopen",
                return_value=_FakeHTTPResp(b"NOT_AN_EXE"),
            ):
                with self.assertRaises(RuntimeError):
                    download_update_asset(bad_info, root / "bad_dl")

            script = create_windows_updater_script(
                new_exe=downloaded,
                target_exe=root / "Program Files" / "WorkshopSync.exe",
                script_dir=root / "upd",
            )
            text = script.read_text(encoding="utf-8")
            self.assertIn('move /y "%SRC%" "%DST%"', text)
            self.assertIn('start "" "%DST%"', text)
            self.assertIn("Program Files", text)


if __name__ == "__main__":
    unittest.main()
