"""Local MCP server for focused YouTube Music discovery and playlist tools."""

import os
import re
from pathlib import Path
from typing import cast

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from typing_extensions import TypedDict

from yt_mcp import (
    RecommendationError,
    api_session,
    create_playlist_from_multi_seed_radio,
    create_playlist_from_radio,
    get_multi_seed_radio as get_multi_seed_radio_results,
    get_radio,
    normalize_playlist_id,
    normalize_seed_queries,
    search_songs as search_song_results,
    youtube_data_client,
)
from ytmusicapi import YTMusic


SERVER_ROOT = Path(__file__).resolve().parent
mcp = MCPServer(
    "YouTube Music Recommender",
    instructions=(
        "Search, radio, and multi-seed radio tools are read-only. "
        "Playlist-creation tools create a new private playlist in the configured "
        "Google account. The resume tool only completes the saved plan for an "
        "existing private playlist. list_playlists and get_playlist read the "
        "configured account's own playlists, private ones included. "
        "add_to_playlist appends songs to an existing playlist and skips songs it "
        "already has. create_playlist creates a new private playlist from chosen "
        "songs. For both, take the IDs from get_playlist or search_songs. Call "
        "write tools only when the user asks."
    ),
)

READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
CREATES_PLAYLIST = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)
UPDATES_PLAYLIST = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)


class TrackResult(TypedDict):
    videoId: str
    title: str
    artists: list[str]
    album: str | None
    duration: str | None
    duration_seconds: int | None
    url: str


class SearchResult(TypedDict):
    tracks: list[TrackResult]


class RadioResult(TypedDict):
    seed: TrackResult
    requested: int
    returned: int
    tracks: list[TrackResult]


class MultiSeedRadioResult(TypedDict):
    seeds: list[TrackResult]
    requested: int
    returned: int
    tracks: list[TrackResult]


class PlaylistResult(TypedDict):
    playlistId: str
    title: str
    privacyStatus: str
    url: str
    seed: TrackResult
    requested: int
    trackCount: int
    tracks: list[TrackResult]


class MultiSeedPlaylistResult(TypedDict):
    playlistId: str
    title: str
    privacyStatus: str
    url: str
    seeds: list[TrackResult]
    requested: int
    trackCount: int
    tracks: list[TrackResult]


class ResumePlaylistResult(TypedDict):
    playlistId: str
    title: str
    privacyStatus: str
    url: str
    requested: int
    previousTrackCount: int
    addedTrackCount: int
    remainingTrackCount: int
    trackCount: int


class PlaylistSummary(TypedDict):
    playlistId: str
    title: str
    privacyStatus: str | None
    trackCount: int | None


class PlaylistListResult(TypedDict):
    playlists: list[PlaylistSummary]


class PlaylistTrack(TypedDict):
    videoId: str
    title: str
    artists: list[str]


class PlaylistTracksResult(TypedDict):
    playlistId: str
    title: str | None
    tracks: list[PlaylistTrack]
    unavailableCount: int


class CreatePlaylistResult(TypedDict):
    playlistId: str
    title: str
    privacyStatus: str
    url: str
    trackCount: int


class AddToPlaylistResult(TypedDict):
    playlistId: str
    title: str
    privacyStatus: str
    url: str
    requested: int
    addedTrackCount: int
    trackCount: int


def _query(value):
    value = value.strip()
    if not value:
        raise ToolError("The song query must not be blank.")
    return value


def _limit(value):
    if not 1 <= value <= 100:
        raise ToolError("limit must be between 1 and 100.")
    return value


def _queries(values):
    try:
        return normalize_seed_queries(values)
    except RecommendationError as error:
        raise ToolError(str(error)) from None


def _playlist_title(value):
    value = value.strip()
    if not value:
        raise ToolError("The playlist title must not be blank.")
    if "<" in value or ">" in value:
        raise ToolError("The playlist title must not contain < or >.")
    return value


def _playlist_id(value):
    try:
        return normalize_playlist_id(value)
    except RecommendationError as error:
        raise ToolError(str(error)) from None


