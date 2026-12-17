import io
import json
import os
import stat
import time
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from requests.exceptions import Timeout

from yt_mcp import (
    MAX_PLAYLIST_TRACKS,
    RecommendationError,
    YouTubeDataAPI,
    copy_playlist,
    main,
)


SEED = "seed0000001"
SEED_TWO = "seed0000002"
SEED_THREE = "seed0000003"
FIRST = "track000001"
SECOND = "track000002"
THIRD = "track000003"
FOURTH = "track000004"
FIFTH = "track000005"
SIXTH = "track000006"


def song(identifier, title="A song", **extra):
    return {
        "videoId": identifier,
        "title": title,
        "artists": [{"name": "An artist"}],
        "duration": "3:12",
        **extra,
    }


def private_file(path, contents="{}"):
    path.write_text(contents)
    path.chmod(0o600)
    return path


@pytest.fixture
def cli():
    with ExitStack() as stack:
        factory = stack.enter_context(patch("yt_mcp.YTMusic"))
        youtube_api_factory = stack.enter_context(patch("yt_mcp.YouTubeDataAPI"))
        oauth_factory = stack.enter_context(patch("yt_mcp.OAuthCredentials"))
        setup_oauth = stack.enter_context(patch("yt_mcp.setup_oauth"))
        stack.enter_context(
            patch.dict(
                "yt_mcp.os.environ",
                {
                    "YTMUSIC_OAUTH_CLIENT_ID": "test-client-id",
                    "YTMUSIC_OAUTH_CLIENT_SECRET": "test-client-secret",
                },
                clear=True,
            )
        )
        oauth_factory.return_value.client_id = "test-client-id"
        oauth_factory.return_value.client_secret = "test-client-secret"
        setup_oauth.side_effect = lambda *args, **kwargs: Path(
            kwargs["filepath"]
        ).write_text("{}")
        client = factory.return_value
        client.search.return_value = [song(SEED, "Figli delle stelle")]
        client.get_watch_playlist.return_value = {
            "tracks": [song(SEED), song(FIRST), song(SECOND), song(THIRD)]
        }
        youtube_api = youtube_api_factory.return_value
        youtube_api.create_private_playlist.return_value = "PLcreated123"
        youtube_api.resume_private_playlist.return_value = {
            "playlistId": "PLcreated123",
            "title": "S&S: Italiaans",
            "privacyStatus": "PRIVATE",
            "url": "https://music.youtube.com/playlist?list=PLcreated123",
            "requested": 100,
            "previousTrackCount": 23,
            "addedTrackCount": 77,
            "remainingTrackCount": 0,
            "trackCount": 100,
        }

        def run(*args):
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                try:
                    code = main(list(args))
                except SystemExit as error:
                    code = error.code
            return code, stdout.getvalue(), stderr.getvalue()

        yield SimpleNamespace(
            factory=factory,
            youtube_api_factory=youtube_api_factory,
            oauth_factory=oauth_factory,
            setup_oauth=setup_oauth,
            client=client,
            youtube_api=youtube_api,
            run=run,
        )


