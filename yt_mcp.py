"""Search songs, mix radio queues, and create a private playlist."""

import argparse
import hashlib
import hmac
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
from functools import partial
from pathlib import Path

from requests import Session
from ytmusicapi import OAuthCredentials, YTMusic, setup_oauth


YOUTUBE_DATA_API = "https://www.googleapis.com/youtube/v3"
MIN_SEED_QUERIES = 2
MAX_SEED_QUERIES = 10
RESUME_STATE_DIRECTORY = ".yt-mcp-state"
RESUME_STATE_VERSION = 1
# YouTube caps a playlist at 5,000 items.
MAX_PLAYLIST_TRACKS = 5000
# Seconds to wait before re-checking and retrying an insert rejected with 409,
# which the Data API returns after bursts of inserts.
INSERT_RETRY_DELAYS = (10, 30, 60)
PRIVACY_STATUSES = ("private", "unlisted", "public")


class RecommendationError(Exception):
    """An input or upstream result cannot produce recommendations."""


class YouTubeAPIError(RecommendationError):
    """The YouTube Data API sent an HTTP error status or an unreadable response."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def require_private_file(path, label):
    try:
        file_stat = path.stat()
    except OSError:
        raise RecommendationError(f"{label} not found or unreadable: {path}.") from None
    if not path.is_file():
        raise RecommendationError(f"{label} is not a regular file: {path}.")
    if os.name == "posix" and stat.S_IMODE(file_stat.st_mode) & 0o077:
        raise RecommendationError(
            f"{label} permissions are too broad: {path}. Run 'chmod 600 {path}'."
        )
    return path


def positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def video_id(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        raise argparse.ArgumentTypeError("use an 11-character video ID from search")
    return value


def normalize_playlist_id(value):
    if not isinstance(value, str):
        raise RecommendationError("Playlist ID must be a string.")
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,128}", value):
        raise RecommendationError("Use a playlist ID, not a playlist URL.")
    return value


def playlist_id(value):
    try:
        return normalize_playlist_id(value)
    except RecommendationError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def normalize_album(value):
    """Return the album title from ytmusicapi's object or string shapes."""
    if isinstance(value, dict):
        value = value.get("name")
    return value if isinstance(value, str) and value else None