def _is_video_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{11}", value))


def _video_ids(values):
    if not 1 <= len(values) <= 100 or not all(map(_is_video_id, values)):
        raise ToolError("Pass 1 to 100 video IDs of 11 characters each.")
    return values


def _auth_file():
    configured = os.environ.get("YTMUSIC_AUTH_FILE")
    path = Path(configured).expanduser() if configured else SERVER_ROOT / "oauth.json"
    if not path.is_file():
        raise RecommendationError(
            f"Authentication file not found: {path}. Run 'uv run yt auth oauth' first."
        )
    return path


def _request(operation):
    try:
        return operation()
    except (RecommendationError, ValueError) as error:
        raise ToolError(str(error)) from None
    except Exception as error:
        raise ToolError(
            f"YouTube request failed ({type(error).__name__}); check the connection "
            "and retry."
        ) from None


@mcp.tool(title="Search YouTube Music songs", annotations=READ_ONLY)
def search_songs(query: str, limit: int = 5) -> SearchResult:
    """Find songs with IDs, artists, album titles, durations, and links."""
    query = _query(query)
    limit = _limit(limit)

    def run():
        with api_session() as session:
            client = YTMusic(requests_session=session)
            return {"tracks": search_song_results(client, query, limit)}

    return cast(SearchResult, _request(run))


@mcp.tool(title="Get a YouTube Music song radio", annotations=READ_ONLY)
def get_song_radio(query: str, limit: int = 30) -> RadioResult:
    """Get YouTube Music's ordered radio recommendations around the first song match."""
    query = _query(query)
    limit = _limit(limit)

    def run():
        with api_session() as session:
            client = YTMusic(requests_session=session)
            return get_radio(client, query, None, limit)

    return cast(RadioResult, _request(run))


@mcp.tool(title="Mix multiple YouTube Music song radios", annotations=READ_ONLY)
def get_multi_seed_radio(
    queries: list[str], limit: int = 50
) -> MultiSeedRadioResult:
    """Round-robin two to ten song radios into one deduplicated result."""
    queries = _queries(queries)
    limit = _limit(limit)
    if limit < len(queries):
        raise ToolError("limit must be at least the number of seed queries.")

    def run():
        with api_session() as session:
            client = YTMusic(requests_session=session)
            return get_multi_seed_radio_results(client, queries, limit)

    return cast(MultiSeedRadioResult, _request(run))


@mcp.tool(title="Create a private radio playlist", annotations=CREATES_PLAYLIST)
def create_private_radio_playlist(
    title: str,
    query: str,
    description: str = "Created by yt-mcp.",
    limit: int = 30,
) -> PlaylistResult:
    """Create a private playlist from a fresh song-radio queue in the connected account."""
    title = _playlist_title(title)
    query = _query(query)
    limit = _limit(limit)

    def run():
        with api_session() as session:
            playlist_client = youtube_data_client(_auth_file(), session)
            discovery_client = YTMusic(requests_session=session)
            return create_playlist_from_radio(
                discovery_client, playlist_client, title, description, query, limit
            )

    return cast(PlaylistResult, _request(run))


@mcp.tool(title="Create a private multi-seed radio playlist", annotations=CREATES_PLAYLIST)
def create_private_multi_seed_radio_playlist(
    title: str,
    queries: list[str],
    description: str = "Created by yt-mcp.",
    limit: int = 50,
) -> MultiSeedPlaylistResult:
    """Create one private playlist from a fresh two-to-ten-seed radio mix."""
    title = _playlist_title(title)
    queries = _queries(queries)
    limit = _limit(limit)
    if limit < len(queries):
        raise ToolError("limit must be at least the number of seed queries.")

    def run():
        with api_session() as session:
            playlist_client = youtube_data_client(_auth_file(), session)
            discovery_client = YTMusic(requests_session=session)
            return create_playlist_from_multi_seed_radio(
                discovery_client,
                playlist_client,
                title,
                description,
                queries,
                limit,
            )

    return cast(MultiSeedPlaylistResult, _request(run))


