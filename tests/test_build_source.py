import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_source as source  # noqa: E402


def game(url: str, tokens: list[str]) -> dict:
    return {
        "url": url,
        "title": "Test Game [1.0]",
        "fileSize": "1 GB",
        "uploadDate": None,
        "candidates": [
            {
                "token": token,
                "host": "fileknot",
                "platform": "windows",
                "score": 0,
                "label": "Fileknot",
                "version": "1.0",
            }
            for token in tokens
        ],
    }


class BuildSourceTests(unittest.TestCase):
    def test_fileknot_page_and_cdn_urls_are_distinguished(self):
        page = "https://fileknot.io/abc/file.zip"
        cdn = (
            "https://fs2.fileknot.io/token/download/free/abc/file.zip"
            "?download_token=deadbeef"
        )
        self.assertEqual(source.fileknot_page_url(cdn), page)
        self.assertFalse(source.is_usable_uri(page))
        self.assertTrue(source.is_usable_uri(cdn))
        self.assertFalse(
            source.is_usable_uri(
                "https://transfaze.com/abc/PASEC_v2.3.1.zip.html"
            )
        )
        self.assertFalse(
            source.is_usable_uri("https://1fichier.com/?abc")
        )

    def test_build_entries_skips_unresolved_fileknot_pages(self):
        entry_game = game(
            "https://lewdzone.com/game/test",
            ["page-token", "cdn-token"],
        )
        cache = {
            "page-token": "https://fileknot.io/abc/file.zip",
            "cdn-token": (
                "https://fs2.fileknot.io/token/download/free/abc/file.zip"
                "?download_token=deadbeef"
            ),
        }
        entries = source.build_entries([entry_game], cache, all_platforms=False)
        self.assertEqual(len(entries), 1)
        self.assertTrue(source.is_usable_uri(entries[0]["uris"][0]))
        self.assertIn("download_token", entries[0]["uris"][0])

    def test_resolve_tokens_saves_cache_after_short_run(self):
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "tokens.json"
            cache: dict[str, str] = {}
            with (
                patch.object(
                    source,
                    "start_token",
                    return_value={"ok": True, "ticket": "ticket", "wait": 0},
                ),
                patch.object(
                    source,
                    "reveal_token",
                    return_value={
                        "ok": True,
                        "url": "https://pixeldrain.com/u/abc123",
                    },
                ),
                patch.object(source.time, "sleep", return_value=None),
            ):
                source.resolve_tokens(["token"], cache, cache_path, batch_size=30)

            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["tokens"], cache)
            self.assertEqual(
                cache["token"], "https://pixeldrain.com/u/abc123"
            )

    def test_resolve_tokens_retries_unusable_cached_fileknot_page(self):
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "tokens.json"
            cache = {"token": "https://fileknot.io/abc/file.zip"}
            with (
                patch.object(
                    source,
                    "start_token",
                    return_value={"ok": True, "ticket": "ticket", "wait": 0},
                ),
                patch.object(
                    source,
                    "reveal_token",
                    return_value={
                        "ok": True,
                        "url": (
                            "https://fs2.fileknot.io/token/download/free/abc/"
                            "file.zip?download_token=deadbeef"
                        ),
                    },
                ),
                patch.object(source.time, "sleep", return_value=None),
            ):
                source.resolve_tokens(["token"], cache, cache_path, batch_size=30)

            self.assertTrue(source.is_usable_uri(cache["token"]))

    def test_incremental_keeps_old_entry_when_changed_page_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "source.json"
            state_path = Path(directory) / "state.json"
            old_entry = {
                "title": "Test Game [1.0]",
                "fileSize": "1 GB",
                "uploadDate": None,
                "uris": ["https://pixeldrain.com/u/old"],
                "repackLinkSource": "https://lewdzone.com/game/test",
            }
            output.write_text(
                json.dumps({"name": "Lewdzone", "downloads": [old_entry]}),
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {
                        "games": {
                            "https://lewdzone.com/game/test": "2026-01-01"
                        }
                    }
                ),
                encoding="utf-8",
            )
            args = argparse.Namespace(
                output=output,
                state=state_path,
                dry_run=False,
                max_changed=0,
                workers=1,
                page_delay=0.0,
                allow_small=True,
            )
            game_urls = [
                ("https://lewdzone.com/game/test", "2026-01-02T00:00:00Z")
            ]
            with (
                patch.object(source, "parse_games", return_value=[]),
                patch.object(source, "build_from_games", return_value=[]),
                patch.object(
                    source, "refresh_fileknot_entries", side_effect=lambda value: value
                ),
            ):
                result = source.run_incremental(game_urls, args)

            self.assertEqual(result, 0)
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["downloads"], [old_entry])

    def test_partial_full_run_preserves_entries_outside_slice(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "source.json"
            old_entry = {
                "title": "Outside Slice",
                "fileSize": "1 GB",
                "uploadDate": None,
                "uris": ["https://pixeldrain.com/u/outside"],
                "repackLinkSource": "https://lewdzone.com/game/outside",
            }
            output.write_text(
                json.dumps({"name": "Lewdzone", "downloads": [old_entry]}),
                encoding="utf-8",
            )
            args = argparse.Namespace(
                check=False,
                incremental=False,
                sitemaps=1,
                limit=None,
                output=output,
                state=Path(directory) / "state.json",
                prune_cache=True,
                dry_run=False,
                allow_small=True,
                workers=1,
                page_delay=0.0,
                cache=Path(directory) / "cache.json",
                link_cache=Path(directory) / "links.json",
                resolve_batch=1,
                all_platforms=False,
                keep_all_hosters=False,
                verify_links=False,
            )
            written: list[list[dict]] = []
            with (
                patch.object(source, "parse_args", return_value=args),
                patch.object(
                    source,
                    "discover_game_urls",
                    return_value=[("https://lewdzone.com/game/inside", None)],
                ),
                patch.object(source, "parse_games", return_value=[]),
                patch.object(source, "build_from_games", return_value=[]),
                patch.object(
                    source, "refresh_fileknot_entries", side_effect=lambda value: value
                ),
                patch.object(
                    source,
                    "write_source",
                    side_effect=lambda entries, _args: written.append(entries) or 0,
                ),
                patch.object(source, "save_lastmods") as save_state,
                patch.object(source, "prune_caches") as prune,
            ):
                result = source.main()

            self.assertEqual(result, 0)
            self.assertEqual(written, [[old_entry]])
            save_state.assert_not_called()
            prune.assert_not_called()


if __name__ == "__main__":
    unittest.main()
