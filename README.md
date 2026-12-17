# yt-mcp

[![M8ven Score](https://m8ven.ai/badge/mcp/stevenmichiels/yt-mcp)](https://m8ven.ai/mcp/stevenmichiels/yt-mcp)

A small Python CLI and MCP server I built to create YouTube Music radio mixes
and private playlists from multiple seed songs.

I wanted something YouTube Music itself did not give me easily: start from
several songs that define a mood, merge their radio queues, remove duplicates,
and turn the result into a playlist I can actually keep.

What started as a recommendation problem quickly became an engineering problem
around safe writes and recovery: OAuth, resumable playlist creation,
deterministic mixing, validation, and explicit read/write boundaries.

## How It Works

```mermaid
flowchart TD
    U[User or agent] --> E[yt CLI or yt-mcp]
    E --> O{Operation}
    O -->|Search| S[Search YouTube Music]
    O -->|Single-seed radio| R[Fetch song-radio queue]
    O -->|Multi-seed radio| M[Fetch queues and round-robin mix]
    S --> N[Normalize track metadata]
    R --> N
    M --> N
    N --> T[Structured CLI or MCP result]

    O -->|Create playlist| C[Build fresh radio or mix and exact track plan]
    C --> P[Create private playlist and save resumable state]
    P --> I[Insert planned tracks]
    O -->|Resume| L[Load saved plan and verify remote prefix]
    L --> I
    A[Google OAuth] -. authorizes .-> P
    A -. authorizes .-> L
    A -. authorizes .-> I
```

## Features

- Search YouTube Music without authentication
- Build a radio queue from one song
- Mix radio queues from two to ten seed songs
- Create private playlists
- Resume interrupted playlist creation
- Use the same functionality through MCP

## Quick Start

Requires Python 3.10+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --locked
```

```sh
uv run --locked yt search "Alan Sorrenti Figli delle stelle"
uv run --locked yt radio "Alan Sorrenti Figli delle stelle" --limit 30
uv run --locked yt radio-mix \
  "Tourist LeMC Adem" \
  "Brihang Steentje" \
  "Yong Yello Luchtkasteel" \
  --limit 50
```

`radio` uses the first playable search result and reports the selected seed.
Pass `--video-id VIDEO_ID` to select a specific recording, or `--json` for
structured output.

## How Radio Mixing Works

`radio-mix`:

1. Resolves every query to a playable seed.
2. Fetches one ordered radio queue per seed.
3. Takes one new track from each queue in seed order, then repeats.
4. Removes all seed songs and duplicate video IDs across queues.
5. Stops at the total `--limit` (default 50, maximum 100).

For fixed input queues, mixing is deterministic. YouTube Music can return
different queues between calls, and exhausted queues produce a shortfall rather
than filler tracks. Search and radio remain anonymous and never change an
account.

## Creating Playlists

Playlist writes use Google OAuth and the official YouTube Data API. Create a
Google OAuth client of type **TVs and Limited Input devices**, save it as
`oauth-client.json`, and authorize the account:

```sh
chmod 600 oauth-client.json
uv run --locked yt auth oauth
```

Then create a private playlist from a fresh multi-seed mix:

```sh
uv run --locked yt playlist create-mix "Belgian evening" \
  "Tourist LeMC Adem" \
  "Brihang Steentje" \
  --description "Warm Belgian mix" \
  --limit 50
```

Before inserting the first track, the command saves the exact write plan in an
owner-only state file. If insertion is interrupted, resume the same playlist:

```sh
uv run --locked yt playlist resume PLAYLIST_ID
```

Resume verifies that the remote playlist is still private and matches the
expected prefix before appending only the missing tracks. Completed retries are
no-ops; concurrent resumes for the same playlist are not supported. If tracks
were added to the playlist by hand, `--add-missing` appends only the planned
tracks that are not in the playlist yet and keeps the other items.

### Copying a Playlist

Copy a playlist, for example one from another account, into a new private
playlist in the connected account. List the source account's playlists to find
the ID, then copy with both tokens:

```sh
uv run --locked yt playlist list --auth-file source/oauth.json
uv run --locked yt playlist copy PLAYLIST_ID \
  --source-auth-file source/oauth.json \
  --auth-file oauth.json
```

With `--source-auth-file`, the source is read through the official API and may
stay private. Without it, the source is read anonymously and must be public or
unlisted. Without `--title`, the copy keeps the source title. Unavailable,
private, deleted and duplicate tracks are skipped with a warning.

Every inserted track costs 50 units of YouTube Data API quota. The default
quota of 10,000 units per day covers about 200 tracks. A longer copy stops with
`quotaExceeded`; run `yt playlist resume` with the new playlist ID after the
daily quota reset.

### Adding Songs to an Existing Playlist

Append songs to one of the connected account's playlists, with the song IDs
from `yt search`:

```sh
uv run --locked yt playlist add PLAYLIST_ID VIDEO_ID [VIDEO_ID ...]
```

Songs that the playlist already holds are skipped, so after an interruption you
can run the same command again. Adding stops at a song that no longer exists;
leave that song out to add the rest. The playlist keeps its privacy and its
other items. Each added song costs 50 quota units. When a song ID starts with a
hyphen, put `--` before the playlist ID and any options before that.

### Changing Playlist Privacy

Set one or more of the connected account's playlists to `private`, `unlisted`
or `public`, for example to make a source readable without its token:

```sh
uv run --locked yt playlist privacy unlisted PLAYLIST_ID [PLAYLIST_ID ...]
```

The command keeps each playlist's title and description, skips playlists that
already have the requested privacy, and costs 50 quota units per change.

See [OAuth and playlist recovery](docs/oauth.md) for complete setup, credential
handling, and recovery details.

## MCP Server

`yt-mcp` starts a local stdio MCP server with ten focused tools:

| Tool | Effect |
| --- | --- |
| `search_songs` | Read-only song search |
| `get_song_radio` | Read-only radio recommendations |
| `get_multi_seed_radio` | Read-only round-robin mix from two to ten song radios |
| `create_private_radio_playlist` | Creates one private playlist from a song radio |
| `create_private_multi_seed_radio_playlist` | Creates one private playlist from a multi-seed mix |
| `resume_private_playlist` | Reconciles and completes a playlist from its saved plan |
| `list_playlists` | Reads the connected account's playlists, private ones included |
| `get_playlist` | Reads the available songs of one playlist |
| `add_to_playlist` | Appends up to 100 songs to an existing playlist; skips songs it already has |
| `create_playlist` | Creates one private playlist from 1 to 100 chosen songs |

Search and radio tools are anonymous and do not load account credentials.
`list_playlists`, `get_playlist` and the write tools use the connected account
through OAuth. Write tools are deliberately separated from read-only
operations. No tool removes songs or playlists, and the server exposes no
generic method for arbitrary `ytmusicapi` calls.

If you want to run write tools without per-call approval, install a reviewed
snapshot outside agent-writable workspaces rather than trusting a mutable
checkout.

See [MCP setup](docs/mcp-setup.md) and
[MCP security and approvals](docs/mcp-security.md).

## Design Decisions

- **Reads stay anonymous where possible.** Search and radio discovery do not
  need access to a Google account.
- **Writes are explicit.** Creating and changing playlists is separated from
  read-only operations in both the CLI and MCP interface.
- **Write plans are saved before mutation.** An interrupted playlist can be
  resumed without recomputing a different radio mix.
- **Resume verifies remote state.** It continues only when the existing playlist
  matches the expected prefix.
- **Tests don't touch real accounts.** External clients are replaced with fakes
  during automated tests.

## Development

```sh
uv run --locked pytest
```

Tests use fake clients and make no network or account changes. The
[implementation plan](docs/plan.md), [multi-seed plan](docs/multi-seed-plan.md),
and [resume plan](docs/resume-plan.md) document scope and acceptance criteria.

## Limitations

- Search and radio depend on YouTube Music's unofficial internal API.
- Results may change between calls and contain fewer tracks than requested.
- Playlist writes use the official YouTube Data API and require Google OAuth.
- Concurrent resume operations for the same playlist are not supported.

## License

MIT. See [LICENSE](LICENSE).