@mcp.tool(title="Resume a private yt-mcp playlist", annotations=UPDATES_PLAYLIST)
def resume_private_playlist(playlist_id: str) -> ResumePlaylistResult:
    """Resume one exact saved track plan; do not invoke concurrently."""
    playlist_id = _playlist_id(playlist_id)

    def run():
        with api_session() as session:
            playlist_client = youtube_data_client(_auth_file(), session)
            return playlist_client.resume_private_playlist(playlist_id)

    return cast(ResumePlaylistResult, _request(run))


@mcp.tool(title="List the connected account's playlists", annotations=READ_ONLY)
def list_playlists() -> PlaylistListResult:
    """List the connected account's own playlists with IDs, privacy and track counts."""

    def run():
        with api_session() as session:
            playlist_client = youtube_data_client(_auth_file(), session)
            return {"playlists": playlist_client.list_playlists()}

    return cast(PlaylistListResult, _request(run))


@mcp.tool(title="Read a playlist's songs", annotations=READ_ONLY)
def get_playlist(playlist_id: str) -> PlaylistTracksResult:
    """Read a playlist's available songs in order, using the connected account."""
    playlist_id = _playlist_id(playlist_id)

    def run():
        with api_session() as session:
            playlist_client = youtube_data_client(_auth_file(), session)
            playlist = playlist_client.read_playlist(playlist_id)
        # One track without an ID or title would make the SDK reject the whole result,
        # and add_to_playlist refuses a malformed ID.
        available = [
            track
            for track in playlist["tracks"]
            if track["isAvailable"]
            and _is_video_id(track["videoId"])
            and isinstance(track["title"], str)
        ]
        return {
            "playlistId": playlist_id,
            "title": playlist["title"],
            "tracks": [
                {
                    "videoId": track["videoId"],
                    "title": track["title"],
                    "artists": [artist["name"] for artist in track["artists"]],
                }
                for track in available
            ],
            "unavailableCount": len(playlist["tracks"]) - len(available),
        }

    return cast(PlaylistTracksResult, _request(run))


@mcp.tool(title="Add songs to an existing playlist", annotations=UPDATES_PLAYLIST)
def add_to_playlist(playlist_id: str, video_ids: list[str]) -> AddToPlaylistResult:
    """Append up to 100 songs; skips songs already there. Do not invoke concurrently."""
    playlist_id = _playlist_id(playlist_id)
    video_ids = _video_ids(video_ids)

    def run():
        with api_session() as session:
            playlist_client = youtube_data_client(_auth_file(), session)
            return playlist_client.add_playlist_videos(playlist_id, video_ids)

    return cast(AddToPlaylistResult, _request(run))


@mcp.tool(title="Create a private playlist from songs", annotations=CREATES_PLAYLIST)
def create_playlist(
    title: str, video_ids: list[str], description: str = "Created by yt-mcp."
) -> CreatePlaylistResult:
    """Create a new private playlist with 1 to 100 chosen songs, in the given order.

    If it stops partway, the playlist already exists: do not create it again, but
    finish it with resume_private_playlist, which checks that it is still private
    and unchanged. If no plan was saved, or resuming keeps stopping at a song that
    is gone, check the playlist with list_playlists and get_playlist, then add the
    remaining songs with add_to_playlist.
    """
    title = _playlist_title(title)
    video_ids = list(dict.fromkeys(_video_ids(video_ids)))

    def run():
        with api_session() as session:
            playlist_client = youtube_data_client(_auth_file(), session)
            playlist_id = playlist_client.create_private_playlist(
                title, description, video_ids
            )
        return {
            "playlistId": playlist_id,
            "title": title,
            "privacyStatus": "PRIVATE",
            "url": f"https://music.youtube.com/playlist?list={playlist_id}",
            "trackCount": len(video_ids),
        }

    return cast(CreatePlaylistResult, _request(run))


def main():
    mcp.run()


if __name__ == "__main__":
    main()