class TestCli:
    def test_search_returns_song_ids_and_links_with_a_hard_cap(self, cli):
        cli.client.search.return_value = [song(FIRST), song(SECOND), song(THIRD)]
        code, output, error = cli.run("search", "  Alan Sorrenti  ", "--limit", "2")
        assert code == 0
        assert error == ""
        assert f"https://music.youtube.com/watch?v={FIRST}" in output
        assert SECOND in output
        assert THIRD not in output
        cli.client.search.assert_called_once_with("Alan Sorrenti", filter="songs", limit=2)
        cli.client.get_watch_playlist.assert_not_called()

    def test_query_radio_exposes_first_playable_seed_and_uses_radio_mode(self, cli):
        cli.client.search.return_value.insert(0, {"title": "Unavailable"})
        code, output, error = cli.run("radio", "Alan Sorrenti", "--limit", "2", "--json")
        assert (code, error) == (0, "")
        result = json.loads(output)
        assert result["seed"]["videoId"] == SEED
        assert result["seed"]["title"] == "Figli delle stelle"
        assert result["requested"] == 2
        assert result["returned"] == 2
        assert [track["videoId"] for track in result["tracks"]] == [FIRST, SECOND]
        cli.client.get_watch_playlist.assert_called_once_with(videoId=SEED, limit=3, radio=True)

    def test_radio_filters_seed_duplicates_and_unavailable_tracks_preserving_order(self, cli):
        cli.client.get_watch_playlist.return_value = {
            "tracks": [
                song(SEED), song(FIRST), song(FIRST), None, {},
                song("invalid"), song(THIRD, isAvailable=False), song(SECOND),
            ]
        }
        code, output, error = cli.run("radio", "song", "--limit", "2", "--json")
        assert (code, error) == (0, "")
        assert [t["videoId"] for t in json.loads(output)["tracks"]] == [FIRST, SECOND]

    def test_radio_derives_duration_seconds_from_length(self, cli):
        cli.client.get_watch_playlist.return_value = {
            "tracks": [song(SEED), song(FIRST, duration=None, length="4:01")]
        }
        code, output, error = cli.run("radio", "song", "--limit", "1", "--json")
        assert (code, error) == (0, "")
        track = json.loads(output)["tracks"][0]
        assert track["duration"] == "4:01"
        assert track["duration_seconds"] == 241

    def test_radio_mix_round_robins_and_removes_all_seeds_and_duplicates(self, cli):
        cli.client.search.side_effect = [
            [song(SEED, "Seed one")],
            [song(SEED_TWO, "Seed two")],
            [song(SEED_THREE, "Seed three")],
        ]
        cli.client.get_watch_playlist.side_effect = [
            {
                "tracks": [
                    song(SEED),
                    song(FIRST),
                    song(SECOND),
                    song(SEED_TWO),
                    song(FOURTH),
                ]
            },
            {
                "tracks": [
                    song(SEED_TWO),
                    song(THIRD),
                    song(SECOND),
                    song(SEED_THREE),
                    song(FIFTH),
                ]
            },
            {
                "tracks": [
                    song(SEED_THREE),
                    song(SIXTH),
                    song(SEED),
                ]
            },
        ]

        code, output, error = cli.run(
            "radio-mix",
            "Seed one",
            "Seed two",
            "Seed three",
            "--limit",
            "5",
            "--json",
        )

        assert (code, error) == (0, "")
        result = json.loads(output)
        assert [seed["videoId"] for seed in result["seeds"]] == [
            SEED,
            SEED_TWO,
            SEED_THREE,
        ]
        assert result["requested"] == 5
        assert result["returned"] == 5
        assert [track["videoId"] for track in result["tracks"]] == [
            FIRST,
            THIRD,
            SIXTH,
            SECOND,
            FIFTH,
        ]
        assert cli.client.get_watch_playlist.call_count == 3
        for radio_call in cli.client.get_watch_playlist.call_args_list:
            assert radio_call.kwargs["limit"] == 8
            assert radio_call.kwargs["radio"] is True

    def test_radio_mix_shortfall_warns_and_keeps_json_valid(self, cli):
        cli.client.search.side_effect = [
            [song(SEED, "Seed one")],
            [song(SEED_TWO, "Seed two")],
        ]
        cli.client.get_watch_playlist.side_effect = [
            {"tracks": [song(SEED), song(FIRST)]},
            {"tracks": [song(SEED_TWO), song(FIRST)]},
        ]

        code, output, error = cli.run(
            "radio-mix", "Seed one", "Seed two", "--limit", "5", "--json"
        )

        assert code == 0
        assert json.loads(output)["returned"] == 1
        assert "returned 1 of 5" in error

    def test_radio_mix_accepts_ten_seeds(self, cli):
        seed_ids = [f"seed{index:07d}" for index in range(10)]
        track_ids = [f"track{index:06d}" for index in range(10)]
        queries = [f"Seed {index}" for index in range(10)]
        cli.client.search.side_effect = [
            [song(seed_id, query)]
            for seed_id, query in zip(seed_ids, queries)
        ]
        cli.client.get_watch_playlist.side_effect = [
            {"tracks": [song(seed_id), song(track_id)]}
            for seed_id, track_id in zip(seed_ids, track_ids)
        ]

        code, output, error = cli.run(
            "radio-mix", *queries, "--limit", "10", "--json"
        )

        assert (code, error) == (0, "")
        result = json.loads(output)
        assert [seed["videoId"] for seed in result["seeds"]] == seed_ids
        assert [track["videoId"] for track in result["tracks"]] == track_ids
        assert cli.client.get_watch_playlist.call_count == 10

    def test_radio_mix_duplicate_resolved_seeds_fail_before_radio_requests(self, cli):
        cli.client.search.side_effect = [
            [song(SEED, "First query")],
            [song(SEED, "Second query")],
        ]

        code, output, error = cli.run(
            "radio-mix", "First query", "Second query", "--json"
        )

        assert (code, output) == (1, "")
        assert "same song" in error
        cli.client.get_watch_playlist.assert_not_called()

    def test_radio_mix_identifies_the_seed_with_a_malformed_radio(self, cli):
        cli.client.search.side_effect = [
            [song(SEED, "Seed one")],
            [song(SEED_TWO, "Seed two")],
        ]
        cli.client.get_watch_playlist.side_effect = [
            {"tracks": [song(SEED), song(FIRST)]},
            {"tracks": "raw malformed response"},
        ]

        code, output, error = cli.run(
            "radio-mix", "Seed one", "Seed two", "--json"
        )

        assert (code, output) == (1, "")
        assert "Seed 2" in error
        assert "unexpected track list" in error
        assert "raw malformed response" not in error

    def test_explicit_id_bypasses_search_and_gets_seed_metadata_from_queue(self, cli):
        code, output, error = cli.run("radio", "--video-id", SEED, "--limit", "1")
        assert (code, error) == (0, "")
        cli.client.search.assert_not_called()
        assert f"Seed: An artist — A song [{SEED}]" in output
        assert SECOND not in output

    def test_explicit_id_works_when_seed_is_missing_from_queue(self, cli):
        cli.client.get_watch_playlist.return_value = {"tracks": [song(FIRST)]}
        code, output, error = cli.run("radio", "--video-id", SEED, "--limit", "1", "--json")
        assert (code, error) == (0, "")
        assert json.loads(output)["seed"]["videoId"] == SEED

    def test_shortfall_warns_on_stderr_and_keeps_stdout_valid_json(self, cli):
        cli.client.get_watch_playlist.return_value = {"tracks": [song(SEED), song(FIRST)]}
        code, output, error = cli.run("radio", "song", "--limit", "30", "--json")
        assert code == 0
        result = json.loads(output)
        assert (result["requested"], result["returned"]) == (30, 1)
        assert "returned 1 of 30" in error
        cli.client.get_watch_playlist.assert_called_once()

    def test_optional_metadata_and_unicode_are_supported(self, cli):
        cli.client.search.return_value = [
            {"videoId": FIRST, "title": "Perché", "artists": None, "length": "4:01"}
        ]
        code, output, error = cli.run("search", "song", "--json")
        assert (code, error) == (0, "")
        track = json.loads(output)["tracks"][0]
        assert (
            track["title"],
            track["artists"],
            track["album"],
            track["duration"],
            track["duration_seconds"],
        ) == ("Perché", [], None, "4:01", 241)

    def test_matching_metadata_uses_album_name_and_upstream_duration_seconds(self, cli):
        cli.client.search.return_value = [
            song(
                FIRST,
                "Figli delle stelle",
                album={"name": "Figli delle stelle", "id": "MPREalbum123"},
                duration_seconds=274,
            )
        ]
        code, output, error = cli.run("search", "Alan Sorrenti", "--json")
        assert (code, error) == (0, "")
        track = json.loads(output)["tracks"][0]
        assert track["album"] == "Figli delle stelle"
        assert track["duration_seconds"] == 274

    @pytest.mark.parametrize(
        "args",
        [
            ["search", " "], ["radio"], ["radio", " "],
            ["radio", "song", "--video-id", SEED],
            ["radio", "--video-id", "not-an-id"],
            ["radio", "--video-id", "https://music.youtube.com/watch?v=" + SEED],
            ["radio", "song", "--limit", "0"],
            ["radio", "song", "--limit", "-1"],
            ["search", "song", "--limit", "1.5"],
            ["radio-mix", "only one seed"],
            [
                "radio-mix",
                "one",
                "two",
                "three",
                "four",
                "five",
                "six",
                "seven",
                "eight",
                "nine",
                "ten",
                "eleven",
            ],
            ["radio-mix", "one", " "],
            ["radio-mix", "same", "SAME"],
            ["radio-mix", "one", "two", "--limit", "1"],
            ["radio-mix", "one", "two", "--limit", "101"],
            ["playlist", "create-mix", "Mix", "only one seed"],
        ],
    )
    def test_blank_or_conflicting_inputs_fail_before_client_creation(self, cli, args):
        code, output, error = cli.run(*args)
        assert code == 2
        assert output == ""
        assert "error:" in error
        cli.factory.assert_not_called()

    def test_no_matches_fails_without_requesting_radio(self, cli):
        cli.client.search.return_value = []
        code, output, error = cli.run("radio", "no match")
        assert (code, output) == (1, "")
        assert "No playable songs" in error
        cli.client.get_watch_playlist.assert_not_called()

    @pytest.mark.parametrize(
        "tracks",
        [[], [song(SEED)], [song(FIRST, isAvailable=False)]],
    )
    def test_empty_or_seed_only_radio_fails(self, cli, tracks):
        cli.client.get_watch_playlist.return_value = {"tracks": tracks}
        code, output, error = cli.run("radio", "song")
        assert (code, output) == (1, "")
        assert "No radio recommendations" in error

    @pytest.mark.parametrize(
        "response",
        [None, {}, {"tracks": None}, {"tracks": "unexpected"}],
    )
    def test_malformed_radio_is_reported(self, cli, response):
        cli.client.get_watch_playlist.return_value = response
        code, output, error = cli.run("radio", "song")
        assert (code, output) == (1, "")
        assert "unexpected" in error

    @pytest.mark.parametrize(
        "failure",
        [Timeout("raw request data"), KeyError("raw response data")],
    )
    def test_network_and_upstream_parser_errors_do_not_dump_raw_details(self, cli, failure):
        cli.client.get_watch_playlist.side_effect = failure
        code, output, error = cli.run("radio", "song", "--json")
        assert (code, output) == (1, "")
        assert type(failure).__name__ in error
        assert "raw" not in error
        assert "Traceback" not in error

    def test_anonymous_session_disables_implicit_credentials_and_has_timeout(self, cli):
        cli.run("search", "song")
        session = cli.factory.call_args.kwargs["requests_session"]
        assert session.trust_env is False
        assert session.request.keywords["timeout"] == 30
        assert "auth" not in cli.factory.call_args.kwargs

    def test_help_does_not_create_client(self, cli):
        code, output, error = cli.run("--help")
        assert (code, error) == (0, "")
        assert "radio" in output
        cli.factory.assert_not_called()

    def test_playlist_create_uses_authenticated_private_write(self, cli, tmp_path):
        auth_file = private_file(tmp_path / "browser.json")
        code, output, error = cli.run(
            "playlist", "create", "Italiaanse zomeravond", "Alan Sorrenti",
            "--description", "Warme Italiaanse avondmuziek", "--limit", "2",
            "--auth-file", str(auth_file), "--json",
        )
        assert (code, error) == (0, "")
        result = json.loads(output)
        assert result["playlistId"] == "PLcreated123"
        assert result["privacyStatus"] == "PRIVATE"
        assert result["trackCount"] == 2
        assert [track["videoId"] for track in result["tracks"]] == [FIRST, SECOND]
        cli.factory.assert_called_once()
        cli.oauth_factory.assert_called_once_with(
            "test-client-id",
            "test-client-secret",
            session=cli.factory.call_args.kwargs["requests_session"],
        )
        cli.youtube_api_factory.assert_called_once_with(
            auth_file,
            cli.oauth_factory.return_value,
            cli.factory.call_args.kwargs["requests_session"],
        )
        cli.youtube_api.create_private_playlist.assert_called_once_with(
            "Italiaanse zomeravond",
            "Warme Italiaanse avondmuziek",
            [FIRST, SECOND],
        )

    def test_playlist_create_mix_uses_multi_seed_radio_tracks(self, cli, tmp_path):
        cli.client.search.side_effect = [
            [song(SEED, "Seed one")],
            [song(SEED_TWO, "Seed two")],
        ]
        cli.client.get_watch_playlist.side_effect = [
            {"tracks": [song(SEED), song(FIRST)]},
            {"tracks": [song(SEED_TWO), song(SECOND)]},
        ]
        auth_file = private_file(tmp_path / "browser.json")

        code, output, error = cli.run(
            "playlist",
            "create-mix",
            "S&S: Italiaans",
            "Seed one",
            "Seed two",
            "--description",
            "Warme Italiaanse radiomix",
            "--limit",
            "2",
            "--auth-file",
            str(auth_file),
            "--json",
        )

        assert (code, error) == (0, "")
        result = json.loads(output)
        assert [seed["videoId"] for seed in result["seeds"]] == [SEED, SEED_TWO]
        assert result["privacyStatus"] == "PRIVATE"
        assert result["trackCount"] == 2
        assert [track["videoId"] for track in result["tracks"]] == [FIRST, SECOND]
        cli.youtube_api.create_private_playlist.assert_called_once_with(
            "S&S: Italiaans",
            "Warme Italiaanse radiomix",
            [FIRST, SECOND],
        )

    def test_playlist_create_mix_finishes_discovery_before_writing(self, cli, tmp_path):
        cli.client.search.side_effect = [[song(SEED, "Seed one")], []]
        auth_file = private_file(tmp_path / "browser.json")

        code, output, error = cli.run(
            "playlist",
            "create-mix",
            "Mix",
            "Seed one",
            "missing seed",
            "--auth-file",
            str(auth_file),
        )

        assert (code, output) == (1, "")
        assert "Seed 2" in error
        cli.youtube_api.create_private_playlist.assert_not_called()

    def test_playlist_create_mix_shortfall_writes_available_tracks(self, cli, tmp_path):
        cli.client.search.side_effect = [
            [song(SEED, "Seed one")],
            [song(SEED_TWO, "Seed two")],
        ]
        cli.client.get_watch_playlist.side_effect = [
            {"tracks": [song(SEED), song(FIRST)]},
            {"tracks": [song(SEED_TWO), song(FIRST)]},
        ]
        auth_file = private_file(tmp_path / "browser.json")

        code, output, error = cli.run(
            "playlist",
            "create-mix",
            "Mix",
            "Seed one",
            "Seed two",
            "--limit",
            "3",
            "--auth-file",
            str(auth_file),
            "--json",
        )

        assert code == 0
        assert json.loads(output)["trackCount"] == 1
        assert "created the playlist with 1 of 3" in error
        cli.youtube_api.create_private_playlist.assert_called_once_with(
            "Mix", "Created by yt-mcp.", [FIRST]
        )

    def test_playlist_resume_uses_existing_manifest_without_discovery(self, cli, tmp_path):
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist",
            "resume",
            "PLcreated123",
            "--auth-file",
            str(auth_file),
            "--json",
        )

        assert (code, error) == (0, "")
        result = json.loads(output)
        assert result["previousTrackCount"] == 23
        assert result["addedTrackCount"] == 77
        assert result["trackCount"] == 100
        cli.youtube_api.resume_private_playlist.assert_called_once_with(
            "PLcreated123", add_missing=False
        )
        cli.factory.assert_not_called()

    @pytest.mark.parametrize(
        ("counts", "line"),
        [
            ((100, 77, 0, 100), "77 added; 100/100 planned tracks"),
            ((288, 29, 0, 290), "29 added; 288/288 planned tracks, plus 2 other items"),
            ((288, 0, 27, 263), "0 added; 261/288 planned tracks, plus 2 other items"),
        ],
    )
    def test_playlist_resume_reports_plan_tracks_apart_from_other_items(
        self, cli, tmp_path, counts, line
    ):
        requested, added, remaining, track_count = counts
        cli.youtube_api.resume_private_playlist.return_value.update(
            requested=requested,
            addedTrackCount=added,
            remainingTrackCount=remaining,
            trackCount=track_count,
        )
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "resume", "PLcreated123", "--auth-file", str(auth_file)
        )

        assert (code, error) == (0, "")
        assert output.splitlines()[1] == line

    def test_playlist_resume_passes_add_missing(self, cli, tmp_path):
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "resume", "PLcreated123", "--add-missing",
            "--auth-file", str(auth_file),
        )

        assert (code, error) == (0, "")
        cli.youtube_api.resume_private_playlist.assert_called_once_with(
            "PLcreated123", add_missing=True
        )

    def test_playlist_copy_writes_playable_source_tracks_under_source_title(
        self, cli, tmp_path
    ):
        cli.client.get_playlist.return_value = {
            "title": " Zomeravond ",
            "tracks": [
                song(FIRST),
                song(SECOND, isAvailable=False),
                song(FIRST),
                {"title": "Deleted video", "videoId": None},
                song(THIRD),
            ],
        }
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "copy", "PLsource123", "--auth-file", str(auth_file), "--json"
        )

        assert code == 0
        assert "copied 2 of 5 source items" in error
        result = json.loads(output)
        assert result["sourcePlaylistId"] == "PLsource123"
        assert result["privacyStatus"] == "PRIVATE"
        assert (result["requested"], result["trackCount"]) == (5, 2)
        cli.client.get_playlist.assert_called_once_with("PLsource123", limit=None)
        cli.youtube_api.create_private_playlist.assert_called_once_with(
            "Zomeravond", "Copied by yt-mcp.", [FIRST, THIRD]
        )

    def test_playlist_copy_uses_title_and_description_overrides(self, cli, tmp_path):
        cli.client.get_playlist.return_value = {
            "title": "Original",
            "tracks": [song(FIRST)],
        }
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "copy", "PLsource123", "--title", " Kopie ",
            "--description", "Van mijn ander account", "--auth-file", str(auth_file),
        )

        assert (code, error) == (0, "")
        assert "Created private playlist: Kopie" in output
        assert "Source: PLsource123" in output
        cli.youtube_api.create_private_playlist.assert_called_once_with(
            "Kopie", "Van mijn ander account", [FIRST]
        )

    def test_playlist_copy_unreadable_source_fails_before_write(self, cli, tmp_path):
        cli.client.get_playlist.side_effect = KeyError("raw upstream detail")
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "copy", "PLsource123", "--auth-file", str(auth_file)
        )

        assert (code, output) == (1, "")
        assert "public or unlisted" in error
        assert "raw upstream detail" not in error
        cli.youtube_api.create_private_playlist.assert_not_called()

    @pytest.mark.parametrize(
        ("source", "message"),
        [
            ({"title": "Empty", "tracks": [song(FIRST, isAvailable=False)]},
             "no playable tracks"),
            ({"title": "a<b", "tracks": [song(FIRST)]}, "pass --title"),
            ({"title": "   ", "tracks": [song(FIRST)]}, "pass --title"),
            ({"title": "No tracks key"}, "unexpected playlist"),
        ],
    )
    def test_playlist_copy_rejects_unusable_sources_before_write(
        self, cli, tmp_path, source, message
    ):
        cli.client.get_playlist.return_value = source
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "copy", "PLsource123", "--auth-file", str(auth_file)
        )

        assert (code, output) == (1, "")
        assert message in error
        cli.youtube_api.create_private_playlist.assert_not_called()

    def test_playlist_copy_reads_a_private_source_with_the_source_account(
        self, cli, tmp_path
    ):
        cli.youtube_api.read_playlist.return_value = {
            "title": "S&S: Muziek",
            "tracks": [song(FIRST), song(SECOND, isAvailable=False)],
        }
        auth_file = private_file(tmp_path / "oauth.json")
        source_auth_file = private_file(tmp_path / "source.json")

        code, output, error = cli.run(
            "playlist", "copy", "PLsource123",
            "--source-auth-file", str(source_auth_file),
            "--auth-file", str(auth_file),
        )

        assert code == 0
        assert "copied 1 of 2 source items" in error
        assert [call.args[0] for call in cli.youtube_api_factory.call_args_list] == [
            auth_file,
            source_auth_file,
        ]
        cli.youtube_api.read_playlist.assert_called_once_with("PLsource123")
        cli.client.get_playlist.assert_not_called()
        cli.youtube_api.create_private_playlist.assert_called_once_with(
            "S&S: Muziek", "Copied by yt-mcp.", [FIRST]
        )

    def test_playlist_copy_missing_source_auth_fails_before_client_creation(
        self, cli, tmp_path
    ):
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "copy", "PLsource123",
            "--source-auth-file", str(tmp_path / "missing.json"),
            "--auth-file", str(auth_file),
        )

        assert (code, output) == (1, "")
        assert "missing.json" in error
        cli.factory.assert_not_called()
        cli.youtube_api_factory.assert_not_called()

    def test_playlist_list_prints_ids_privacy_counts_and_titles(self, cli, tmp_path):
        cli.youtube_api.list_playlists.return_value = [
            {
                "playlistId": "PLmuziek123",
                "title": "S&S: Muziek",
                "privacyStatus": "private",
                "trackCount": 42,
            },
            {
                "playlistId": "PLliefde123",
                "title": "S&S: Liefde voor muziek",
                "privacyStatus": None,
                "trackCount": None,
            },
        ]
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run("playlist", "list", "--auth-file", str(auth_file))

        assert (code, error) == (0, "")
        assert output.splitlines() == [
            "PLmuziek123  private     42  S&S: Muziek",
            "PLliefde123  ?            ?  S&S: Liefde voor muziek",
        ]
        cli.factory.assert_not_called()

    def test_playlist_privacy_sets_each_playlist_and_reports_changes(
        self, cli, tmp_path
    ):
        cli.youtube_api.set_playlist_privacy.side_effect = [
            {
                "playlistId": "PLselectie02",
                "title": "Selectie 2",
                "previousPrivacyStatus": "private",
                "privacyStatus": "unlisted",
                "changed": True,
            },
            {
                "playlistId": "PLpodcasts01",
                "title": "Podcasts",
                "previousPrivacyStatus": "unlisted",
                "privacyStatus": "unlisted",
                "changed": False,
            },
        ]
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "privacy", "unlisted", "PLselectie02", "PLpodcasts01",
            "--auth-file", str(auth_file),
        )

        assert (code, error) == (0, "")
        assert output.splitlines() == [
            "PLselectie02  private -> unlisted  Selectie 2",
            "PLpodcasts01  already unlisted  Podcasts",
        ]
        assert [
            call.args for call in cli.youtube_api.set_playlist_privacy.call_args_list
        ] == [("PLselectie02", "unlisted"), ("PLpodcasts01", "unlisted")]
        cli.factory.assert_not_called()

    def test_playlist_privacy_reports_changes_made_before_an_error(
        self, cli, tmp_path
    ):
        cli.youtube_api.set_playlist_privacy.side_effect = [
            {
                "playlistId": "PLselectie02",
                "title": "Selectie 2",
                "previousPrivacyStatus": "private",
                "privacyStatus": "unlisted",
                "changed": True,
            },
            RecommendationError("YouTube Data API rejected the request (HTTP 403)."),
        ]
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "privacy", "unlisted", "PLselectie02", "PLpodcasts01",
            "--auth-file", str(auth_file),
        )

        assert (code, output) == (1, "")
        assert "Stopped at playlist PLpodcasts01" in error
        assert "HTTP 403" in error
        assert "Already changed: PLselectie02." in error

    def test_playlist_privacy_rejects_an_unknown_status_before_network(
        self, cli, tmp_path
    ):
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "privacy", "hidden", "PLselectie02", "--auth-file", str(auth_file)
        )

        assert (code, output) == (2, "")
        assert "invalid choice" in error
        cli.youtube_api_factory.assert_not_called()

    def test_playlist_add_passes_the_videos_and_reports_the_result(
        self, cli, tmp_path
    ):
        hyphen = "-track00001"
        cli.youtube_api.add_playlist_videos.return_value = {
            "playlistId": "PLklassiek1",
            "title": "S&S: Klassiek",
            "privacyStatus": "UNLISTED",
            "url": "https://music.youtube.com/playlist?list=PLklassiek1",
            "requested": 2,
            "addedTrackCount": 1,
            "trackCount": 8,
        }
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "add", "--auth-file", str(auth_file),
            "--", "PLklassiek1", FIRST, hyphen,
        )

        assert (code, error) == (0, "")
        assert output.splitlines() == [
            "Updated playlist: S&S: Klassiek",
            "1 added; 1 already present; 8 tracks",
            "https://music.youtube.com/playlist?list=PLklassiek1",
        ]
        cli.youtube_api.add_playlist_videos.assert_called_once_with(
            "PLklassiek1", [FIRST, hyphen]
        )
        cli.factory.assert_not_called()

    def test_playlist_add_rejects_an_invalid_video_id_before_network(
        self, cli, tmp_path
    ):
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "add", "PLklassiek1", FIRST, "too-short",
            "--auth-file", str(auth_file),
        )

        assert (code, output) == (2, "")
        assert "11-character video ID" in error
        cli.youtube_api_factory.assert_not_called()

    def test_playlist_copy_rejects_a_url_before_network(self, cli, tmp_path):
        auth_file = private_file(tmp_path / "oauth.json")

        code, output, error = cli.run(
            "playlist", "copy",
            "https://music.youtube.com/playlist?list=PLsource123",
            "--auth-file", str(auth_file),
        )

        assert (code, output) == (2, "")
        assert "not a playlist URL" in error
        cli.factory.assert_not_called()
        cli.youtube_api_factory.assert_not_called()

    def test_playlist_missing_auth_fails_before_client_creation(self, cli):
        code, output, error = cli.run(
            "playlist", "create", "Italiaanse zomeravond", "Alan Sorrenti",
            "--auth-file", "/definitely/missing/browser.json",
        )
        assert (code, output) == (1, "")
        assert "Authentication file not found" in error
        cli.factory.assert_not_called()

    @pytest.mark.parametrize("title", [" ", "bad<title", "bad>title"])
    def test_invalid_playlist_titles_fail_before_client_creation(
        self, cli, tmp_path, title
    ):
        auth_file = private_file(tmp_path / "browser.json")
        code, output, error = cli.run(
            "playlist", "create", title, "song", "--auth-file", str(auth_file)
        )
        assert (code, output) == (2, "")
        assert "error:" in error
        cli.factory.assert_not_called()

    def test_playlist_shortfall_warns_but_creates_available_tracks(self, cli, tmp_path):
        cli.client.get_watch_playlist.return_value = {"tracks": [song(SEED), song(FIRST)]}
        auth_file = private_file(tmp_path / "browser.json")
        code, output, error = cli.run(
            "playlist", "create", "A playlist", "song", "--limit", "30",
            "--auth-file", str(auth_file), "--json",
        )
        assert code == 0
        assert json.loads(output)["trackCount"] == 1
        assert "created the playlist with 1 of 30" in error
        cli.youtube_api.create_private_playlist.assert_called_once()

    def test_single_seed_playlist_rejects_limit_above_100_before_network(
        self, cli, tmp_path
    ):
        code, output, error = cli.run(
            "playlist",
            "create",
            "A playlist",
            "song",
            "--limit",
            "101",
            "--auth-file",
            str(tmp_path / "missing.json"),
        )

        assert (code, output) == (2, "")
        assert "limit must be between 1 and 100" in error
        cli.factory.assert_not_called()
        cli.youtube_api_factory.assert_not_called()

    def test_playlist_unconfirmed_write_fails_without_raw_response(self, cli, tmp_path):
        cli.youtube_api.create_private_playlist.return_value = {"error": "raw response"}
        auth_file = private_file(tmp_path / "browser.json")
        code, output, error = cli.run(
            "playlist", "create", "A playlist", "song",
            "--auth-file", str(auth_file),
        )
        assert (code, output) == (1, "")
        assert "did not confirm playlist creation" in error
        assert "raw response" not in error

    def test_oauth_setup_saves_owner_only_token_without_creating_api_client(
        self, cli, tmp_path
    ):
        auth_file = tmp_path / "oauth.json"
        code, output, error = cli.run(
            "auth", "oauth", "--auth-file", str(auth_file)
        )
        permissions = stat.S_IMODE(auth_file.stat().st_mode)
        assert (code, error) == (0, "")
        assert "OAuth token saved" in output
        assert permissions == 0o600
        cli.factory.assert_not_called()
        cli.oauth_factory.assert_called_once()
        cli.setup_oauth.assert_called_once()
        call = cli.setup_oauth.call_args
        assert call.args == ("test-client-id", "test-client-secret")
        assert call.kwargs["open_browser"] is True
        assert call.kwargs["filepath"] != str(auth_file)

    def test_oauth_setup_refuses_to_overwrite_an_existing_token(self, cli, tmp_path):
        auth_file = tmp_path / "oauth.json"
        auth_file.write_text("existing token")
        code, output, error = cli.run(
            "auth", "oauth", "--auth-file", str(auth_file)
        )
        contents = auth_file.read_text()
        assert (code, output) == (1, "")
        assert "already exists" in error
        assert contents == "existing token"
        cli.setup_oauth.assert_not_called()

    def test_playlist_requires_oauth_client_environment(self, cli, tmp_path):
        auth_file = private_file(tmp_path / "oauth.json")
        with patch.dict(
            os.environ,
            {"YTMUSIC_OAUTH_CLIENT_ID": "", "YTMUSIC_OAUTH_CLIENT_SECRET": ""},
        ):
            code, output, error = cli.run(
                "playlist", "create", "A playlist", "song",
                "--auth-file", str(auth_file),
            )
        assert (code, output) == (1, "")
        assert "YTMUSIC_OAUTH_CLIENT_ID" in error
        cli.factory.assert_not_called()

    def test_playlist_loads_oauth_client_from_local_json_path(self, cli, tmp_path):
        auth_file = private_file(tmp_path / "oauth.json")
        client_file = private_file(
            tmp_path / "oauth-client.json",
            json.dumps(
                {
                    "installed": {
                        "client_id": "file-client-id",
                        "client_secret": "file-client-secret",
                    }
                }
            ),
        )
        with patch.dict(
            os.environ,
            {"YTMUSIC_OAUTH_CLIENT_FILE": str(client_file)},
            clear=True,
        ):
            code, output, error = cli.run(
                "playlist", "create", "A playlist", "song",
                "--auth-file", str(auth_file), "--limit", "1",
            )
        assert (code, error) == (0, "")
        assert "Created private playlist" in output
        cli.oauth_factory.assert_called_once()
        assert cli.oauth_factory.call_args.args == (
            "file-client-id",
            "file-client-secret",
        )

    def test_playlist_loads_sibling_oauth_client_without_environment(
        self, cli, tmp_path
    ):
        auth_file = private_file(tmp_path / "oauth.json")
        private_file(
            tmp_path / "oauth-client.json",
            json.dumps(
                {
                    "installed": {
                        "client_id": "sibling-client-id",
                        "client_secret": "sibling-client-secret",
                    }
                }
            ),
        )

        with patch.dict(os.environ, {}, clear=True):
            code, output, error = cli.run(
                "playlist",
                "create",
                "A playlist",
                "song",
                "--auth-file",
                str(auth_file),
                "--limit",
                "1",
            )

        assert (code, error) == (0, "")
        assert "Created private playlist" in output
        assert cli.oauth_factory.call_args.args == (
            "sibling-client-id",
            "sibling-client-secret",
        )

    def test_playlist_uses_auth_file_from_environment_by_default(self, cli, tmp_path):
        auth_file = private_file(tmp_path / "oauth.json")
        with patch.dict(os.environ, {"YTMUSIC_AUTH_FILE": str(auth_file)}):
            code, output, error = cli.run(
                "playlist", "create", "A playlist", "song", "--limit", "1"
            )
        assert (code, error) == (0, "")
        assert "Created private playlist" in output
        cli.youtube_api_factory.assert_called_once_with(
            auth_file,
            cli.oauth_factory.return_value,
            cli.factory.call_args.kwargs["requests_session"],
        )

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission check")
    def test_playlist_rejects_group_readable_oauth_token(self, cli, tmp_path):
        auth_file = tmp_path / "oauth.json"
        auth_file.write_text("{}")
        auth_file.chmod(0o640)
        code, output, error = cli.run(
            "playlist", "create", "A playlist", "song",
            "--auth-file", str(auth_file),
        )
        assert (code, output) == (1, "")
        assert "permissions are too broad" in error
        assert "chmod 600" in error
        cli.factory.assert_not_called()


