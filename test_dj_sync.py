import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dj_sync


class DjSyncTests(unittest.TestCase):
    def test_load_dotenv_ignores_comments_and_strips_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                '# comment\nDJ_INBOX_STORAGE=gist\nGITHUB_GIST_ID="abc123"\nEMPTY=\n',
                encoding="utf-8",
            )
            parsed = dj_sync.load_dotenv(env_file)
            self.assertEqual(parsed["DJ_INBOX_STORAGE"], "gist")
            self.assertEqual(parsed["GITHUB_GIST_ID"], "abc123")
            self.assertEqual(parsed["EMPTY"], "")

    def test_icloud_store_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = dj_sync.ICloudStore(str(Path(tmp) / "sub" / "dj-inbox.json"))
            self.assertEqual(store.load(), [])
            sample = [{"id": "1", "title": "Move", "status": "pending"}]
            store.save(sample)
            self.assertEqual(store.load(), sample)

    def test_parse_odesli_response_extracts_urls_and_metadata(self) -> None:
        payload = {
            "entityUniqueId": "SPOTIFY_SONG::1",
            "entitiesByUniqueId": {
                "SPOTIFY_SONG::1": {"artistName": "Adam Port", "title": "Move"}
            },
            "linksByPlatform": {
                "appleMusic": {"url": "https://music.apple.com/us/album/move/123"},
                "beatport": {"url": "https://www.beatport.com/track/move/456"},
            },
        }
        out = dj_sync.parse_odesli_response(payload)
        self.assertEqual(out["artist"], "Adam Port")
        self.assertEqual(out["title"], "Move")
        self.assertEqual(out["appleMusicUrl"], "https://music.apple.com/us/album/move/123")
        self.assertEqual(out["beatportUrl"], "https://www.beatport.com/track/move/456")

    def test_enrich_item_populates_missing_fields_from_resolver(self) -> None:
        item = {
            "id": "t1",
            "sourceUrl": "https://open.spotify.com/track/xyz",
            "artist": "",
            "title": "",
            "resolved": {"appleMusicUrl": None, "beatportUrl": None},
            "tags": {"rating": 3, "vibe": ["Heavy"]},
            "status": "pending",
        }
        fake = {
            "appleMusicUrl": "https://music.apple.com/in/album/like/99",
            "beatportUrl": None,
            "artist": "Mau P",
            "title": "Like I Like It",
        }
        with mock.patch.object(dj_sync, "resolve_track_metadata", return_value=fake):
            changed = dj_sync.enrich_item(item, fetch_remote=True)
        self.assertTrue(changed)
        self.assertEqual(item["artist"], "Mau P")
        self.assertEqual(item["title"], "Like I Like It")
        self.assertEqual(item["resolved"]["appleMusicUrl"], "https://music.apple.com/in/album/like/99")

    def test_parse_apple_music_url_extracts_track_id_and_country(self) -> None:
        tid, cc = dj_sync.parse_apple_music_url(
            "https://music.apple.com/in/album/replace-it/6828876584?i=6828876923"
        )
        self.assertEqual(tid, "6828876923")
        self.assertEqual(cc, "in")
        tid2, cc2 = dj_sync.parse_apple_music_url("https://music.apple.com/us/song/test/123456")
        self.assertEqual(tid2, "123456")
        self.assertEqual(cc2, "us")

    def test_mark_items_synced_filters_by_id_or_all(self) -> None:
        items = [
            {"id": "a", "status": "pending", "syncedAt": None},
            {"id": "b", "status": "pending", "syncedAt": None},
            {"id": "c", "status": "synced", "syncedAt": "2026-01-01T00:00:00Z"},
        ]
        count = dj_sync.mark_items_synced(items, {"a"})
        self.assertEqual(count, 1)
        self.assertEqual(items[0]["status"], "synced")
        self.assertIsNotNone(items[0]["syncedAt"])
        self.assertEqual(items[1]["status"], "pending")

        count_all = dj_sync.mark_items_synced(items, None)
        self.assertEqual(count_all, 1)
        self.assertEqual(items[1]["status"], "synced")

    def test_render_checklist_includes_tags_and_links(self) -> None:
        items = [
            {
                "id": "x1",
                "artist": "Panjabi MC",
                "title": "Mundian To Bach Ke",
                "resolved": {"appleMusicUrl": "https://music.apple.com/item/1", "beatportUrl": None},
                "tags": {
                    "rating": 4,
                    "vibe": ["Heavy"],
                    "situation": ["Mid Night"],
                    "components": ["Vocal"],
                    "extraPhase": ["Building"],
                    "manualPlaylists": ["Bolly Techno"],
                },
                "notes": "Peak drop",
                "status": "pending",
            }
        ]
        md = dj_sync.render_checklist(items)
        self.assertIn("Panjabi MC — Mundian To Bach Ke", md)
        self.assertIn("4★", md)
        self.assertIn("Playlist: Bolly Techno", md)
        self.assertIn("https://music.apple.com/item/1", md)
        self.assertIn("Peak drop", md)

    def test_gist_store_load_and_save_payload(self) -> None:
        store = dj_sync.GistStore("gist999", "tok_secret")
        fake_get = mock.MagicMock()
        fake_get.__enter__.return_value.read.return_value = json.dumps(
            {"files": {"dj-inbox.json": {"content": '[{"id":"1","status":"pending"}]'}}}
        ).encode("utf-8")

        with mock.patch("urllib.request.urlopen", return_value=fake_get) as m_open:
            loaded = store.load()
            self.assertEqual(loaded, [{"id": "1", "status": "pending"}])
            req = m_open.call_args[0][0]
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.headers["Authorization"], "Bearer tok_secret")

    def test_build_setup_url_uses_client_side_hash_fragment(self) -> None:
        url = dj_sync.build_setup_url(
            "https://example.github.io/dj-inbox-sync/?old=1#frag",
            "673185a42858b7da385917b9dcd5b342",
            "ghp_exampletoken1234567890",
        )
        self.assertEqual(
            url,
            "https://example.github.io/dj-inbox-sync/#setup=g=673185a42858b7da385917b9dcd5b342&t=ghp_exampletoken1234567890",
        )
        with self.assertRaises(ValueError):
            dj_sync.build_setup_url("https://example.github.io/dj-inbox-sync/", "", "ghp_x")

    def test_parse_youtube_title_strips_noise_and_keeps_remix_info(self) -> None:
        self.assertEqual(
            dj_sync.parse_youtube_title("Fab Massimo - Replace It (Extended Mix) (Official Audio)", "Fab Massimo"),
            ("Fab Massimo", "Replace It (Extended Mix)"),
        )
        self.assertEqual(
            dj_sync.parse_youtube_title("Tum Hi Ho (Official Video)", "Arijit Singh - Topic"),
            ("Arijit Singh", "Tum Hi Ho"),
        )

    def test_pick_best_beatport_track_prefers_extended_and_respects_remix(self) -> None:
        candidates = [
            {
                "id": 100,
                "name": "Replace It",
                "mix_name": "Radio Edit",
                "slug": "replace-it",
                "artists": [{"name": "Fab Massimo"}],
            },
            {
                "id": 101,
                "name": "Replace It",
                "mix_name": "Extended Mix",
                "slug": "replace-it",
                "artists": [{"name": "Fab Massimo"}],
            },
            {
                "id": 102,
                "name": "Replace It",
                "mix_name": "briqs Remix",
                "slug": "replace-it",
                "artists": [{"name": "Fab Massimo"}],
            },
        ]
        chosen = dj_sync.pick_best_beatport_track("Fab Massimo", "Replace It", candidates)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["beatportTrackId"], 101)

        remix_chosen = dj_sync.pick_best_beatport_track("Fab Massimo", "Replace It (briqs Remix)", candidates)
        self.assertIsNotNone(remix_chosen)
        self.assertEqual(remix_chosen["beatportTrackId"], 102)

        unrelated = dj_sync.pick_best_beatport_track("Other Artist", "Different Track", candidates)
        self.assertIsNone(unrelated)

        # Reject wrong remixer when a specific remix is requested
        wrong_remix = dj_sync.pick_best_beatport_track("Fab Massimo", "Replace It (WEMI Remix)", candidates)
        self.assertIsNone(wrong_remix)

        # Reject unrelated core titles that only share parenthetical qualifiers (Radio Edit, feat. ...)
        false_title_cands = [
            {
                "id": 20342661,
                "name": "In God We Trust (Radio Edit)",
                "mix_name": "Radio Edit",
                "slug": "in-god-we-trust-radio-edit",
                "artists": [{"name": "We In Music"}],
                "is_available_for_streaming": True,
            },
            {
                "id": 754719,
                "name": "Somedays (feat. Ann Saunderson)",
                "mix_name": "Original Mix",
                "slug": "somedays-feat-ann-saunderson",
                "artists": [{"name": "Octave One"}],
                "is_available_for_streaming": True,
            },
        ]
        self.assertIsNone(
            dj_sync.pick_best_beatport_track("We In Music", "Grandlife (Radio Edit)", false_title_cands)
        )
        self.assertIsNone(
            dj_sync.pick_best_beatport_track(
                "Octave One", "Blackwater (feat. Ann Saunderson)", false_title_cands
            )
        )

        # Skip non-streamable tracks in favor of streamable releases
        stream_cands = [
            {
                "id": 7245,
                "name": "Sound of Bamboo",
                "mix_name": "Boo Extended Mix",
                "slug": "sound-of-bamboo",
                "artists": [{"name": "Flickman"}],
                "is_available_for_streaming": False,
            },
            {
                "id": 21084035,
                "name": "The Sound of Bamboo",
                "mix_name": "Original Mix",
                "slug": "the-sound-of-bamboo",
                "artists": [{"name": "Flickman"}],
                "is_available_for_streaming": True,
            },
        ]
        stream_pick = dj_sync.pick_best_beatport_track(
            "Flickman", "The Sound of Bamboo (Boo Extended Mix)", stream_cands
        )
        self.assertIsNotNone(stream_pick)
        self.assertEqual(stream_pick["beatportTrackId"], 21084035)

    def test_resolution_prefers_beatport_then_apple_music_then_not_found(self) -> None:
        fake_bp = mock.MagicMock(spec=dj_sync.BeatportClient)
        fake_bp.is_configured = True

        # 1. Found on Beatport first (works for YouTube AND Shazam/Apple Music items)
        yt_item = {
            "id": "yt1",
            "sourceApp": "youtube",
            "sourceUrl": "https://youtu.be/abc123",
            "artist": "",
            "title": "",
            "resolved": {"appleMusicUrl": None, "beatportUrl": None},
            "tags": {"rating": 3, "vibe": ["Groovy"]},
            "status": "pending",
        }
        fake_bp.search_track.return_value = {
            "beatportTrackId": 31212386,
            "beatportUrl": "https://www.beatport.com/track/replace-it/31212386",
            "beatportMixName": "Extended Mix",
        }
        with mock.patch.object(dj_sync, "resolve_youtube_url", return_value={"artist": "Fab Massimo", "title": "Replace It"}), \
             mock.patch.object(dj_sync, "search_itunes_track") as m_itunes:
            self.assertTrue(dj_sync.enrich_item(yt_item, fetch_remote=True, beatport_client=fake_bp))
            m_itunes.assert_not_called()
        self.assertEqual(yt_item["resolved"]["matchedPlatform"], "beatport")
        self.assertEqual(yt_item["resolved"]["beatportTrackId"], 31212386)
        self.assertFalse(dj_sync.is_not_found(yt_item))

        # 2. Existing Apple Music item upgraded to Beatport when recheck_beatport=True
        am_item = {
            "id": "am1",
            "sourceApp": "apple_music",
            "sourceUrl": "https://music.apple.com/in/album/replace-it/1?i=2",
            "artist": "Fab Massimo",
            "title": "Replace It",
            "resolved": {
                "appleMusicUrl": "https://music.apple.com/in/album/replace-it/1?i=2",
                "beatportUrl": None,
                "matchedPlatform": "apple_music",
            },
            "tags": {"rating": 4},
            "status": "pending",
        }
        self.assertTrue(
            dj_sync.enrich_item(am_item, fetch_remote=True, beatport_client=fake_bp, recheck_beatport=True)
        )
        self.assertEqual(am_item["resolved"]["matchedPlatform"], "beatport")
        self.assertEqual(am_item["resolved"]["beatportTrackId"], 31212386)

        # 3. Not on Beatport -> falls back to Apple Music
        fake_bp.search_track.return_value = None
        yt_am = dict(yt_item, id="yt2", artist="", title="", resolved={"appleMusicUrl": None, "beatportUrl": None})
        with mock.patch.object(dj_sync, "resolve_youtube_url", return_value={"artist": "Arijit Singh", "title": "Tum Hi Ho"}), \
             mock.patch.object(dj_sync, "search_itunes_track", return_value={"appleMusicUrl": "https://music.apple.com/in/album/tum-hi-ho/1"}):
            self.assertTrue(dj_sync.enrich_item(yt_am, fetch_remote=True, beatport_client=fake_bp))
        self.assertEqual(yt_am["resolved"]["matchedPlatform"], "apple_music")
        self.assertFalse(dj_sync.is_not_found(yt_am))

        # 4. Not on Beatport or Apple Music -> flagged for Not Found list
        yt_missing = dict(yt_item, id="yt3", artist="", title="", resolved={"appleMusicUrl": None, "beatportUrl": None})
        with mock.patch.object(dj_sync, "resolve_youtube_url", return_value={"artist": "DJ Bootleg", "title": "Unreleased Flip"}), \
             mock.patch.object(dj_sync, "search_itunes_track", return_value={}):
            self.assertTrue(dj_sync.enrich_item(yt_missing, fetch_remote=True, beatport_client=fake_bp))
        self.assertTrue(dj_sync.is_not_found(yt_missing))

        md = dj_sync.render_checklist([yt_item, yt_am, yt_missing])
        self.assertIn("## Beatport Matches (00 DJ Inbox)", md)
        self.assertIn("## Apple Music Fallback (00 DJ Inbox)", md)
        self.assertIn("## Songs Not Found (Beatport & Apple Music)", md)
        self.assertIn("DJ Bootleg — Unreleased Flip", dj_sync.render_not_found([yt_missing]))

    def test_beatport_client_sync_playlist_deduplicates_existing_tracks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = dj_sync.BeatportClient(Path(tmp) / ".beatport-token.json")
            with mock.patch.object(client, "ensure_playlist", return_value=77), \
                 mock.patch.object(client, "get_playlist_track_ids", return_value={10, 20}), \
                 mock.patch.object(client, "_request_json", return_value={}) as m_api:
                pid, added, existing = client.sync_playlist("00 DJ Inbox", [10, 30, 30, 40])
            self.assertEqual((pid, added, existing), (77, 2, 2))
            m_api.assert_called_once_with(
                "POST",
                "/my/playlists/77/tracks/bulk/",
                {"track_ids": [30, 40]},
            )

    def test_not_found_list_is_cumulative_deduplicated_and_saved_to_gist(self) -> None:
        items = [
            {
                "id": "old-synced",
                "capturedAt": "2026-12-20T10:00:00Z",
                "artist": "makaan",
                "title": "Tose Naina",
                "resolved": {"matchedPlatform": "not_found", "notFound": True},
                "tags": {"rating": 1},
                "status": "synced",
            },
            {
                "id": "dup-newer",
                "capturedAt": "2026-12-28T13:12:07Z",
                "artist": "makaan",
                "title": "Tose Naina",
                "resolved": {"matchedPlatform": "not_found", "notFound": True},
                "tags": {"rating": 3, "manualPlaylists": ["Bolly Techno"]},
                "status": "pending",
            },
            {
                "id": "other-missing",
                "capturedAt": "2026-12-28T15:56:30Z",
                "artist": "Gabriel Bone",
                "title": "C'mon I'm Losing It",
                "resolved": {"matchedPlatform": "not_found", "notFound": True},
                "tags": {"rating": 3},
                "status": "synced",
            },
            {
                "id": "found-one",
                "capturedAt": "2026-12-28T16:00:00Z",
                "artist": "Fab Massimo",
                "title": "Replace It",
                "resolved": {"matchedPlatform": "beatport", "beatportTrackId": 31212386, "notFound": False},
                "tags": {},
                "status": "pending",
            },
        ]
        collected = dj_sync.collect_not_found_items(items)
        self.assertEqual([x["id"] for x in collected], ["other-missing", "dup-newer"])

        md = dj_sync.render_not_found(items)
        self.assertIn("Total tracked: 2", md)
        self.assertIn("Gabriel Bone — C'mon I'm Losing It", md)
        self.assertIn("makaan — Tose Naina", md)
        self.assertIn("https://soundcloud.com/search?q=", md)
        self.assertIn("https://www.youtube.com/results?search_query=", md)
        self.assertNotIn("Fab Massimo", md)

        store = dj_sync.GistStore("gist999", "tok_secret")
        fake_patch = mock.MagicMock()
        fake_patch.__enter__.return_value.read.return_value = b"{}"
        with mock.patch("urllib.request.urlopen", return_value=fake_patch) as m_open:
            store.save(items, not_found_md=md)
            req = m_open.call_args[0][0]
            self.assertEqual(req.get_method(), "PATCH")
            sent = json.loads(req.data.decode("utf-8"))
            self.assertIn("dj-inbox.json", sent["files"])
            self.assertEqual(sent["files"]["not-found.md"]["content"], md)


if __name__ == "__main__":
    unittest.main()
