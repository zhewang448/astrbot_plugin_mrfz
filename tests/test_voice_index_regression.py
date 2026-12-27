"""Offline voice index tests with real directory scans and synthetic WAV files."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_voice_safety import REPO, VM, write_wav


class VoiceIndexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mrfz-index-")
        self.addCleanup(temp.cleanup)
        self.mgr = VM(Path(temp.name), REPO)
        self.root = self.mgr.voices_dir
        self.one, self.two, self.three = list(VM.VOICE_RESOURCE_IDS)[:3]

    def test_sparse_scan_skips_absent_languages_and_legacy_directories(self):
        base = self.root / "Operator"
        skin = base / "skin" / "Winter"
        write_wav(base / "jp" / f"{self.one}.wav")
        write_wav(skin / "fr" / f"{self.two}.wav")
        write_wav(base / "skin" / "cn" / f"{self.one}.wav")
        write_wav(base / "unknown" / f"{self.one}.wav")
        write_wav(skin / "fr" / f"{self.three}.wav").write_bytes(b"broken")
        with patch.object(
            self.mgr, "_scan_language_dir", wraps=self.mgr._scan_language_dir
        ) as scan:
            self.mgr.scan_voice_files()
        self.assertEqual(self.mgr.voice_index["Operator"], ["jp"])
        self.assertEqual(self.mgr.voice_files["Operator皮肤"], {"fr": [self.two]})
        self.assertEqual(scan.call_count, 2)
        self.assertCountEqual(
            [call.args[0] for call in scan.call_args_list], [base / "jp", skin / "fr"]
        )

    def test_language_folder_case_follows_filesystem(self):
        base = self.root / "Operator"
        write_wav(base / "CN" / f"{self.one}.wav")
        self.mgr.scan_voice_files()
        expected = [self.one] if (base / "cn").is_dir() else []
        self.assertEqual(self.mgr.get_available_voices("Operator", "cn"), expected)

    def test_trimmed_skin_selector_keeps_original_directory(self):
        folder = self.root / "Operator" / "skin" / " Winter"
        target = write_wav(folder / "cn" / f"{self.one}.wav")
        self.mgr.scan_voice_files()
        ref = "Operator皮肤[Winter]"
        self.assertEqual(self.mgr.get_skin_name_matches("Winter"), [ref])
        self.assertEqual(self.mgr.get_voice_path(ref, self.one, "cn"), target)

    def test_missing_voice_root_clears_reverse_lookups(self):
        mgr = self.mgr
        write_wav(self.root / "Alpha" / "skin" / "Winter" / "cn" / f"{self.one}.wav")
        mgr.scan_voice_files()
        self.assertEqual(mgr.get_skin_name_matches("Winter"), ["Alpha皮肤[Winter]"])
        with patch.object(mgr, "voices_dir", self.root / "missing"):
            mgr.scan_voice_files()
            self.assertEqual(mgr.resolve_character_reference("Winter"), (None, []))
            self.assertEqual(mgr.get_skin_options("Alpha"), [])
            self.assertEqual(mgr._match_skin_packages("Alpha", "Winter"), {})

    def test_skin_fallback_stays_in_language_and_revalidates_on_playback(self):
        base = self.root / "Operator"
        skin = base / "skin" / "Winter"
        fallback = write_wav(base / "cn" / f"{self.one}.wav")
        write_wav(base / "cn" / f"{self.two}.wav")
        write_wav(base / "jp" / f"{self.three}.wav")
        own = write_wav(skin / "cn" / f"{self.one}.wav")
        write_wav(skin / "fr" / f"{self.three}.wav")
        self.mgr.scan_voice_files()
        ref = "Operator皮肤[Winter]"
        self.assertEqual(self.mgr.voice_index[ref], ["cn", "fr"])
        self.assertEqual(self.mgr.get_available_voices(ref, "CN"), [self.one, self.two])
        self.assertIsNone(self.mgr.get_voice_path(ref, self.three, "jp"))
        self.assertEqual(self.mgr.choose_language(ref, "3,2,10", self.three), "fr")
        self.assertEqual(self.mgr.get_voice_path(ref, self.one, "cn"), own)
        own.write_bytes(b"damaged")
        self.assertEqual(self.mgr.get_voice_path(ref, self.one, "cn"), fallback)
        fallback.unlink()
        self.assertEqual(self.mgr.choose_language(ref, ["cn"], self.one), "nodownload")

    def test_duplicate_names_partial_rescan_and_reload(self):
        mgr = self.mgr
        mgr.skin_metadata["Alpha"] = {
            key: {"name": "Winter", "directory": folder, "voice_keys": {}}
            for key, folder in (("id_a", "First"), ("id_b", "Second"))
        }
        folder = self.root / "Alpha" / "skin"
        first = write_wav(folder / "First" / "cn" / f"{self.one}.wav")
        second = write_wav(folder / "Second" / "jp" / f"{self.two}.wav")
        write_wav(self.root / "Beta" / "skin" / "Winter" / "fr" / f"{self.one}.wav")
        mgr.scan_voice_files()
        a, b = "Alpha皮肤[Winter · id_a]", "Alpha皮肤[Winter · id_b]"
        other = "Beta皮肤[Winter]"
        self.assertEqual(
            mgr.resolve_character_reference("Winter"), (None, [a, b, other])
        )
        for query in ("Alpha皮肤", "Alpha皮肤[Winter]", "Alpha皮肤[Missing]"):
            self.assertEqual(mgr.resolve_character_reference(query), (None, [a, b]))
        for query in ("First", "id_a", "Alpha皮肤[First]", "Alpha皮肤[id_a]", a):
            self.assertEqual(mgr.resolve_character_reference(query), (a, []))
        self.assertEqual(mgr.get_voice_path(b, self.two, "jp"), second)
        self.assertIsNone(mgr.get_voice_path("Alpha皮肤[Winter]", self.one, "cn"))

        second.unlink()
        mgr.scan_voice_files("Alpha")
        single = "Alpha皮肤[Winter]"
        self.assertEqual(mgr.get_skin_name_matches("Winter"), [single, other])
        self.assertEqual(mgr.resolve_character_reference("Alpha皮肤"), (single, []))
        self.assertEqual(mgr.get_voice_path(single, self.one, "cn"), first)
        self.assertEqual(mgr.get_skin_name_matches("id_b"), [])
        self.assertNotIn(a, mgr.voice_index)
        self.assertNotIn(b, mgr.voice_files)
        payload = json.loads((mgr.data_dir / "voice_index.json").read_text("utf-8"))
        self.assertEqual(payload["skins"], mgr.skin_voice_index)
        self.assertEqual(payload["voice_files"], mgr.voice_files)
        restored = VM(mgr.data_dir, REPO)
        restored.scan_voice_files()
        self.assertEqual(restored.resolve_character_reference("id_a"), (single, []))
        first.unlink()
        restored.scan_voice_files("Alpha")
        self.assertEqual(restored.resolve_character_reference("Winter"), (other, []))
        self.assertEqual(restored.get_skin_options("Alpha"), [])

    def test_alias_precedence_casefold_collisions_and_failed_save(self):
        mgr = self.mgr
        write_wav(self.root / "Alpha" / "skin" / "Winter" / "cn" / f"{self.one}.wav")
        mgr.scan_voice_files()
        ref = "Alpha皮肤[Winter]"
        self.assertEqual(mgr.resolve_character_reference("Winter"), (ref, []))
        self.assertTrue(mgr.add_operator_alias("Winter", "Alpha")[0])
        self.assertTrue(mgr.add_operator_alias("WINTER", "Beta")[0])
        self.assertEqual(mgr.resolve_character_reference("Winter"), ("Alpha", []))
        self.assertEqual(mgr.resolve_operator_alias("WINTER"), "Beta")
        self.assertEqual(mgr.resolve_operator_alias("winter"), "Alpha")
        self.assertEqual(mgr.resolve_character_reference("winter皮肤"), (ref, []))
        with patch.object(mgr, "_save_operator_aliases", return_value=False):
            self.assertFalse(mgr.add_operator_alias("Winter", "Other")[0])
            self.assertFalse(mgr.remove_operator_alias("Winter")[0])
        self.assertTrue(mgr.add_operator_alias("Another", "Other")[0])
        self.assertEqual(mgr.resolve_operator_alias("winter"), "Alpha")
        self.assertTrue(mgr.remove_operator_alias("Winter")[0])
        self.assertEqual(mgr.resolve_operator_alias("winter"), "Beta")
        self.assertTrue(mgr.remove_operator_alias("WINTER")[0])
        self.assertEqual(mgr.resolve_character_reference("Winter"), (ref, []))

    def test_lookups_reuse_scan_results_and_return_independent_containers(self):
        mgr = self.mgr
        for index in range(8):
            skin = self.root / "Operator" / "skin" / f"Outfit{index}"
            write_wav(skin / "cn" / f"{self.one}.wav")
        mgr.scan_voice_files()
        ref = "Operator皮肤[Outfit3]"
        key = mgr._local_skin_resource_id("Operator", "Outfit3")
        with patch.object(mgr, "skin_metadata", wraps=mgr.skin_metadata) as metadata:
            mgr.get_skin_options("Operator").clear()
            mgr.get_skin_name_matches("Outfit3").clear()
            mgr._match_skin_packages("Operator", "Outfit3").clear()
            self.assertEqual(len(mgr.get_skin_options("Operator")), 8)
            self.assertEqual(mgr.get_skin_name_matches("Outfit3"), [ref])
            self.assertEqual(mgr.get_skin_name_matches("Absent"), [])
            self.assertEqual(mgr.resolve_character_reference(ref), (ref, []))
            self.assertEqual(
                mgr._match_skin_packages("Operator", "Outfit3"), {key: ref}
            )
            self.assertEqual(metadata.get.call_count, 0)