def normalize_duration_seconds(value, duration):
    """Prefer upstream seconds, otherwise parse a m:ss or h:mm:ss display value."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if not isinstance(duration, str):
        return None
    parts = duration.strip().split(":")
    if not 1 <= len(parts) <= 3 or any(not part.isdigit() for part in parts):
        return None
    return sum(
        int(part) * (60**position) for position, part in enumerate(reversed(parts))
    )


def normalize_tracks(items, limit, exclude=None):
    """Keep playable, unique IDs in upstream order and normalize public metadata."""
    if not isinstance(items, list):
        raise RecommendationError("YouTube Music returned an unexpected track list.")
    if isinstance(exclude, str):
        seen = {exclude}
    else:
        seen = set(exclude or [])
    tracks = []
    for item in items:
        if not isinstance(item, dict):
            continue
        identifier = item.get("videoId")
        if (
            not isinstance(identifier, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{11}", identifier)
            or identifier in seen
            or item.get("isAvailable") is False
        ):
            continue
        seen.add(identifier)
        duration = item.get("duration") or item.get("length")
        if not isinstance(duration, str):
            duration = None
        tracks.append(
            {
                "videoId": identifier,
                "title": item.get("title") or "Unknown title",
                "artists": [
                    artist["name"]
                    for artist in item.get("artists") or []
                    if isinstance(artist, dict) and artist.get("name")
                ],
                "album": normalize_album(item.get("album")),
                "duration": duration,
                "duration_seconds": normalize_duration_seconds(
                    item.get("duration_seconds"), duration
                ),
                "url": f"https://music.youtube.com/watch?v={identifier}",
            }
        )
        if len(tracks) == limit:
            break
    return tracks


def search_songs(client, query, limit):
    tracks = normalize_tracks(client.search(query, filter="songs", limit=limit), limit)
    if not tracks:
        raise RecommendationError("No playable songs found. Try an artist and song title.")
    return tracks


def get_radio(client, query, identifier, limit):
    if query:
        seed = search_songs(client, query, 5)[0]
        identifier = seed["videoId"]
    else:
        seed = normalize_tracks([{"videoId": identifier}], 1)[0]

    queue = client.get_watch_playlist(videoId=identifier, limit=limit + 1, radio=True)
    if not isinstance(queue, dict) or "tracks" not in queue:
        raise RecommendationError("YouTube Music returned an unexpected radio response.")
    items = queue["tracks"]
    if not query and isinstance(items, list):
        seed_items = [
            item for item in items
            if isinstance(item, dict) and item.get("videoId") == identifier
        ]
        seed = next(iter(normalize_tracks(seed_items, 1)), seed)
    tracks = normalize_tracks(items, limit, exclude=identifier)
    if not tracks:
        raise RecommendationError("No radio recommendations returned. Try another song.")
    return {"seed": seed, "requested": limit, "returned": len(tracks), "tracks": tracks}


def normalize_seed_queries(queries):
    """Return two to ten distinct, nonblank seed queries."""
    if (
        not isinstance(queries, list)
        or not MIN_SEED_QUERIES <= len(queries) <= MAX_SEED_QUERIES
    ):
        raise RecommendationError(
            f"Provide between {MIN_SEED_QUERIES} and {MAX_SEED_QUERIES} "
            "seed queries."
        )
    cleaned = []
    for query in queries:
        if not isinstance(query, str) or not query.strip():
            raise RecommendationError("Seed queries must not be blank.")
        cleaned.append(query.strip())
    if len({query.casefold() for query in cleaned}) != len(cleaned):
        raise RecommendationError("Seed queries must not contain duplicates.")
    return cleaned


def mix_radio_tracks(radios, seed_ids, limit):
    """Take one new track per radio per round until the total limit is reached."""
    iterators = [iter(radio) for radio in radios]
    exhausted = [False] * len(iterators)
    seen = set(seed_ids)
    tracks = []

    while len(tracks) < limit:
        added_this_round = False
        for index, iterator in enumerate(iterators):
            if exhausted[index]:
                continue
            for track in iterator:
                identifier = track["videoId"]
                if identifier in seen:
                    continue
                seen.add(identifier)
                tracks.append(track)
                added_this_round = True
                break
            else:
                exhausted[index] = True
            if len(tracks) == limit:
                return tracks
        if not added_this_round:
            break
    return tracks


def get_multi_seed_radio(client, queries, limit):
    """Resolve multiple seeds and fairly mix their YouTube Music radio queues."""
    queries = normalize_seed_queries(queries)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise RecommendationError("limit must be between 1 and 100.")
    if limit < len(queries):
        raise RecommendationError(
            "limit must be at least the number of seed queries."
        )

    seeds = []
    for index, query in enumerate(queries, start=1):
        try:
            seeds.append(search_songs(client, query, 5)[0])
        except RecommendationError as error:
            raise RecommendationError(f"Seed {index}: {error}") from None

    seed_ids = [seed["videoId"] for seed in seeds]
    if len(set(seed_ids)) != len(seed_ids):
        raise RecommendationError(
            "Multiple seed queries resolved to the same song. Use more specific seeds."
        )

    radios = []
    request_limit = limit + len(seed_ids)
    for index, seed in enumerate(seeds, start=1):
        try:
            queue = client.get_watch_playlist(
                videoId=seed["videoId"], limit=request_limit, radio=True
            )
            if not isinstance(queue, dict) or "tracks" not in queue:
                raise RecommendationError(
                    "YouTube Music returned an unexpected radio response."
                )
            tracks = normalize_tracks(queue["tracks"], limit, exclude=seed_ids)
            if not tracks:
                raise RecommendationError(
                    "No radio recommendations returned. Try another song."
                )
            radios.append(tracks)
        except RecommendationError as error:
            raise RecommendationError(f"Seed {index}: {error}") from None

    tracks = mix_radio_tracks(radios, seed_ids, limit)
    if not tracks:
        raise RecommendationError(
            "No unique radio recommendations returned. Try other seeds."
        )
    return {
        "seeds": seeds,
        "requested": limit,
        "returned": len(tracks),
        "tracks": tracks,
    }


def _create_playlist_result(playlist_client, title, description, radio):
    playlist_id = playlist_client.create_private_playlist(
        title, description, [track["videoId"] for track in radio["tracks"]]
    )
    if not isinstance(playlist_id, str) or not playlist_id:
        raise RecommendationError("YouTube Music did not confirm playlist creation.")
    return {
        "playlistId": playlist_id,
        "title": title,
        "privacyStatus": "PRIVATE",
        "url": f"https://music.youtube.com/playlist?list={playlist_id}",
        "requested": radio["requested"],
        "trackCount": radio["returned"],
        "tracks": radio["tracks"],
    }


def create_playlist_from_radio(
    discovery_client, playlist_client, title, description, query, limit
):
    radio = get_radio(discovery_client, query, None, limit)
    return {
        **_create_playlist_result(playlist_client, title, description, radio),
        "seed": radio["seed"],
    }


def create_playlist_from_multi_seed_radio(
    discovery_client, playlist_client, title, description, queries, limit
):
    radio = get_multi_seed_radio(discovery_client, queries, limit)
    return {
        **_create_playlist_result(playlist_client, title, description, radio),
        "seeds": radio["seeds"],
    }


def copy_playlist(read_source, playlist_client, source_id, title, description):
    """Copy the playable tracks of a readable playlist into a new private one."""
    source_id = normalize_playlist_id(source_id)
    try:
        source = read_source(source_id)
    except RecommendationError:
        raise
    except Exception as error:
        raise RecommendationError(
            f"Could not read playlist {source_id} ({type(error).__name__}). Check "
            "the ID, and make the playlist public or unlisted or pass "
            "--source-auth-file."
        ) from None
    if not isinstance(source, dict) or not isinstance(source.get("tracks"), list):
        raise RecommendationError("YouTube Music returned an unexpected playlist.")
    items = source["tracks"]
    tracks = normalize_tracks(items, MAX_PLAYLIST_TRACKS)
    if not tracks:
        raise RecommendationError("The source playlist has no playable tracks.")
    if title is None:
        title = source.get("title")
        if (
            not isinstance(title, str)
            or not title.strip()
            or "<" in title
            or ">" in title
        ):
            raise RecommendationError(
                "The source playlist title cannot be reused; pass --title."
            )
        title = title.strip()
    plan = {"requested": len(items), "returned": len(tracks), "tracks": tracks}
    return {
        **_create_playlist_result(playlist_client, title, description, plan),
        "sourcePlaylistId": source_id,
    }


def _oauth_credentials_from_file(client_path, session):
    client_path = require_private_file(client_path, "OAuth client file")
    try:
        document = json.loads(client_path.read_text(encoding="utf-8"))
        client = document["installed"]
        return OAuthCredentials(
            client["client_id"], client["client_secret"], session=session
        )
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        raise RecommendationError(
            "OAuth client file must contain a readable installed-app Google OAuth "
            "client."
        ) from None


def oauth_credentials_from_env(session, auth_file=None):
    client_file = os.environ.get("YTMUSIC_OAUTH_CLIENT_FILE")
    if client_file:
        return _oauth_credentials_from_file(
            Path(client_file).expanduser(), session
        )

    client_id = os.environ.get("YTMUSIC_OAUTH_CLIENT_ID")
    client_secret = os.environ.get("YTMUSIC_OAUTH_CLIENT_SECRET")
    if client_id or client_secret:
        if not client_id or not client_secret:
            raise RecommendationError(
                "Set both YTMUSIC_OAUTH_CLIENT_ID and YTMUSIC_OAUTH_CLIENT_SECRET."
            )
        return OAuthCredentials(client_id, client_secret, session=session)

    if auth_file is not None:
        sibling_client = Path(auth_file).with_name("oauth-client.json")
        if sibling_client.is_file():
            return _oauth_credentials_from_file(sibling_client, session)

    raise RecommendationError(
        "Place an owner-only oauth-client.json beside the OAuth token, set "
        "YTMUSIC_OAUTH_CLIENT_FILE, or set YTMUSIC_OAUTH_CLIENT_ID and "
        "YTMUSIC_OAUTH_CLIENT_SECRET."
    )


def create_oauth_file(auth_file, session):
    if auth_file.exists():
        raise RecommendationError(
            f"Authentication file already exists: {auth_file}. "
            "Move it first to connect another account."
        )
    if not auth_file.parent.is_dir():
        raise RecommendationError(f"Authentication directory not found: {auth_file.parent}.")

    credentials = oauth_credentials_from_env(session, auth_file)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{auth_file.name}.", dir=auth_file.parent
    )
    os.close(descriptor)
    temporary_file = Path(temporary_name)
    try:
        setup_oauth(
            credentials.client_id,
            credentials.client_secret,
            filepath=str(temporary_file),
            session=session,
            open_browser=True,
        )
        if temporary_file.stat().st_size == 0:
            raise RecommendationError("The OAuth flow did not produce a token file.")
        temporary_file.chmod(0o600)
        temporary_file.replace(auth_file)
    finally:
        temporary_file.unlink(missing_ok=True)


def write_private_json(path, document):
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_file = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(document, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary_file.chmod(0o600)
        temporary_file.replace(path)
    finally:
        temporary_file.unlink(missing_ok=True)


class YouTubeDataAPI:
    """Minimal official YouTube Data API client for private playlist writes."""

    def __init__(self, auth_file, oauth_credentials, session):
        self.auth_file = require_private_file(auth_file, "OAuth token file")
        self.oauth_credentials = oauth_credentials
        self.session = session

    def _access_token(self, force_refresh=False):
        try:
            document = json.loads(self.auth_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise RecommendationError("OAuth token file is unreadable or invalid.") from None
        if not isinstance(document, dict):
            raise RecommendationError("OAuth token file is unreadable or invalid.")

        access_token = document.get("access_token")
        expires_at = document.get("expires_at")
        try:
            expired = float(expires_at) <= time.time() + 60
        except (TypeError, ValueError):
            expired = True

        if (
            not force_refresh
            and not expired
            and isinstance(access_token, str)
            and access_token
        ):
            return access_token

        refresh_token = document.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise RecommendationError("OAuth token is expired and cannot be refreshed.")
        refreshed = self.oauth_credentials.refresh_token(refresh_token)
        if not isinstance(refreshed, dict) or not isinstance(
            refreshed.get("access_token"), str
        ):
            raise RecommendationError("Google did not return a refreshed OAuth token.")

        document.update(refreshed)
        try:
            document["expires_at"] = time.time() + float(refreshed["expires_in"])
        except (KeyError, TypeError, ValueError):
            raise RecommendationError("Google returned an invalid OAuth token lifetime.") from None
        write_private_json(self.auth_file, document)
        return refreshed["access_token"]

    @staticmethod
    def _error_reason(payload):
        if not isinstance(payload, dict):
            return None
        error = payload.get("error")
        if not isinstance(error, dict):
            return None
        errors = error.get("errors")
        if not isinstance(errors, list) or not errors or not isinstance(errors[0], dict):
            return None
        reason = errors[0].get("reason")
        if isinstance(reason, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", reason):
            return reason
        return None

    def _request(self, method, resource, part, params=None, body=None):
        request_params = {"part": part, **(params or {})}
        for attempt in range(2):
            request = getattr(self.session, method)
            request_arguments = {
                "params": request_params,
                "headers": {
                    "Authorization": (
                        f"Bearer {self._access_token(force_refresh=attempt == 1)}"
                    )
                },
            }
            if body is not None:
                request_arguments["json"] = body
            response = request(
                f"{YOUTUBE_DATA_API}/{resource}", **request_arguments
            )
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if response.status_code == 401 and attempt == 0:
                continue
            if response.status_code >= 400:
                reason = self._error_reason(payload)
                suffix = f", reason={reason}" if reason else ""
                raise YouTubeAPIError(
                    "YouTube Data API rejected the request "
                    f"(HTTP {response.status_code}{suffix}).",
                    response.status_code,
                )
            if not isinstance(payload, dict):
                raise YouTubeAPIError(
                    "YouTube Data API returned an unexpected response.",
                    response.status_code,
                )
            return payload
        raise AssertionError("unreachable")

    def _get(self, resource, part, params):
        return self._request("get", resource, part, params=params)

    def _post(self, resource, part, body):
        return self._request("post", resource, part, body=body)

    def _put(self, resource, part, body):
        return self._request("put", resource, part, body=body)

    def set_playlist_privacy(self, playlist_identifier, privacy_status):
        """Change an owned playlist's privacy and keep its title and description."""
        playlist_identifier = normalize_playlist_id(playlist_identifier)
        if privacy_status not in PRIVACY_STATUSES:
            raise RecommendationError(
                f"Privacy must be one of: {', '.join(PRIVACY_STATUSES)}."
            )
        payload = self._get(
            "playlists", "snippet,status", {"id": playlist_identifier, "maxResults": 1}
        )
        items = payload.get("items")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise RecommendationError(
                f"Playlist {playlist_identifier} was not found."
            )
        snippet = items[0].get("snippet")
        status_document = items[0].get("status")
        if not isinstance(snippet, dict) or not isinstance(snippet.get("title"), str):
            raise RecommendationError(
                "YouTube Data API returned unexpected playlist metadata."
            )
        previous = (
            status_document.get("privacyStatus")
            if isinstance(status_document, dict)
            else None
        )
        if previous != privacy_status:
            # An update clears snippet fields it does not repeat, so send them back.
            kept = {
                key: snippet[key]
                for key in ("title", "description", "defaultLanguage")
                if key in snippet
            }
            self._put(
                "playlists",
                "snippet,status",
                {
                    "id": playlist_identifier,
                    "snippet": kept,
                    "status": {"privacyStatus": privacy_status},
                },
            )
        return {
            "playlistId": playlist_identifier,
            "title": snippet["title"],
            "previousPrivacyStatus": previous,
            "privacyStatus": privacy_status,
            "changed": previous != privacy_status,
        }

    def _resume_state_directory(self):
        directory = self.auth_file.parent / RESUME_STATE_DIRECTORY
        temporary_file = None
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink():
                raise OSError
            directory_stat = directory.stat()
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=".write-test-", dir=directory
            )
            os.close(descriptor)
            temporary_file = Path(temporary_name)
            temporary_file.unlink()
        except OSError:
            raise RecommendationError(
                f"Resume state directory is not writable: {directory}."
            ) from None
        finally:
            if temporary_file is not None:
                temporary_file.unlink(missing_ok=True)
        if not directory.is_dir():
            raise RecommendationError(
                f"Resume state path is not a directory: {directory}."
            )
        if os.name == "posix" and stat.S_IMODE(directory_stat.st_mode) & 0o077:
            raise RecommendationError(
                f"Resume state directory permissions are too broad: {directory}. "
                f"Run 'chmod 700 {directory}'."
            )
        return directory

    def _resume_manifest_path(self, playlist_identifier):
        playlist_identifier = normalize_playlist_id(playlist_identifier)
        return self.auth_file.parent / RESUME_STATE_DIRECTORY / (
            f"{playlist_identifier}.json"
        )

    def _resume_manifest_signature(self, document):
        client_secret = getattr(self.oauth_credentials, "client_secret", None)
        if not isinstance(client_secret, str) or not client_secret:
            raise RecommendationError(
                "OAuth client credentials cannot protect playlist resume state."
            )
        payload = json.dumps(
            document,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        signing_key = hashlib.sha256(
            b"yt-mcp playlist resume\0" + client_secret.encode("utf-8")
        ).digest()
        return hmac.new(signing_key, payload, hashlib.sha256).hexdigest()

    @staticmethod
    def _validate_resume_plan(title, video_ids):
        if not isinstance(title, str) or not title:
            raise RecommendationError("Playlist title is missing from resume state.")
        invalid_video_ids = not isinstance(video_ids, list) or any(
            not isinstance(identifier, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{11}", identifier)
            for identifier in video_ids or []
        )
        if (
            invalid_video_ids
            or not 1 <= len(video_ids) <= MAX_PLAYLIST_TRACKS
            or len(set(video_ids)) != len(video_ids)
        ):
            raise RecommendationError("Playlist tracks are invalid for resume state.")
        return list(video_ids)

    def _write_resume_manifest(self, playlist_identifier, title, video_ids):
        playlist_identifier = normalize_playlist_id(playlist_identifier)
        video_ids = self._validate_resume_plan(title, video_ids)
        directory = self._resume_state_directory()
        path = directory / f"{playlist_identifier}.json"
        document = {
            "schemaVersion": RESUME_STATE_VERSION,
            "playlistId": playlist_identifier,
            "title": title,
            "privacyStatus": "PRIVATE",
            "videoIds": video_ids,
        }
        document["signature"] = self._resume_manifest_signature(document)
        write_private_json(path, document)
        return path

    def _load_resume_manifest(self, playlist_identifier):
        playlist_identifier = normalize_playlist_id(playlist_identifier)
        path = self._resume_manifest_path(playlist_identifier)
        try:
            require_private_file(path, "Playlist resume file")
            document = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            raise RecommendationError(
                f"Playlist resume file is unreadable or invalid: {path}."
            ) from None
        if (
            not isinstance(document, dict)
            or document.get("schemaVersion") != RESUME_STATE_VERSION
            or document.get("playlistId") != playlist_identifier
            or not isinstance(document.get("title"), str)
            or not document.get("title")
            or document.get("privacyStatus") != "PRIVATE"
            or not isinstance(document.get("videoIds"), list)
            or not isinstance(document.get("signature"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", document.get("signature", ""))
            or set(document)
            != {
                "schemaVersion",
                "playlistId",
                "title",
                "privacyStatus",
                "videoIds",
                "signature",
            }
        ):
            raise RecommendationError(
                f"Playlist resume file is unreadable or invalid: {path}."
            )
        video_ids = document["videoIds"]
        invalid_video_ids = any(
            not isinstance(identifier, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{11}", identifier)
            for identifier in video_ids
        )
        if invalid_video_ids or len(set(video_ids)) != len(video_ids):
            raise RecommendationError(
                f"Playlist resume file is unreadable or invalid: {path}."
            )
        if not 1 <= len(video_ids) <= MAX_PLAYLIST_TRACKS:
            raise RecommendationError(
                f"Playlist resume file is unreadable or invalid: {path}."
            )
        signed_document = {key: value for key, value in document.items() if key != "signature"}
        expected_signature = self._resume_manifest_signature(signed_document)
        if not hmac.compare_digest(document["signature"], expected_signature):
            raise RecommendationError(
                f"Playlist resume file failed its integrity check: {path}."
            )
        return document

    def _playlist_metadata(self, playlist_identifier, require_private=True):
        payload = self._get(
            "playlists",
            "snippet,status",
            {"id": playlist_identifier, "maxResults": 1},
        )
        items = payload.get("items")
        if (
            not isinstance(items, list)
            or len(items) != 1
            or not isinstance(items[0], dict)
        ):
            raise RecommendationError(
                "The playlist was not found in the connected YouTube account."
            )
        playlist = items[0]
        snippet = playlist.get("snippet")
        status_document = playlist.get("status")
        if not isinstance(snippet, dict) or not isinstance(status_document, dict):
            raise RecommendationError(
                "YouTube Data API returned unexpected playlist metadata."
            )
        title = snippet.get("title")
        privacy_status = status_document.get("privacyStatus")
        if (
            not isinstance(title, str)
            or not title
            or privacy_status not in PRIVACY_STATUSES
        ):
            raise RecommendationError(
                "YouTube Data API returned unexpected playlist metadata."
            )
        if require_private and privacy_status != "private":
            raise RecommendationError(
                "Refusing to resume a playlist that is not private."
            )
        return {"title": title, "privacyStatus": privacy_status.upper()}

    def _paged_items(self, resource, part, params):
        page_token = None
        seen_page_tokens = set()
        while True:
            page_params = {**params, "maxResults": 50}
            if page_token is not None:
                page_params["pageToken"] = page_token
            payload = self._get(resource, part, page_params)
            items = payload.get("items")
            if not isinstance(items, list):
                raise RecommendationError(
                    f"YouTube Data API returned an unexpected {resource} list."
                )
            for item in items:
                if not isinstance(item, dict):
                    raise RecommendationError(
                        f"YouTube Data API returned an unexpected {resource} item."
                    )
                yield item
            page_token = payload.get("nextPageToken")
            if page_token is None:
                return
            if (
                not isinstance(page_token, str)
                or not page_token
                or page_token in seen_page_tokens
            ):
                raise RecommendationError(
                    f"YouTube Data API returned invalid {resource} pagination."
                )
            seen_page_tokens.add(page_token)

    def _playlist_video_ids(self, playlist_identifier):
        video_ids = []
        for item in self._paged_items(
            "playlistItems", "snippet", {"playlistId": playlist_identifier}
        ):
            snippet = item.get("snippet")
            resource = snippet.get("resourceId") if isinstance(snippet, dict) else None
            identifier = resource.get("videoId") if isinstance(resource, dict) else None
            if not isinstance(identifier, str) or not re.fullmatch(
                r"[A-Za-z0-9_-]{11}", identifier
            ):
                raise RecommendationError(
                    "YouTube Data API returned an unexpected playlist item."
                )
            video_ids.append(identifier)
        return video_ids

    def list_playlists(self):
        """List the connected account's own playlists."""
        playlists = []
        for item in self._paged_items(
            "playlists", "snippet,status,contentDetails", {"mine": "true"}
        ):
            snippet = item.get("snippet")
            title = snippet.get("title") if isinstance(snippet, dict) else None
            identifier = item.get("id")
            if not isinstance(identifier, str) or not isinstance(title, str):
                raise RecommendationError(
                    "YouTube Data API returned unexpected playlist metadata."
                )
            status_document = item.get("status")
            details = item.get("contentDetails")
            playlists.append(
                {
                    "playlistId": identifier,
                    "title": title,
                    "privacyStatus": (
                        status_document.get("privacyStatus")
                        if isinstance(status_document, dict)
                        else None
                    ),
                    "trackCount": (
                        details.get("itemCount") if isinstance(details, dict) else None
                    ),
                }
            )
        return playlists

    def read_playlist(self, playlist_identifier):
        """Read a playlist the account can see, in ytmusicapi's get_playlist shape."""
        payload = self._get(
            "playlists", "snippet", {"id": playlist_identifier, "maxResults": 1}
        )
        items = payload.get("items")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise RecommendationError(
                f"Playlist {playlist_identifier} was not found or is not visible to "
                "the source account."
            )
        snippet = items[0].get("snippet")
        tracks = []
        for item in self._paged_items(
            "playlistItems", "snippet,status", {"playlistId": playlist_identifier}
        ):
            item_snippet = item.get("snippet")
            if not isinstance(item_snippet, dict):
                continue
            resource = item_snippet.get("resourceId")
            status_document = item.get("status")
            owner = item_snippet.get("videoOwnerChannelTitle")
            tracks.append(
                {
                    "videoId": resource.get("videoId") if isinstance(resource, dict) else None,
                    "title": item_snippet.get("title"),
                    "artists": (
                        [{"name": owner.removesuffix(" - Topic")}]
                        if isinstance(owner, str) and owner
                        else []
                    ),
                    # Deleted and private videos cannot be inserted elsewhere.
                    "isAvailable": isinstance(status_document, dict)
                    and status_document.get("privacyStatus") in {"public", "unlisted"},
                }
            )
        return {
            "title": snippet.get("title") if isinstance(snippet, dict) else None,
            "tracks": tracks,
        }

    def _insert_playlist_item(self, playlist_identifier, expected_ids, identifier):
        """Insert one item; after a 409, re-check the playlist before retrying."""
        body = {
            "snippet": {
                "playlistId": playlist_identifier,
                "resourceId": {"kind": "youtube#video", "videoId": identifier},
            }
        }
        for delay in (*INSERT_RETRY_DELAYS, None):
            try:
                self._post("playlistItems", "snippet", body)
                return
            except YouTubeAPIError as error:
                if error.status != 409 or delay is None:
                    raise
            time.sleep(delay)
            current_ids = self._playlist_video_ids(playlist_identifier)
            if current_ids == [*expected_ids, identifier]:
                return
            if current_ids != expected_ids:
                raise RecommendationError(
                    "The playlist changed while retrying a rejected insert."
                )

    def _may_exist_hint(self):
        """Say how to check an unclear create with the same account."""
        return (
            "The playlist may have been created anyway: look for it with 'yt playlist "
            f"list --auth-file {shlex.quote(str(self.auth_file))}' or list_playlists "
            "before creating it again."
        )

    def _resume_hint(self, playlist_identifier, add_missing=False):
        """Name the CLI command that continues a write with the same account."""
        option = " --add-missing" if add_missing else ""
        return (
            f"Resume with 'yt playlist resume {playlist_identifier}{option} "
            f"--auth-file {shlex.quote(str(self.auth_file))}'."
        )

    def _insert_playlist_items(
        self,
        playlist_identifier,
        existing_ids,
        video_ids,
        requested_count,
        continue_hint,
    ):
        """Insert the missing plan tracks; requested_count is the plan size."""
        expected_ids = list(existing_ids)
        added = 0
        for identifier in video_ids:
            try:
                self._insert_playlist_item(
                    playlist_identifier, expected_ids, identifier
                )
            except Exception as error:
                if isinstance(error, RecommendationError):
                    detail = str(error)
                else:
                    detail = (
                        f"YouTube request failed ({type(error).__name__}); check "
                        "the connection."
                    )
                # Count plan tracks only, not items added to the playlist by hand.
                planned_count = requested_count - len(video_ids) + added
                url = (
                    "https://music.youtube.com/playlist?list="
                    f"{playlist_identifier}"
                )
                raise RecommendationError(
                    f"Playlist {playlist_identifier} stopped after {planned_count} of "
                    f"{requested_count} planned tracks. Video {identifier}: {detail} "
                    f"{continue_hint} Playlist: {url}"
                ) from None
            expected_ids.append(identifier)
            added += 1
        return added

    def create_private_playlist(self, title, description, video_ids):
        video_ids = self._validate_resume_plan(title, video_ids)
        self._resume_state_directory()
        self._resume_manifest_signature({})
        try:
            playlist = self._post(
                "playlists",
                "snippet,status",
                {
                    "snippet": {"title": title, "description": description},
                    "status": {"privacyStatus": "private"},
                },
            )
        except RecommendationError as error:
            # Only a 4xx status or a local token error means nothing was created.
            if not isinstance(error, YouTubeAPIError) or 400 <= error.status < 500:
                raise
            raise RecommendationError(f"{error} {self._may_exist_hint()}") from None
        except Exception as error:
            raise RecommendationError(
                f"YouTube request failed ({type(error).__name__}). "
                f"{self._may_exist_hint()}"
            ) from None
        playlist_id = playlist.get("id")
        if (
            not isinstance(playlist_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{10,128}", playlist_id)
        ):
            raise RecommendationError(
                "YouTube Data API did not confirm playlist creation. "
                f"{self._may_exist_hint()}"
            )
        try:
            self._write_resume_manifest(playlist_id, title, video_ids)
        except (RecommendationError, OSError) as error:
            url = f"https://music.youtube.com/playlist?list={playlist_id}"
            detail = (
                str(error)
                if isinstance(error, RecommendationError)
                else "The local resume-state write failed."
            )
            raise RecommendationError(
                f"Created private playlist {playlist_id}, but could not save its "
                f"resume state. No tracks were added. {detail} Playlist: {url}"
            ) from None
        self._insert_playlist_items(
            playlist_id, [], video_ids, len(video_ids), self._resume_hint(playlist_id)
        )
        return playlist_id

    def add_playlist_videos(self, playlist_identifier, video_ids):
        """Append the videos that an existing playlist does not hold yet."""
        playlist_identifier = normalize_playlist_id(playlist_identifier)
        video_ids = list(dict.fromkeys(video_ids))
        metadata = self._playlist_metadata(playlist_identifier, require_private=False)
        current_ids = self._playlist_video_ids(playlist_identifier)
        present = set(current_ids)
        added_count = self._insert_playlist_items(
            playlist_identifier,
            current_ids,
            [identifier for identifier in video_ids if identifier not in present],
            len(video_ids),
            "If this video is gone, leave it out to add the rest. After a temporary "
            "error or a quota reset, run this again.",
        )
        return {
            "playlistId": playlist_identifier,
            **metadata,
            "url": f"https://music.youtube.com/playlist?list={playlist_identifier}",
            "requested": len(video_ids),
            "addedTrackCount": added_count,
            "trackCount": len(current_ids) + added_count,
        }

    def resume_private_playlist(self, playlist_identifier, add_missing=False):
        """Append the rest of the saved plan.

        By default the playlist must still start with the plan. With
        add_missing, append every plan track not yet in the playlist and keep
        items added by hand; tracks already present are never added again.
        """
        playlist_identifier = normalize_playlist_id(playlist_identifier)
        manifest = self._load_resume_manifest(playlist_identifier)
        metadata = self._playlist_metadata(playlist_identifier)
        current_ids = self._playlist_video_ids(playlist_identifier)
        target_ids = manifest["videoIds"]
        if add_missing:
            present = set(current_ids)
            remaining_ids = [
                identifier for identifier in target_ids if identifier not in present
            ]
        elif (
            len(current_ids) > len(target_ids)
            or current_ids != target_ids[: len(current_ids)]
        ):
            raise RecommendationError(
                "The current playlist does not match its saved resume plan; "
                "no tracks were added. Use --add-missing to add only the plan "
                "tracks that are missing and keep other items."
            )
        else:
            remaining_ids = target_ids[len(current_ids) :]
        added_count = self._insert_playlist_items(
            playlist_identifier,
            current_ids,
            remaining_ids,
            len(target_ids),
            self._resume_hint(playlist_identifier, add_missing),
        )
        track_count = len(current_ids) + added_count
        return {
            "playlistId": playlist_identifier,
            "title": metadata["title"],
            "privacyStatus": metadata["privacyStatus"],
            "url": (
                "https://music.youtube.com/playlist?list="
                f"{playlist_identifier}"
            ),
            "requested": len(target_ids),
            "previousTrackCount": len(current_ids),
            "addedTrackCount": added_count,
            "remainingTrackCount": len(remaining_ids) - added_count,
            "trackCount": track_count,
        }


def youtube_data_client(auth_file, session):
    require_private_file(auth_file, "OAuth token file")
    return YouTubeDataAPI(
        auth_file, oauth_credentials_from_env(session, auth_file), session
    )


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    default_auth_file = os.environ.get("YTMUSIC_AUTH_FILE", "oauth.json")
    search = commands.add_parser("search", help="find songs and their video IDs")
    search.add_argument("query", help="artist and song title")
    radio = commands.add_parser("radio", help="get recommendations around one song")
    radio.add_argument("query", nargs="?", help="artist and song title; uses the first match")
    radio.add_argument("--video-id", type=video_id, help="use a specific song ID from search")
    radio_mix = commands.add_parser(
        "radio-mix", help="mix recommendations from two to ten songs"
    )
    radio_mix.add_argument(
        "queries", nargs="+", metavar="QUERY", help="artist and song title"
    )
    auth = commands.add_parser("auth", help="connect a Google account using OAuth")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    oauth = auth_commands.add_parser("oauth", help="create a local OAuth token")
    oauth.add_argument(
        "--auth-file",
        default=default_auth_file,
        help="OAuth token file to create (default: YTMUSIC_AUTH_FILE or oauth.json)",
    )
    playlist = commands.add_parser("playlist", help="manage authenticated playlists")
    playlist_commands = playlist.add_subparsers(dest="playlist_command", required=True)
    create = playlist_commands.add_parser(
        "create", help="create a private playlist from song radio"
    )
    create.add_argument("title", help="playlist title")
    create.add_argument("query", help="artist and song title used as the radio seed")
    create_mix = playlist_commands.add_parser(
        "create-mix", help="create a private playlist from two to ten song radios"
    )
    create_mix.add_argument("title", help="playlist title")
    create_mix.add_argument(
        "queries", nargs="+", metavar="QUERY", help="artist and song title"
    )
    resume = playlist_commands.add_parser(
        "resume", help="resume a partially populated yt-mcp playlist"
    )
    resume.add_argument("playlist_id", type=playlist_id, help="YouTube playlist ID")
    resume.add_argument(
        "--add-missing",
        action="store_true",
        help="add plan tracks missing from the playlist and keep items added by "
        "hand (default: the playlist must still start with the plan)",
    )
    add_command = playlist_commands.add_parser(
        "add", help="add songs to an existing playlist; skips songs it already has"
    )
    add_command.add_argument(
        "playlist_id", type=playlist_id, help="playlist ID from 'yt playlist list'"
    )
    add_command.add_argument(
        "video_ids",
        nargs="+",
        type=video_id,
        metavar="VIDEO_ID",
        help="song IDs from 'yt search'; put -- before the playlist ID when a "
        "song ID starts with a hyphen",
    )
    list_command = playlist_commands.add_parser(
        "list", help="list the connected account's playlists and their IDs"
    )
    privacy_command = playlist_commands.add_parser(
        "privacy", help="set the privacy of the connected account's playlists"
    )
    privacy_command.add_argument("privacy_status", choices=PRIVACY_STATUSES)
    privacy_command.add_argument(
        "playlist_ids",
        nargs="+",
        type=playlist_id,
        metavar="PLAYLIST_ID",
        help="playlist IDs from 'yt playlist list'",
    )
    copy_command = playlist_commands.add_parser(
        "copy", help="copy a playlist into a new private playlist"
    )
    copy_command.add_argument(
        "source_playlist_id", type=playlist_id, help="YouTube playlist ID to copy"
    )
    copy_command.add_argument(
        "--source-auth-file",
        help="OAuth token file of the source account; reads private playlists "
        "(default: read anonymously, which needs a public or unlisted source)",
    )
    copy_command.add_argument(
        "--title", help="playlist title (default: the source playlist title)"
    )
    copy_command.add_argument(
        "--description", default="Copied by yt-mcp.", help="playlist description"
    )
    for command, default in ((search, 5), (radio, 30), (radio_mix, 50)):
        command.add_argument("--limit", type=positive_int, default=default,
                             help=f"maximum results (default: {default})")
        command.add_argument("--json", action="store_true", help="write JSON to stdout")
    for command, default in ((create, 30), (create_mix, 50)):
        command.add_argument(
            "--description", default="Created by yt-mcp.", help="playlist description"
        )
        command.add_argument(
            "--auth-file",
            default=default_auth_file,
            help="Google OAuth token file (default: YTMUSIC_AUTH_FILE or oauth.json)",
        )
        command.add_argument(
            "--limit",
            type=positive_int,
            default=default,
            help=f"maximum tracks (default: {default})",
        )
        command.add_argument("--json", action="store_true", help="write JSON to stdout")
    for command in (resume, add_command, list_command, privacy_command, copy_command):
        command.add_argument(
            "--auth-file",
            default=default_auth_file,
            help="Google OAuth token file (default: YTMUSIC_AUTH_FILE or oauth.json)",
        )
        command.add_argument("--json", action="store_true", help="write JSON to stdout")
    return parser


def track_label(track):
    artists = ", ".join(track["artists"]) or "Unknown artist"
    return f"{artists} — {track['title']}"


def api_session():
    session = Session()
    session.trust_env = False
    session.request = partial(session.request, timeout=30)
    return session


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "query", None) is not None:
        args.query = args.query.strip()
        if not args.query:
            parser.error("the search query must not be blank")
    if args.command == "radio" and bool(args.query) == bool(args.video_id):
        parser.error("provide either a song query or --video-id")
    is_multi_seed = args.command == "radio-mix" or (
        args.command == "playlist" and args.playlist_command == "create-mix"
    )
    uses_bounded_track_plan = args.command == "radio-mix" or (
        args.command == "playlist"
        and args.playlist_command in {"create", "create-mix"}
    )
    if uses_bounded_track_plan and args.limit > 100:
        parser.error("limit must be between 1 and 100")
    if is_multi_seed:
        try:
            args.queries = normalize_seed_queries(args.queries)
        except RecommendationError as error:
            parser.error(str(error))
        if args.limit < len(args.queries):
            parser.error("limit must be at least the number of seed queries")
    auth_file = None
    if args.command in {"auth", "playlist"}:
        auth_file = Path(args.auth_file).expanduser()
    if args.command == "playlist":
        if getattr(args, "title", None) is not None:
            args.title = args.title.strip()
            if not args.title:
                parser.error("the playlist title must not be blank")
            if "<" in args.title or ">" in args.title:
                parser.error("the playlist title must not contain < or >")
        source_auth_file = None
        if getattr(args, "source_auth_file", None):
            source_auth_file = Path(args.source_auth_file).expanduser()
        for required_file in filter(None, (auth_file, source_auth_file)):
            if not required_file.is_file():
                print(
                    f"Error: Authentication file not found: {required_file}. "
                    "Run 'uv run yt auth oauth' first.",
                    file=sys.stderr,
                )
                return 1

    try:
        with api_session() as session:
            if args.command == "auth":
                create_oauth_file(auth_file, session)
                print(f"OAuth token saved to {auth_file} with owner-only permissions.")
                return 0
            playlist_client = None
            if args.command == "playlist":
                playlist_client = youtube_data_client(auth_file, session)
            if args.command == "playlist" and args.playlist_command == "resume":
                result = playlist_client.resume_private_playlist(
                    args.playlist_id, add_missing=args.add_missing
                )
                client = None
            elif args.command == "playlist" and args.playlist_command == "add":
                result = playlist_client.add_playlist_videos(
                    args.playlist_id, args.video_ids
                )
                client = None
            elif args.command == "playlist" and args.playlist_command == "list":
                result = {"playlists": playlist_client.list_playlists()}
                client = None
            elif args.command == "playlist" and args.playlist_command == "privacy":
                changes = []
                for identifier in args.playlist_ids:
                    try:
                        changes.append(
                            playlist_client.set_playlist_privacy(
                                identifier, args.privacy_status
                            )
                        )
                    except RecommendationError as error:
                        done = [
                            change["playlistId"]
                            for change in changes
                            if change["changed"]
                        ]
                        raise RecommendationError(
                            f"Stopped at playlist {identifier}: {error} "
                            f"Already changed: {', '.join(done) or 'none'}."
                        ) from None
                result = {"playlists": changes}
                client = None
            else:
                client = YTMusic(requests_session=session)
            if args.command == "search":
                result = {"tracks": search_songs(client, args.query, args.limit)}
            elif args.command == "radio":
                result = get_radio(client, args.query, args.video_id, args.limit)
            elif args.command == "radio-mix":
                result = get_multi_seed_radio(client, args.queries, args.limit)
            elif args.command == "playlist" and args.playlist_command == "create":
                result = create_playlist_from_radio(
                    client,
                    playlist_client,
                    args.title,
                    args.description,
                    args.query,
                    args.limit,
                )
            elif args.command == "playlist" and args.playlist_command == "create-mix":
                result = create_playlist_from_multi_seed_radio(
                    client,
                    playlist_client,
                    args.title,
                    args.description,
                    args.queries,
                    args.limit,
                )
            elif args.command == "playlist" and args.playlist_command == "copy":
                if source_auth_file is not None:
                    read_source = youtube_data_client(
                        source_auth_file, session
                    ).read_playlist
                else:
                    read_source = partial(client.get_playlist, limit=None)
                result = copy_playlist(
                    read_source,
                    playlist_client,
                    args.source_playlist_id,
                    args.title,
                    args.description,
                )
    except RecommendationError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        # Keep raw responses, request headers, and OAuth details out of terminal output.
        print(
            f"Error: YouTube request failed ({type(error).__name__}). "
            "Check your connection and retry.",
            file=sys.stderr,
        )
        return 1

    if args.command in {"radio", "radio-mix"} and result["returned"] < args.limit:
        print(
            f"Warning: returned {result['returned']} of {args.limit} requested "
            "recommendations after filtering the radio queue.",
            file=sys.stderr,
        )
    if (
        args.command == "playlist"
        and args.playlist_command in {"create", "create-mix"}
        and result["trackCount"] < args.limit
    ):
        print(
            f"Warning: created the playlist with {result['trackCount']} of "
            f"{args.limit} requested tracks after filtering the radio queue.",
            file=sys.stderr,
        )
    if (
        args.command == "playlist"
        and args.playlist_command == "copy"
        and result["trackCount"] < result["requested"]
    ):
        print(
            f"Warning: copied {result['trackCount']} of {result['requested']} "
            "source items; skipped unavailable or duplicate tracks.",
            file=sys.stderr,
        )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if args.command == "radio":
            print(f"Seed: {track_label(result['seed'])} [{result['seed']['videoId']}]")
            print(f"{result['returned']} recommendations\n")
        if args.command == "radio-mix":
            print("Seeds:")
            for index, seed in enumerate(result["seeds"], 1):
                print(f"  {index}. {track_label(seed)} [{seed['videoId']}]")
            print(f"{result['returned']} mixed recommendations\n")
        if args.command == "playlist" and args.playlist_command == "list":
            for playlist in result["playlists"]:
                count = playlist["trackCount"]
                print(
                    f"{playlist['playlistId']}  {playlist['privacyStatus'] or '?':<9}"
                    f"{'?' if count is None else count:>5}  {playlist['title']}"
                )
        elif args.command == "playlist" and args.playlist_command == "privacy":
            for change in result["playlists"]:
                previous = change["previousPrivacyStatus"] or "?"
                state = (
                    f"{previous} -> {change['privacyStatus']}"
                    if change["changed"]
                    else f"already {change['privacyStatus']}"
                )
                print(f"{change['playlistId']}  {state}  {change['title']}")
        elif args.command == "playlist" and args.playlist_command == "add":
            print(f"Updated playlist: {result['title']}")
            print(
                f"{result['addedTrackCount']} added; "
                f"{result['requested'] - result['addedTrackCount']} already present; "
                f"{result['trackCount']} tracks"
            )
            print(result["url"])
        elif args.command == "playlist":
            action = "Resumed" if args.playlist_command == "resume" else "Created"
            print(f"{action} private playlist: {result['title']}")
            if args.playlist_command == "resume":
                planned = result["requested"] - result["remainingTrackCount"]
                other = result["trackCount"] - planned
                print(
                    f"{result['addedTrackCount']} added; "
                    f"{planned}/{result['requested']} planned tracks"
                    + (f", plus {other} other items" if other else "")
                )
            else:
                print(f"{result['trackCount']} tracks")
            print(result["url"])
            if args.playlist_command == "create":
                print(
                    f"Seed: {track_label(result['seed'])} "
                    f"[{result['seed']['videoId']}]"
                )
            elif args.playlist_command == "create-mix":
                print("Seeds:")
                for index, seed in enumerate(result["seeds"], 1):
                    print(f"  {index}. {track_label(seed)} [{seed['videoId']}]")
            elif args.playlist_command == "copy":
                print(f"Source: {result['sourcePlaylistId']}")
        else:
            for index, track in enumerate(result["tracks"], 1):
                duration = f" ({track['duration']})" if track["duration"] else ""
                print(f"{index:2}. {track_label(track)}{duration} [{track['videoId']}]")
                print(f"    {track['url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