class TestYouTubeDataApi:
    def response(self, status, payload):
        response = MagicMock()
        response.status_code = status
        response.json.return_value = payload
        return response

    def credentials(self):
        credentials = MagicMock()
        credentials.client_secret = "manifest-signing-secret"
        return credentials

    def test_creates_private_playlist_and_inserts_each_video(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "refresh_token": "refresh-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        session.post.side_effect = [
            self.response(200, {"id": "PLcreated123"}),
            self.response(200, {"id": "item1"}),
            self.response(200, {"id": "item2"}),
        ]
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        playlist_id = api.create_private_playlist(
            "Italiaanse zomeravond", "Warme Italiaanse avondmuziek", [FIRST, SECOND]
        )

        assert playlist_id == "PLcreated123"
        assert session.post.call_count == 3
        create_call, first_item, second_item = session.post.call_args_list
        assert create_call.args[0].endswith("/playlists")
        assert create_call.kwargs["params"] == {"part": "snippet,status"}
        assert create_call.kwargs["json"]["status"]["privacyStatus"] == "private"
        assert [
            first_item.kwargs["json"]["snippet"]["resourceId"]["videoId"],
            second_item.kwargs["json"]["snippet"]["resourceId"]["videoId"],
        ] == [FIRST, SECOND]

    def test_refreshes_expired_token_and_keeps_file_private(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "expired-token",
                    "refresh_token": "refresh-token",
                    "expires_at": 0,
                }
            ),
        )
        credentials = MagicMock()
        credentials.refresh_token.return_value = {
            "access_token": "refreshed-token",
            "expires_in": 3600,
        }
        api = YouTubeDataAPI(auth_file, credentials, MagicMock())

        token = api._access_token()
        saved = json.loads(auth_file.read_text())
        permissions = stat.S_IMODE(auth_file.stat().st_mode)

        assert token == "refreshed-token"
        assert saved["access_token"] == "refreshed-token"
        assert saved["refresh_token"] == "refresh-token"
        assert permissions == 0o600

    def test_api_error_exposes_reason_but_not_raw_message(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        session.post.return_value = self.response(
            403,
            {
                "error": {
                    "message": "raw response details",
                    "errors": [{"reason": "quotaExceeded"}],
                },
            },
        )
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        with pytest.raises(RecommendationError) as raised:
            api.create_private_playlist("A playlist", "Description", [FIRST])

        assert "HTTP 403, reason=quotaExceeded" in str(raised.value)
        assert "raw response details" not in str(raised.value)

    def conflict(self):
        return self.response(
            409, {"error": {"errors": [{"reason": "SERVICE_UNAVAILABLE"}]}}
        )

    def listing(self, video_ids):
        return self.response(
            200,
            {
                "items": [
                    {"snippet": {"resourceId": {"videoId": identifier}}}
                    for identifier in video_ids
                ]
            },
        )

    def valid_auth_file(self, tmp_path):
        return private_file(
            tmp_path / "oauth.json",
            json.dumps({"access_token": "access-token", "expires_at": time.time() + 3600}),
        )

    def test_set_playlist_privacy_keeps_title_and_description(self, tmp_path):
        session = MagicMock()
        session.get.return_value = self.response(
            200,
            {
                "items": [
                    {
                        "snippet": {
                            "title": "Selectie 2",
                            "description": "Mijn selectie",
                            "defaultLanguage": "nl",
                            "publishedAt": "2025-01-01T00:00:00Z",
                        },
                        "status": {"privacyStatus": "private"},
                    }
                ]
            },
        )
        session.put.return_value = self.response(200, {})
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        result = api.set_playlist_privacy("PLselectie02", "unlisted")

        assert result == {
            "playlistId": "PLselectie02",
            "title": "Selectie 2",
            "previousPrivacyStatus": "private",
            "privacyStatus": "unlisted",
            "changed": True,
        }
        assert session.get.call_args.kwargs["params"] == {
            "part": "snippet,status",
            "id": "PLselectie02",
            "maxResults": 1,
        }
        session.put.assert_called_once()
        assert session.put.call_args.kwargs["params"] == {"part": "snippet,status"}
        assert session.put.call_args.kwargs["json"] == {
            "id": "PLselectie02",
            "snippet": {
                "title": "Selectie 2",
                "description": "Mijn selectie",
                "defaultLanguage": "nl",
            },
            "status": {"privacyStatus": "unlisted"},
        }

    def test_set_playlist_privacy_skips_a_playlist_already_in_that_state(
        self, tmp_path
    ):
        session = MagicMock()
        session.get.return_value = self.response(
            200,
            {
                "items": [
                    {
                        "snippet": {"title": "Podcasts"},
                        "status": {"privacyStatus": "unlisted"},
                    }
                ]
            },
        )
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        result = api.set_playlist_privacy("PLpodcasts01", "unlisted")

        assert result["changed"] is False
        session.put.assert_not_called()

    def test_set_playlist_privacy_reports_a_missing_playlist(self, tmp_path):
        session = MagicMock()
        session.get.return_value = self.response(200, {"items": []})
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        with pytest.raises(RecommendationError, match="was not found"):
            api.set_playlist_privacy("PLmissing001", "unlisted")

        session.put.assert_not_called()

    def test_insert_conflict_rechecks_and_retries_an_unapplied_item(self, tmp_path):
        session = MagicMock()
        session.post.side_effect = [
            self.response(200, {"id": "PLcreated123"}),
            self.response(200, {}),
            self.conflict(),
            self.response(200, {}),
        ]
        session.get.return_value = self.listing([FIRST])
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        with patch("yt_mcp.time.sleep") as sleep:
            playlist_id = api.create_private_playlist("Mix", "Description", [FIRST, SECOND])

        assert playlist_id == "PLcreated123"
        assert session.post.call_count == 4
        assert session.post.call_args_list[3].kwargs["json"]["snippet"]["resourceId"][
            "videoId"
        ] == SECOND
        sleep.assert_called_once_with(10)

    def test_insert_conflict_accepts_an_item_that_was_applied(self, tmp_path):
        session = MagicMock()
        session.post.side_effect = [
            self.response(200, {"id": "PLcreated123"}),
            self.response(200, {}),
            self.conflict(),
        ]
        session.get.return_value = self.listing([FIRST, SECOND])
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        with patch("yt_mcp.time.sleep"):
            api.create_private_playlist("Mix", "Description", [FIRST, SECOND])

        assert session.post.call_count == 3

    def test_insert_conflict_stops_with_resume_details_after_the_last_retry(
        self, tmp_path
    ):
        session = MagicMock()
        session.post.side_effect = [
            self.response(200, {"id": "PLcreated123"}),
            *[self.conflict() for _ in range(4)],
        ]
        session.get.return_value = self.listing([])
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        with patch("yt_mcp.time.sleep") as sleep, pytest.raises(
            RecommendationError
        ) as raised:
            api.create_private_playlist("Mix", "Description", [FIRST])

        message = str(raised.value)
        assert "stopped after 0 of 1 planned tracks" in message
        assert f"--auth-file {tmp_path / 'oauth.json'}" in message
        assert "--add-missing" not in message
        assert "HTTP 409, reason=SERVICE_UNAVAILABLE" in message
        assert "yt playlist resume PLcreated123" in message
        assert [call.args[0] for call in sleep.call_args_list] == [10, 30, 60]

    def test_insert_conflict_stops_when_the_playlist_changed(self, tmp_path):
        session = MagicMock()
        session.post.side_effect = [
            self.response(200, {"id": "PLcreated123"}),
            self.conflict(),
        ]
        session.get.return_value = self.listing([SECOND])
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        with patch("yt_mcp.time.sleep"), pytest.raises(RecommendationError) as raised:
            api.create_private_playlist("Mix", "Description", [FIRST])

        assert "changed while retrying" in str(raised.value)
        assert session.post.call_count == 2

    def test_insert_does_not_retry_other_api_errors(self, tmp_path):
        session = MagicMock()
        session.post.side_effect = [
            self.response(200, {"id": "PLcreated123"}),
            self.response(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}),
        ]
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        with patch("yt_mcp.time.sleep") as sleep, pytest.raises(
            RecommendationError, match="quotaExceeded"
        ):
            api.create_private_playlist("Mix", "Description", [FIRST])

        sleep.assert_not_called()
        session.get.assert_not_called()

    def test_401_forces_one_refresh_and_retries(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "locally-valid-token",
                    "refresh_token": "refresh-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        credentials = self.credentials()
        credentials.refresh_token.return_value = {
            "access_token": "refreshed-token",
            "expires_in": 3600,
        }
        session = MagicMock()
        session.post.side_effect = [
            self.response(401, {"error": {}}),
            self.response(200, {"id": "PLcreated123"}),
        ]
        api = YouTubeDataAPI(auth_file, credentials, session)

        playlist = api._post("playlists", "snippet,status", {})

        assert playlist["id"] == "PLcreated123"
        assert session.post.call_count == 2
        credentials.refresh_token.assert_called_once_with("refresh-token")
        assert session.post.call_args_list[1].kwargs["headers"] == {
            "Authorization": "Bearer refreshed-token"
        }

    def test_create_keeps_resume_manifest_after_a_partial_insert(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        session.post.side_effect = [
            self.response(200, {"id": "PLcreated123"}),
            self.response(200, {"id": "item1"}),
            self.response(
                403,
                {"error": {"errors": [{"reason": "quotaExceeded"}]}},
            ),
        ]
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        with pytest.raises(RecommendationError) as raised:
            api.create_private_playlist(
                "S&S: Italiaans", "Description", [FIRST, SECOND, THIRD]
            )

        manifest_path = tmp_path / ".yt-mcp-state" / "PLcreated123.json"
        manifest = json.loads(manifest_path.read_text())
        assert manifest["videoIds"] == [FIRST, SECOND, THIRD]
        assert stat.S_IMODE(manifest_path.stat().st_mode) == 0o600
        assert "stopped after 1 of 3" in str(raised.value)
        assert "yt playlist resume PLcreated123" in str(raised.value)

    def test_create_reports_resume_details_after_a_connection_failure(
        self, tmp_path
    ):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        session.post.side_effect = [
            self.response(200, {"id": "PLcreated123"}),
            self.response(200, {"id": "item1"}),
            Timeout("details must stay private"),
        ]
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        with pytest.raises(RecommendationError) as raised:
            api.create_private_playlist(
                "S&S: Italiaans", "Description", [FIRST, SECOND]
            )

        message = str(raised.value)
        assert "stopped after 1 of 2" in message
        assert "Timeout" in message
        assert "details must stay private" not in message
        assert "yt playlist resume PLcreated123" in message

    @pytest.mark.parametrize(
        "outcome, may_exist",
        [
            (Timeout("details must stay private"), True),
            ((503, {"error": {}}), True),
            ((200, "not a document"), True),
            ((200, {}), True),
            ((403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}), False),
        ],
        ids=["timeout", "server-error", "unreadable", "no-id", "rejected"],
    )
    def test_create_warns_when_the_playlist_may_exist_anyway(
        self, tmp_path, outcome, may_exist
    ):
        session = MagicMock()
        session.post.side_effect = [
            outcome if isinstance(outcome, Exception) else self.response(*outcome)
        ]
        auth_file = self.valid_auth_file(tmp_path)
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        with pytest.raises(RecommendationError) as raised:
            api.create_private_playlist("S&S: Film", "Description", [FIRST])

        message = str(raised.value)
        assert ("may have been created anyway" in message) is may_exist
        assert (f"'yt playlist list --auth-file {auth_file}'" in message) is may_exist
        assert ("list_playlists" in message) is may_exist
        assert "details must stay private" not in message
        assert session.post.call_count == 1

    def test_create_rejects_an_invalid_plan_before_remote_write(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        with pytest.raises(RecommendationError, match="tracks are invalid"):
            api.create_private_playlist("Empty", "Description", [])
        too_many = [f"track{index:06d}" for index in range(MAX_PLAYLIST_TRACKS + 1)]
        with pytest.raises(RecommendationError, match="tracks are invalid"):
            api.create_private_playlist("Too large", "Description", too_many)

        session.post.assert_not_called()

    def test_create_reports_playlist_if_manifest_persistence_fails(
        self, tmp_path
    ):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        session.post.return_value = self.response(200, {"id": "PLcreated123"})
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        with patch.object(
            api,
            "_write_resume_manifest",
            side_effect=OSError("private filesystem detail"),
        ):
            with pytest.raises(RecommendationError) as raised:
                api.create_private_playlist(
                    "S&S: Italiaans", "Description", [FIRST]
                )

        message = str(raised.value)
        assert "Created private playlist PLcreated123" in message
        assert "No tracks were added" in message
        assert "private filesystem detail" not in message
        assert "playlist?list=PLcreated123" in message
        session.post.assert_called_once()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission check")
    def test_create_checks_resume_directory_writability_before_remote_write(
        self, tmp_path
    ):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        state_directory = tmp_path / ".yt-mcp-state"
        state_directory.mkdir(mode=0o500)
        session = MagicMock()
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        try:
            with pytest.raises(RecommendationError, match="not writable"):
                api.create_private_playlist(
                    "S&S: Italiaans", "Description", [FIRST]
                )
        finally:
            state_directory.chmod(0o700)

        session.post.assert_not_called()

    def test_resume_appends_only_manifest_suffix(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        session.get.side_effect = [
            self.response(
                200,
                {
                    "items": [
                        {
                            "id": "PLcreated123",
                            "snippet": {"title": "S&S: Italiaans"},
                            "status": {"privacyStatus": "private"},
                        }
                    ]
                },
            ),
            self.response(
                200,
                {
                    "items": [
                        {
                            "snippet": {
                                "resourceId": {
                                    "kind": "youtube#video",
                                    "videoId": FIRST,
                                }
                            }
                        }
                    ]
                },
            ),
        ]
        session.post.side_effect = [
            self.response(200, {"id": "item2"}),
            self.response(200, {"id": "item3"}),
        ]
        api = YouTubeDataAPI(auth_file, self.credentials(), session)
        api._write_resume_manifest(
            "PLcreated123", "S&S: Italiaans", [FIRST, SECOND, THIRD]
        )

        result = api.resume_private_playlist("PLcreated123")

        assert result == {
            "playlistId": "PLcreated123",
            "title": "S&S: Italiaans",
            "privacyStatus": "PRIVATE",
            "url": "https://music.youtube.com/playlist?list=PLcreated123",
            "requested": 3,
            "previousTrackCount": 1,
            "addedTrackCount": 2,
            "remainingTrackCount": 0,
            "trackCount": 3,
        }
        assert [
            call.kwargs["json"]["snippet"]["resourceId"]["videoId"]
            for call in session.post.call_args_list
        ] == [SECOND, THIRD]

    def playlist_details(self, title, privacy):
        return self.response(
            200,
            {
                "items": [
                    {"snippet": {"title": title}, "status": {"privacyStatus": privacy}}
                ]
            },
        )

    def test_add_playlist_videos_skips_present_and_repeated_videos(self, tmp_path):
        session = MagicMock()
        session.get.side_effect = [
            self.playlist_details("S&S: Klassiek", "unlisted"),
            self.listing([FIRST, "manual00001"]),
        ]
        session.post.side_effect = [self.response(200, {}), self.response(200, {})]
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        result = api.add_playlist_videos(
            "PLklassiek1", [SECOND, FIRST, SECOND, THIRD]
        )

        assert [
            call.kwargs["json"]["snippet"]["resourceId"]["videoId"]
            for call in session.post.call_args_list
        ] == [SECOND, THIRD]
        assert result == {
            "playlistId": "PLklassiek1",
            "title": "S&S: Klassiek",
            "privacyStatus": "UNLISTED",
            "url": "https://music.youtube.com/playlist?list=PLklassiek1",
            "requested": 3,
            "addedTrackCount": 2,
            "trackCount": 4,
        }
        assert not (tmp_path / ".yt-mcp-state").exists()

    def test_add_playlist_videos_stop_names_the_video_and_how_to_continue(
        self, tmp_path
    ):
        session = MagicMock()
        session.get.side_effect = [
            self.playlist_details("S&S: Klassiek", "private"),
            self.listing([FIRST]),
        ]
        session.post.side_effect = [
            self.response(200, {}),
            self.response(404, {"error": {"errors": [{"reason": "videoNotFound"}]}}),
        ]
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)

        with pytest.raises(RecommendationError) as raised:
            api.add_playlist_videos("PLklassiek1", [FIRST, SECOND, THIRD])

        message = str(raised.value)
        assert "stopped after 2 of 3 planned tracks" in message
        assert f"Video {THIRD}: " in message
        assert "reason=videoNotFound" in message
        assert "If this video is gone, leave it out" in message
        assert "After a temporary error or a quota reset, run this again" in message
        assert "yt playlist resume" not in message

    def test_resume_add_missing_keeps_manual_items_and_skips_present_tracks(
        self, tmp_path
    ):
        manual = "manual00001"
        session = MagicMock()
        session.get.side_effect = [
            self.response(
                200,
                {
                    "items": [
                        {
                            "snippet": {"title": "S&S: Muziek"},
                            "status": {"privacyStatus": "private"},
                        }
                    ]
                },
            ),
            self.listing([FIRST, manual, THIRD]),
        ]
        session.post.side_effect = [self.response(200, {}), self.response(200, {})]
        api = YouTubeDataAPI(self.valid_auth_file(tmp_path), self.credentials(), session)
        api._write_resume_manifest(
            "PLcreated123", "S&S: Muziek", [FIRST, SECOND, THIRD, FOURTH]
        )

        result = api.resume_private_playlist("PLcreated123", add_missing=True)

        assert [
            call.kwargs["json"]["snippet"]["resourceId"]["videoId"]
            for call in session.post.call_args_list
        ] == [SECOND, FOURTH]
        assert (
            result["previousTrackCount"],
            result["addedTrackCount"],
            result["remainingTrackCount"],
            result["trackCount"],
        ) == (3, 2, 0, 5)

    def test_resume_add_missing_stop_counts_plan_tracks_and_repeats_options(
        self, tmp_path
    ):
        session = MagicMock()
        session.get.side_effect = [
            self.response(
                200,
                {
                    "items": [
                        {
                            "snippet": {"title": "S&S: Muziek"},
                            "status": {"privacyStatus": "private"},
                        }
                    ]
                },
            ),
            self.listing([FIRST, "manual00001", THIRD]),
        ]
        session.post.side_effect = [
            self.response(200, {}),
            self.response(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}),
        ]
        auth_file = self.valid_auth_file(tmp_path)
        api = YouTubeDataAPI(auth_file, self.credentials(), session)
        api._write_resume_manifest(
            "PLcreated123", "S&S: Muziek", [FIRST, SECOND, THIRD, FOURTH]
        )

        with pytest.raises(RecommendationError) as raised:
            api.resume_private_playlist("PLcreated123", add_missing=True)

        message = str(raised.value)
        assert "stopped after 3 of 4 planned tracks" in message
        assert "reason=quotaExceeded" in message
        assert (
            "'yt playlist resume PLcreated123 --add-missing "
            f"--auth-file {auth_file}'"
        ) in message

    def test_playlist_item_listing_follows_pagination(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        identifiers = [f"track{index:06d}" for index in range(60)]

        def items(video_ids):
            return [
                {"snippet": {"resourceId": {"videoId": identifier}}}
                for identifier in video_ids
            ]

        session = MagicMock()
        session.get.side_effect = [
            self.response(
                200,
                {"items": items(identifiers[:50]), "nextPageToken": "page-2"},
            ),
            self.response(200, {"items": items(identifiers[50:])}),
        ]
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        result = api._playlist_video_ids("PLcreated123")

        assert result == identifiers
        assert session.get.call_args_list[0].kwargs["params"] == {
            "part": "snippet",
            "playlistId": "PLcreated123",
            "maxResults": 50,
        }
        assert session.get.call_args_list[1].kwargs["params"]["pageToken"] == "page-2"

    def test_copy_from_api_skips_private_and_deleted_videos(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps({"access_token": "access-token", "expires_at": time.time() + 3600}),
        )

        def item(identifier, privacy, owner="Alan Sorrenti - Topic"):
            document = {
                "snippet": {
                    "title": f"Song {identifier}",
                    "videoOwnerChannelTitle": owner,
                    "resourceId": {"videoId": identifier},
                }
            }
            if privacy is not None:
                document["status"] = {"privacyStatus": privacy}
            return document

        session = MagicMock()
        session.get.side_effect = [
            self.response(200, {"items": [{"snippet": {"title": "S&S: Muziek"}}]}),
            self.response(
                200,
                {
                    "items": [
                        item(FIRST, "public"),
                        item(SECOND, "private"),
                        item(THIRD, None),
                        item(FOURTH, "unlisted"),
                    ]
                },
            ),
        ]
        api = YouTubeDataAPI(auth_file, self.credentials(), session)
        writer = MagicMock()
        writer.create_private_playlist.return_value = "PLcopy12345"

        result = copy_playlist(api.read_playlist, writer, "PLsource123", None, "Kopie")

        writer.create_private_playlist.assert_called_once_with(
            "S&S: Muziek", "Kopie", [FIRST, FOURTH]
        )
        assert (result["requested"], result["trackCount"]) == (4, 2)
        assert result["tracks"][0]["artists"] == ["Alan Sorrenti"]
        assert session.get.call_args_list[0].kwargs["params"] == {
            "part": "snippet",
            "id": "PLsource123",
            "maxResults": 1,
        }
        assert session.get.call_args_list[1].kwargs["params"] == {
            "part": "snippet,status",
            "playlistId": "PLsource123",
            "maxResults": 50,
        }

    def test_read_playlist_reports_an_invisible_playlist(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps({"access_token": "access-token", "expires_at": time.time() + 3600}),
        )
        session = MagicMock()
        session.get.return_value = self.response(200, {"items": []})
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        with pytest.raises(RecommendationError, match="not visible to the source"):
            api.read_playlist("PLsource123")

    def test_list_playlists_follows_pagination(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps({"access_token": "access-token", "expires_at": time.time() + 3600}),
        )
        session = MagicMock()
        session.get.side_effect = [
            self.response(
                200,
                {
                    "items": [
                        {
                            "id": "PLmuziek123",
                            "snippet": {"title": "S&S: Muziek"},
                            "status": {"privacyStatus": "private"},
                            "contentDetails": {"itemCount": 42},
                        }
                    ],
                    "nextPageToken": "page-2",
                },
            ),
            self.response(
                200,
                {"items": [{"id": "PLliefde123", "snippet": {"title": "Liefde"}}]},
            ),
        ]
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        assert api.list_playlists() == [
            {
                "playlistId": "PLmuziek123",
                "title": "S&S: Muziek",
                "privacyStatus": "private",
                "trackCount": 42,
            },
            {
                "playlistId": "PLliefde123",
                "title": "Liefde",
                "privacyStatus": None,
                "trackCount": None,
            },
        ]
        assert session.get.call_args_list[0].kwargs["params"] == {
            "part": "snippet,status,contentDetails",
            "mine": "true",
            "maxResults": 50,
        }
        assert session.get.call_args_list[1].kwargs["params"]["pageToken"] == "page-2"

    def test_resume_rejects_a_non_prefix_before_writing(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        session.get.side_effect = [
            self.response(
                200,
                {
                    "items": [
                        {
                            "id": "PLcreated123",
                            "snippet": {"title": "S&S: Italiaans"},
                            "status": {"privacyStatus": "private"},
                        }
                    ]
                },
            ),
            self.response(
                200,
                {
                    "items": [
                        {
                            "snippet": {
                                "resourceId": {
                                    "kind": "youtube#video",
                                    "videoId": SECOND,
                                }
                            }
                        }
                    ]
                },
            ),
        ]
        api = YouTubeDataAPI(auth_file, self.credentials(), session)
        api._write_resume_manifest(
            "PLcreated123", "S&S: Italiaans", [FIRST, SECOND]
        )

        with pytest.raises(RecommendationError, match="does not match"):
            api.resume_private_playlist("PLcreated123")

        session.post.assert_not_called()

    def test_resume_requires_local_state_before_network(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        api = YouTubeDataAPI(auth_file, self.credentials(), session)

        with pytest.raises(RecommendationError, match="Playlist resume file"):
            api.resume_private_playlist("PLcreated123")

        session.get.assert_not_called()
        session.post.assert_not_called()

    def test_resume_rejects_a_tampered_manifest_before_network(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        api = YouTubeDataAPI(auth_file, self.credentials(), session)
        manifest_path = api._write_resume_manifest(
            "PLcreated123", "S&S: Italiaans", [FIRST]
        )
        manifest = json.loads(manifest_path.read_text())
        manifest["videoIds"] = [SECOND]
        private_file(manifest_path, json.dumps(manifest))

        with pytest.raises(RecommendationError, match="integrity check"):
            api.resume_private_playlist("PLcreated123")

        session.get.assert_not_called()
        session.post.assert_not_called()

    def test_resume_rejects_a_signed_manifest_above_the_track_limit(
        self, tmp_path
    ):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        api = YouTubeDataAPI(auth_file, self.credentials(), session)
        playlist_id = "PLcreated123"
        video_ids = [f"track{index:06d}" for index in range(MAX_PLAYLIST_TRACKS + 1)]
        manifest = {
            "schemaVersion": 1,
            "playlistId": playlist_id,
            "title": "Too large",
            "privacyStatus": "PRIVATE",
            "videoIds": video_ids,
        }
        manifest["signature"] = api._resume_manifest_signature(manifest)
        state_directory = api._resume_state_directory()
        private_file(
            state_directory / f"{playlist_id}.json", json.dumps(manifest)
        )

        with pytest.raises(RecommendationError, match="unreadable or invalid"):
            api.resume_private_playlist(playlist_id)

        session.get.assert_not_called()
        session.post.assert_not_called()

    def test_resume_already_complete_is_a_no_op(self, tmp_path):
        auth_file = private_file(
            tmp_path / "oauth.json",
            json.dumps(
                {
                    "access_token": "access-token",
                    "expires_at": time.time() + 3600,
                }
            ),
        )
        session = MagicMock()
        session.get.side_effect = [
            self.response(
                200,
                {
                    "items": [
                        {
                            "snippet": {"title": "Complete"},
                            "status": {"privacyStatus": "private"},
                        }
                    ]
                },
            ),
            self.response(
                200,
                {
                    "items": [
                        {
                            "snippet": {
                                "resourceId": {"videoId": FIRST}
                            }
                        }
                    ]
                },
            ),
        ]
        api = YouTubeDataAPI(auth_file, self.credentials(), session)
        api._write_resume_manifest("PLcreated123", "Complete", [FIRST])

        result = api.resume_private_playlist("PLcreated123")

        assert result["previousTrackCount"] == 1
        assert result["addedTrackCount"] == 0
        assert result["remainingTrackCount"] == 0
        session.post.assert_not_called()
