"""Run python -B tests/bench_voice_lookup.py to compare offline work and output."""

import asyncio
import hashlib
import json
import os
import tempfile
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_voice_safety import REPO, VM, page as web, write_wav


async def measure_archive_walks(manager, counts):
    """Count directory-open attempts within the voice tree, including misses."""
    pm = web.VoicePageManager(
        context=Mock(),
        voice_mgr=manager,
        custom_mappings={},
        save_custom_commands=Mock(),
        scan_callback=AsyncMock(),
        valid_trigger=Mock(),
        default_download_langs=["cn"],
        default_download_skin=True,
        config_store=Mock(),
        apply_config=Mock(),
    )
    try:
        with (
            patch.object(web, "request", SimpleNamespace(query={})),
            patch.object(os, "scandir", wraps=os.scandir) as scans,
        ):
            for state in ("cold", "warm"):
                scans.reset_mock()
                summary, listing = await asyncio.gather(pm.overview(), pm.archives())
                assert listing["total"] == summary["storage"]["wavFiles"] == 120
                assert (
                    sum(x["bytes"] for x in listing["items"])
                    == summary["storage"]["bytes"]
                )
                counts[f"archive_scandir_{state}"] = sum(
                    Path(call.args[0]).is_relative_to(manager.voices_dir)
                    for call in scans.call_args_list
                )
    finally:
        await pm.terminate()


def measure(root):
    mgr = VM(root, REPO)
    title = mgr.VOICE_DESCRIPTIONS[0]
    items = []
    for i in range(40):
        base = mgr.voices_dir / f"Op{i:02d}"
        write_wav(base / "cn" / f"{title}.wav")
        mgr._store_voice_texts(base.name, {"": {title: {"cn": "line"}}})
        for j in range(2):
            write_wav(base / "skin" / f"Outfit{j}" / "fr" / f"{title}.wav")
        items.append(
            {"character": base.name, "voice": title, "language": "auto", "weight": 1}
        )

    def count(method):
        return patch.object(mgr, method, wraps=getattr(mgr, method))

    counts = {}
    with count("_scan_language_dir") as scan:
        mgr.scan_voice_files()
        counts["language_scans"] = scan.call_count
    with patch.object(mgr, "_is_valid_png_file", return_value=True) as verify:
        asyncio.run(mgr.ensure_assets())
        counts["avatar_checks"] = verify.call_count
    with count("skin_metadata") as metadata:
        assert len(mgr.get_skin_name_matches("Outfit1")) == 40
        assert not mgr.get_skin_name_matches("absent")
        counts["skin_metadata_gets"] = metadata.get.call_count
    with count("_parse_character_reference") as parse:
        hit = mgr.library.search("", "Op39", "cn", title, 0, 1)
        assert hit["total"] == 1 and hit["items"][0]["text"] == "line"
        counts["exact_search_parses"] = parse.call_count
    with count("_read_json_file") as read:
        page = mgr.library.search(offset=3, limit=3)
        assert page["total"] == 120 and len(page["items"]) == 3
        counts["page_json_reads"] = read.call_count
    with count("get_voice_path") as check:
        pool = {"items": items, "trigger": "go", "mode": "cycle"}
        selected = mgr.library.select(pool, "s", ["cn"])
        assert selected["character"] == "Op00"
        counts["pool_path_checks"] = check.call_count
    with count("_read_json_file") as read:
        for offset in (0, 10):
            read.reset_mock()
            hits = mgr.library.search("line", offset=offset, limit=10)
            assert hits["total"] == 40 and len(hits["items"]) == 10
            counts[f"keyword_reads_offset_{offset}"] = read.call_count
        mgr._store_voice_texts("Op01", {"": {title: {"cn": "changed"}}})
        read.reset_mock()
        assert mgr.library.search("line")["total"] == 39
        counts["keyword_reads_after_one_edit"] = read.call_count
        mgr._store_voice_texts("Op01", {"": {title: {"cn": "line"}}})
    asyncio.run(measure_archive_walks(mgr, counts))
    with patch.object(Path, "glob", autospec=True, side_effect=Path.glob) as glob:
        for item in items[:12]:
            path = mgr.get_voice_path(item["character"], title, "cn")
            assert mgr.library.normalize(path) != path
        counts["normalized_globs_12_cold"] = sum(
            call.args[0] == root / "normalized" for call in glob.call_args_list
        )

    cases = product(
        ("", "line", "Op02", "Outfit"),
        ("", "Op10", "Op11皮肤[Outfit1]", "unknown"),
        ("", "jp", "fr"),
        (0, 3, 123),
    )
    results = [
        mgr.library.search(q, ref, lang, "", offset, 4)
        for q, ref, lang, offset in cases
    ]
    return {
        "calls": counts,
        "index_sha256": hashlib.sha256(
            (root / "voice_index.json").read_bytes()
        ).hexdigest(),
        "queries": len(results),
        "queries_sha256": hashlib.sha256(
            json.dumps(results, ensure_ascii=False).encode()
        ).hexdigest(),
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mrfz-bench-") as directory:
        print(json.dumps(measure(Path(directory)), indent=2))
