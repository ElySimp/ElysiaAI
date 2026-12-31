from collections import deque
from dataclasses import dataclass, field
import json
import os
import random
import re
import shlex
import threading
import urllib.error
import urllib.parse
import urllib.request
import yt_dlp

try:
    from ytmusicapi import YTMusic
except ImportError:
    YTMusic = None

_URL_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)
_YOUTUBE_VID_RE = re.compile(
    r"(?:youtube\.com/watch\?(?:.*&)?v=|youtu\.be/|youtube\.com/shorts/)([A-Za-z0-9_-]{11})",
    re.IGNORECASE,
)
_SPOTIFY_TRACK_RE = re.compile(
    r"https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?track/[A-Za-z0-9]+",
    re.IGNORECASE,
)
_SPOTIFY_COLLECTION_RE = re.compile(
    r"https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?(playlist|album)/([A-Za-z0-9]+)",
    re.IGNORECASE,
)
_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_NOISE_PENALTY_TERMS = (
    "cover",
    "reaction",
    "reacts",
    "sped up",
    "slowed",
    "nightcore",
    "karaoke",
    "instrumental",
    "8d audio",
    "bass boosted",
    "1 hour",
    "10 hours",
    "loop",
    "parody",
    "tutorial",
)


def _format_duration(seconds):
    if not seconds or seconds <= 0:
        return "--:--"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _parse_duration_seconds(value):
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str) or ":" not in value:
        return 0
    parts = value.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return 0


@dataclass
class Track:
    """Represents a single playable audio track."""

    title: str
    artist: str
    duration: int
    webpage_url: str
    thumbnail: str = None
    source: str = "YouTube Music"
    requester: str = ""
    http_headers: dict = field(default_factory=dict)
    lazy_query: str = ""

    @property
    def duration_str(self):
        return _format_duration(self.duration)

    @property
    def display_title(self):
        if self.artist and self.artist.lower() not in self.title.lower():
            return f"{self.title} - {self.artist}"
        return self.title


class MusicSearcher:
    """Multi-stage music search using YouTube Music with ranked yt-dlp fallback."""

    FFMPEG_BEFORE_OPTIONS = (
        "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
    )
    FFMPEG_OPTIONS = "-vn -loglevel error"
    _YT_PLAYER_CLIENTS = ["android_vr", "tv_embedded", "web_safari", "default"]

    @classmethod
    def build_ffmpeg_before_options(cls, http_headers=None):
        """Build FFmpeg before_options carrying yt-dlp HTTP headers to avoid 403 rejections."""
        parts = [cls.FFMPEG_BEFORE_OPTIONS]
        if not http_headers or not isinstance(http_headers, dict):
            return parts[0]

        header_map = {str(k).lower(): str(v) for k, v in http_headers.items() if v}
        user_agent = header_map.get("user-agent")
        if user_agent:
            parts.append(f"-user_agent {shlex.quote(user_agent)}")

        extra_lines = []
        for key, label in (
            ("referer", "Referer"),
            ("accept-language", "Accept-Language"),
            ("cookie", "Cookie"),
        ):
            val = header_map.get(key)
            if val:
                extra_lines.append(f"{label}: {val}")
        if extra_lines:
            headers_arg = "\r\n".join(extra_lines) + "\r\n"
            parts.append(f"-headers {shlex.quote(headers_arg)}")

        return " ".join(parts)

    @classmethod
    def _base_ytdlp_opts(cls, extra=None):
        opts = {
            "quiet": True,
            "no_warnings": True,
            "source_address": "0.0.0.0",
            "extractor_args": {
                "youtube": {"player_client": list(cls._YT_PLAYER_CLIENTS)}
            },
        }
        cookies_file = (os.getenv("YTDLP_COOKIES_FILE") or "").strip().strip('"').strip("'")
        if cookies_file and os.path.isfile(cookies_file):
            opts["cookiefile"] = cookies_file
        if extra:
            opts.update(extra)
        return opts

    def __init__(self):
        self._ytmusic = None
        if YTMusic is not None:
            try:
                self._ytmusic = YTMusic()
            except Exception as exc:
                print(f"Warning: Could not initialize YTMusic client: {exc}")

    def is_url(self, query):
        return bool(_URL_RE.match((query or "").strip()))

    def is_spotify_track_url(self, query):
        return bool(_SPOTIFY_TRACK_RE.match((query or "").strip()))

    def is_spotify_collection_url(self, query):
        return bool(_SPOTIFY_COLLECTION_RE.match((query or "").strip()))

    def _fetch_spotify_collection(self, url, requester=""):
        """Fetch track metadata from a public Spotify playlist/album embed page (no API key)."""
        match = _SPOTIFY_COLLECTION_RE.match((url or "").strip())
        if not match:
            return []
        kind = match.group(1).lower()
        collection_id = match.group(2)
        embed_url = f"https://open.spotify.com/embed/{kind}/{collection_id}"
        req = urllib.request.Request(
            embed_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                )
            },
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="replace")

        data_match = _NEXT_DATA_RE.search(html)
        if not data_match:
            raise RuntimeError("Could not parse Spotify embed data (playlist may be private).")
        payload = json.loads(data_match.group(1))
        entity = (
            payload.get("props", {})
            .get("pageProps", {})
            .get("state", {})
            .get("data", {})
            .get("entity", {})
        )
        raw_tracks = entity.get("trackList") or []
        cover_sources = (entity.get("coverArt") or {}).get("sources") or []
        cover_url = cover_sources[0].get("url") if cover_sources else None

        tracks = []
        for item in raw_tracks:
            title = (item.get("title") or "").replace("\xa0", " ").strip()
            if not title:
                continue
            artist = (item.get("subtitle") or "").replace("\xa0", " ").strip()
            duration_ms = int(item.get("duration") or 0)
            uri = str(item.get("uri") or "")
            if uri.startswith("spotify:track:"):
                track_id = uri.split(":")[-1]
                track_url = f"https://open.spotify.com/track/{track_id}"
            else:
                track_url = url
            lazy_query = f"{title} {artist}".strip()
            tracks.append(
                Track(
                    title=title,
                    artist=artist or "Unknown Artist",
                    duration=duration_ms // 1000,
                    webpage_url=track_url,
                    thumbnail=cover_url,
                    source="Spotify",
                    requester=requester,
                    lazy_query=lazy_query,
                )
            )
        return tracks

    def _fetch_spotify_query(self, url):
        encoded = urllib.parse.quote(url, safe="")
        oembed_url = f"https://open.spotify.com/oembed?url={encoded}"
        req = urllib.request.Request(
            oembed_url,
            headers={"User-Agent": "SynaAI-MusicBot/1.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        title = (payload.get("title") or "").strip()
        author = (payload.get("author_name") or "").strip()
        if title and author:
            return f"{title} {author}"
        return title or author or None

    def _score_ytdlp_entry(self, entry, query):
        """Rank yt-dlp search candidates to favor clean studio tracks."""
        title = (entry.get("title") or "").lower()
        channel = (entry.get("channel") or entry.get("uploader") or "").lower()
        query_lower = query.lower()
        duration = int(entry.get("duration") or 0)

        # Exclude active livestreams from normal song searches.
        if entry.get("is_live") or entry.get("live_status") == "is_live":
            return -1000

        score = 0

        # Token overlap between query and title/channel.
        tokens = [tok for tok in re.findall(r"[a-z0-9]+", query_lower) if len(tok) > 1]
        for token in tokens:
            if token in title:
                score += 6
            elif token in channel:
                score += 3

        # Prefer YouTube Music Topic channels and official audio uploads.
        if channel.endswith(" - topic"):
            score += 20
        if "vevo" in channel:
            score += 12
        if "official audio" in title:
            score += 15
        elif "official music video" in title or "official video" in title:
            score += 8
        elif "lyrics" in title or "lyric video" in title:
            score += 5

        # Penalize Shorts/clips unless explicitly requested.
        wants_short = any(k in query_lower for k in ("short", "meme", "clip", "intro", "sfx"))
        if 0 < duration < 45 and not wants_short:
            score -= 25
        elif 90 <= duration <= 420:
            score += 8

        # Penalize very long mixes/compilations unless requested.
        wants_long = any(
            k in query_lower for k in ("mix", "hour", "album", "playlist", "compilation", "live")
        )
        if duration > 900 and not wants_long:
            score -= 20

        # Penalize common low-relevance variants unless requested by the user.
        for term in _NOISE_PENALTY_TERMS:
            if term in title and term not in query_lower:
                score -= 14

        return score

    def _search_ytmusic(self, query, limit, requester):
        if self._ytmusic is None:
            return []
        try:
            results = self._ytmusic.search(query, filter="songs", limit=limit)
        except Exception as exc:
            print(f"Warning: YTMusic search failed ({exc}); falling back to yt-dlp.")
            return []

        tracks = []
        for item in results or []:
            video_id = item.get("videoId")
            if not video_id:
                continue
            title = (item.get("title") or "Unknown Title").strip()
            artists = ", ".join(
                a.get("name", "").strip()
                for a in (item.get("artists") or [])
                if a.get("name")
            )
            duration = item.get("duration_seconds")
            if not duration:
                duration = _parse_duration_seconds(item.get("duration"))
            thumbnails = item.get("thumbnails") or []
            thumb_url = thumbnails[-1].get("url") if thumbnails else None

            tracks.append(
                Track(
                    title=title,
                    artist=artists or "Unknown Artist",
                    duration=int(duration or 0),
                    webpage_url=f"https://www.youtube.com/watch?v={video_id}",
                    thumbnail=thumb_url,
                    source="YouTube Music",
                    requester=requester,
                )
            )
            if len(tracks) >= limit:
                break
        return tracks

    def _extract_ytdlp_flat(self, target, playlist_end=25):
        ydl_opts = self._base_ytdlp_opts(
            {
                "extract_flat": "in_playlist",
                "skip_download": True,
                "playlistend": playlist_end,
            }
        )
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            return ydl.extract_info(target, download=False)

    def _entry_to_track(self, entry, source_label, requester):
        url = entry.get("webpage_url") or entry.get("url") or ""
        if url and not _URL_RE.match(url):
            video_id = entry.get("id") or url
            url = f"https://www.youtube.com/watch?v={video_id}"
        if not url:
            return None

        thumb = entry.get("thumbnail")
        if not thumb:
            thumbs = entry.get("thumbnails") or []
            if thumbs:
                thumb = thumbs[-1].get("url")

        artist = (
            entry.get("artist")
            or entry.get("channel")
            or entry.get("uploader")
            or "Unknown Artist"
        )
        return Track(
            title=(entry.get("title") or "Unknown Title").strip(),
            artist=str(artist).strip(),
            duration=int(entry.get("duration") or 0),
            webpage_url=url,
            thumbnail=thumb,
            source=source_label,
            requester=requester,
        )

    def _search_ytdlp(self, query, limit, requester, prefix="ytsearch", source_label="YouTube"):
        fetch_count = max(limit * 2, 8) if prefix == "ytsearch" else limit
        try:
            info = self._extract_ytdlp_flat(f"{prefix}{fetch_count}:{query}", playlist_end=fetch_count)
        except Exception as exc:
            print(f"Warning: {source_label} search failed: {exc}")
            return []

        entries = (info or {}).get("entries") or []
        if not entries:
            return []

        if prefix == "ytsearch":
            scored = []
            for entry in entries:
                if not entry:
                    continue
                score = self._score_ytdlp_entry(entry, query)
                if score > -500:
                    scored.append((score, entry))
            scored.sort(key=lambda pair: pair[0], reverse=True)
            entries = [entry for _, entry in scored]

        tracks = []
        for entry in entries:
            track = self._entry_to_track(entry, source_label, requester)
            if track:
                tracks.append(track)
            if len(tracks) >= limit:
                break
        return tracks

    def search(self, query, limit=5, requester=""):
        """Search tracks by URL, Spotify track URL, or text query."""
        cleaned = (query or "").strip()
        if not cleaned:
            return []

        # 1a. Spotify playlist/album URL -> lazy tracks resolved right before playback.
        if self.is_spotify_collection_url(cleaned):
            try:
                return self._fetch_spotify_collection(cleaned, requester=requester)
            except Exception as exc:
                print(f"Warning: Spotify playlist/album lookup failed: {exc}")
                return []

        # 1b. Spotify track URL -> resolve public metadata -> search YouTube Music.
        if self.is_spotify_track_url(cleaned):
            try:
                sp_query = self._fetch_spotify_query(cleaned)
                if sp_query:
                    cleaned = sp_query
                else:
                    return []
            except Exception as exc:
                print(f"Warning: Spotify metadata lookup failed: {exc}")
                return []

        # 2. Direct media or playlist URL via yt-dlp.
        if self.is_url(cleaned):
            try:
                info = self._extract_ytdlp_flat(cleaned, playlist_end=25)
            except Exception as exc:
                print(f"Warning: Direct URL lookup failed: {exc}")
                return []
            if not info:
                return []
            entries = info.get("entries")
            if entries:
                tracks = []
                for entry in entries:
                    if not entry:
                        continue
                    track = self._entry_to_track(entry, "Direct URL", requester)
                    if track:
                        tracks.append(track)
                return tracks
            track = self._entry_to_track(info, "Direct URL", requester)
            return [track] if track else []

        # 3. Text query: YouTube Music songs first.
        tracks = self._search_ytmusic(cleaned, limit=limit, requester=requester)
        if tracks:
            if len(tracks) < limit:
                extra = self._search_ytdlp(
                    cleaned,
                    limit=limit,
                    requester=requester,
                    prefix="ytsearch",
                    source_label="YouTube",
                )
                seen = {t.webpage_url for t in tracks}
                for candidate in extra:
                    if candidate.webpage_url in seen:
                        continue
                    tracks.append(candidate)
                    seen.add(candidate.webpage_url)
                    if len(tracks) >= limit:
                        break
            return tracks

        # 4. Fallback: ranked YouTube search via yt-dlp.
        tracks = self._search_ytdlp(
            cleaned, limit=limit, requester=requester, prefix="ytsearch", source_label="YouTube"
        )
        if tracks:
            return tracks

        # 5. Final fallback: SoundCloud search via yt-dlp.
        return self._search_ytdlp(
            cleaned, limit=limit, requester=requester, prefix="scsearch", source_label="SoundCloud"
        )

    @staticmethod
    def _probe_stream_status(stream_url, http_headers=None, timeout=4.0):
        """Probe stream URL with a 1-byte Range request to catch 403/410 before FFmpeg runs."""
        if not stream_url or not stream_url.startswith(("http://", "https://")):
            return None
        headers = dict(http_headers or {})
        headers["Range"] = "bytes=0-0"
        req = urllib.request.Request(stream_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except Exception:
            return None

    def _extract_stream_info(self, target_url):
        ydl_opts = self._base_ytdlp_opts(
            {
                "format": "bestaudio[acodec=opus]/bestaudio/best",
                "noplaylist": True,
            }
        )
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
        if "entries" in info and info["entries"]:
            info = info["entries"][0]
        stream_url = info.get("url")
        if not stream_url:
            raise RuntimeError(f"Could not extract playable audio stream for '{target_url}'.")
        http_headers = dict(info.get("http_headers") or {})
        return info, stream_url, http_headers

    def _resolve_soundcloud_fallback(self, track):
        query = track.lazy_query or f"{track.title} {track.artist}".strip()
        if not query:
            return None
        candidates = self._search_ytdlp(
            query, limit=3, requester=track.requester, prefix="scsearch", source_label="SoundCloud"
        )
        for cand in candidates:
            try:
                info, stream_url, http_headers = self._extract_stream_info(cand.webpage_url)
            except Exception:
                continue
            status = self._probe_stream_status(stream_url, http_headers)
            if status in (403, 410):
                continue
            updated = Track(
                title=track.title,
                artist=track.artist,
                duration=int(info.get("duration") or cand.duration or track.duration or 0),
                webpage_url=info.get("webpage_url") or cand.webpage_url,
                thumbnail=info.get("thumbnail") or cand.thumbnail or track.thumbnail,
                source="SoundCloud (fallback)",
                requester=track.requester,
                http_headers=http_headers,
            )
            return stream_url, updated
        return None

    def resolve_stream(self, track):
        """Extract a fresh direct audio stream URL with automatic SoundCloud fallback on failure/403."""
        primary_target = track
        # Lazy Spotify playlist/album entries resolve to YouTube Music / YouTube right before play.
        if track.lazy_query:
            matches = self._search_ytmusic(track.lazy_query, limit=1, requester=track.requester)
            if not matches:
                matches = self._search_ytdlp(
                    track.lazy_query,
                    limit=1,
                    requester=track.requester,
                    prefix="ytsearch",
                    source_label="YouTube",
                )
            if matches:
                primary_target = matches[0]
            else:
                sc_res = self._resolve_soundcloud_fallback(track)
                if sc_res:
                    return sc_res
                raise RuntimeError(f"No playable match found for '{track.display_title}'.")

        primary_err = None
        try:
            info, stream_url, http_headers = self._extract_stream_info(primary_target.webpage_url)
            status = self._probe_stream_status(stream_url, http_headers)
            if status in (403, 410):
                primary_err = RuntimeError(
                    f"Primary stream returned HTTP {status} for '{primary_target.title}'."
                )
            else:
                updated = Track(
                    title=(info.get("title") or primary_target.title).strip()
                    if track.source == "Direct URL"
                    else track.title,
                    artist=track.artist,
                    duration=int(info.get("duration") or primary_target.duration or track.duration or 0),
                    webpage_url=info.get("webpage_url") or primary_target.webpage_url,
                    thumbnail=info.get("thumbnail") or primary_target.thumbnail or track.thumbnail,
                    source=(
                        f"Spotify ({primary_target.source})"
                        if track.lazy_query
                        else primary_target.source
                    ),
                    requester=track.requester,
                    http_headers=http_headers,
                )
                return stream_url, updated
        except Exception as exc:
            primary_err = exc

        # Fall back to SoundCloud when YouTube extraction fails or returns 403/410.
        if "soundcloud" not in (primary_target.source or "").lower():
            sc_res = self._resolve_soundcloud_fallback(track)
            if sc_res:
                return sc_res

        raise primary_err or RuntimeError(
            f"Could not extract playable audio stream for '{track.title}'."
        )

    @staticmethod
    def extract_youtube_video_id(url):
        """Extract an 11-character YouTube video ID from a watch/short/youtu.be URL."""
        match = _YOUTUBE_VID_RE.search(str(url or ""))
        return match.group(1) if match else None

    def get_radio_tracks(self, seed_track, exclude_ids=None, limit=5):
        """Fetch similar tracks from YouTube Music Radio based on a seed track."""
        if self._ytmusic is None or seed_track is None:
            return []

        video_id = self.extract_youtube_video_id(seed_track.webpage_url)
        if not video_id:
            lookup_query = seed_track.lazy_query or f"{seed_track.title} {seed_track.artist}".strip()
            if not lookup_query:
                return []
            matches = self._search_ytmusic(lookup_query, limit=1, requester="Radio")
            if not matches:
                return []
            video_id = self.extract_youtube_video_id(matches[0].webpage_url)
            if not video_id:
                return []

        try:
            watch = self._ytmusic.get_watch_playlist(videoId=video_id, radio=True, limit=25)
        except Exception:
            return []

        excluded = set(exclude_ids or ())
        excluded.add(video_id)
        candidates = []
        for item in (watch or {}).get("tracks") or []:
            cand_id = item.get("videoId")
            if not cand_id or cand_id in excluded:
                continue
            excluded.add(cand_id)
            title = (item.get("title") or "Unknown Title").strip()
            artists = ", ".join(
                a.get("name", "").strip()
                for a in (item.get("artists") or [])
                if a.get("name")
            )
            duration = item.get("duration_seconds") or _parse_duration_seconds(
                item.get("length") or item.get("duration")
            )
            thumbnails = item.get("thumbnail") or item.get("thumbnails") or []
            thumb_url = thumbnails[-1].get("url") if thumbnails else None
            candidates.append(
                Track(
                    title=title,
                    artist=artists or "Unknown Artist",
                    duration=int(duration or 0),
                    webpage_url=f"https://www.youtube.com/watch?v={cand_id}",
                    thumbnail=thumb_url,
                    source="YouTube Music Radio",
                    requester="Radio",
                )
            )

        if not candidates:
            return []

        # Weighted shuffle: favor the top half for genre coherence while varying order every run.
        split_idx = min(12, len(candidates))
        top_pool = candidates[:split_idx]
        tail_pool = candidates[split_idx:]
        random.shuffle(top_pool)
        random.shuffle(tail_pool)
        ordered = top_pool + tail_pool

        # Prefer at most 1 track per primary artist in each batch for variety.
        selected = []
        overflow = []
        seen_artists = set()
        for cand in ordered:
            primary_artist = (cand.artist or "").split(",")[0].strip().lower()
            if primary_artist and primary_artist != "unknown artist" and primary_artist in seen_artists:
                overflow.append(cand)
                continue
            if primary_artist:
                seen_artists.add(primary_artist)
            selected.append(cand)
            if len(selected) >= limit:
                break
        if len(selected) < limit:
            selected.extend(overflow[: limit - len(selected)])
        return selected


@dataclass
class GuildMusicState:
    """Per-guild playback queue and state."""

    queue: deque = field(default_factory=deque)
    current: Track = None
    loop_mode: str = "off"  # 'off', 'track', or 'queue'
    volume: float = 0.5
    text_channel_id: int = None
    is_music_active: bool = False
    radio_mode: bool = False
    radio_anchor: Track = None
    last_track: Track = None
    played_ids: deque = field(default_factory=lambda: deque(maxlen=100))
    last_stopped_track: Track = None
    last_stopped_queue: list = field(default_factory=list)
    prefetched_key: str = ""
    prefetched_stream_url: str = ""
    prefetched_track: Track = None
    prefetched_at: float = 0.0


class MusicManager:
    """Manages isolated music queues and playback settings across Discord guilds."""

    VALID_LOOP_MODES = ("off", "track", "queue")

    def __init__(self):
        self._states = {}
        self._lock = threading.RLock()

    def get_state(self, guild_id):
        key = int(guild_id)
        with self._lock:
            state = self._states.get(key)
            if state is None:
                state = GuildMusicState()
                self._states[key] = state
            return state

    def add_tracks(self, guild_id, tracks):
        state = self.get_state(guild_id)
        with self._lock:
            state.queue.extend(tracks)
            return len(state.queue)

    def pop_next(self, guild_id, skip_track_loop=False):
        state = self.get_state(guild_id)
        with self._lock:
            if state.current is not None and not skip_track_loop:
                if state.loop_mode == "track":
                    return state.current
                if state.loop_mode == "queue":
                    state.queue.append(state.current)
            elif state.current is not None and skip_track_loop and state.loop_mode == "queue":
                state.queue.append(state.current)

            if state.queue:
                state.current = state.queue.popleft()
                return state.current

            state.current = None
            state.is_music_active = False
            return None

    def clear(self, guild_id, reset_current=False):
        state = self.get_state(guild_id)
        with self._lock:
            state.queue.clear()
            self._clear_prefetch_unlocked(state)
            if reset_current:
                state.current = None
                state.is_music_active = False

    def shuffle(self, guild_id):
        state = self.get_state(guild_id)
        with self._lock:
            items = list(state.queue)
            random.shuffle(items)
            state.queue = deque(items)
            self._clear_prefetch_unlocked(state)
            return len(items)

    def set_loop(self, guild_id, mode):
        normalized = (mode or "").strip().lower()
        if normalized not in self.VALID_LOOP_MODES:
            raise ValueError(f"Invalid loop mode '{mode}'. Choose from: off, track, queue.")
        state = self.get_state(guild_id)
        with self._lock:
            state.loop_mode = normalized
            return normalized

    def set_volume(self, guild_id, volume):
        clamped = max(0.0, min(1.0, float(volume)))
        state = self.get_state(guild_id)
        with self._lock:
            state.volume = clamped
            return clamped

    def set_radio(self, guild_id, enabled):
        state = self.get_state(guild_id)
        with self._lock:
            state.radio_mode = bool(enabled)
            return state.radio_mode

    def set_radio_anchor(self, guild_id, track):
        if track is None:
            return
        state = self.get_state(guild_id)
        with self._lock:
            state.radio_anchor = track

    def record_played(self, guild_id, track):
        if track is None:
            return
        state = self.get_state(guild_id)
        with self._lock:
            state.last_track = track
            if state.radio_anchor is None:
                state.radio_anchor = track
            vid = MusicSearcher.extract_youtube_video_id(track.webpage_url)
            key = vid or track.webpage_url
            if key and key not in state.played_ids:
                state.played_ids.append(key)

    @staticmethod
    def _clear_prefetch_unlocked(state):
        state.prefetched_key = ""
        state.prefetched_stream_url = ""
        state.prefetched_track = None
        state.prefetched_at = 0.0

    def clear_prefetch(self, guild_id):
        state = self.get_state(guild_id)
        with self._lock:
            self._clear_prefetch_unlocked(state)

    def set_prefetch(self, guild_id, key, stream_url, track, timestamp):
        state = self.get_state(guild_id)
        with self._lock:
            state.prefetched_key = str(key or "")
            state.prefetched_stream_url = str(stream_url or "")
            state.prefetched_track = track
            state.prefetched_at = float(timestamp or 0.0)

    def pop_prefetch(self, guild_id, key, now_ts, max_age_sec=1800.0):
        state = self.get_state(guild_id)
        with self._lock:
            if (
                state.prefetched_key
                and state.prefetched_key == str(key or "")
                and state.prefetched_stream_url
                and state.prefetched_track is not None
                and (now_ts - state.prefetched_at) <= max_age_sec
            ):
                result = (state.prefetched_stream_url, state.prefetched_track)
                self._clear_prefetch_unlocked(state)
                return result
            return None

    def snapshot_stopped(self, guild_id):
        """Save current track and queue before stopping so Resume can restore playback."""
        state = self.get_state(guild_id)
        with self._lock:
            seed = state.current or state.last_track
            if seed is not None:
                state.last_stopped_track = seed
            state.last_stopped_queue = list(state.queue)
            state.radio_mode = False
            state.queue.clear()
            self._clear_prefetch_unlocked(state)
            state.current = None
            state.is_music_active = False
            return state.last_stopped_track, len(state.last_stopped_queue)

    def consume_stopped_snapshot(self, guild_id):
        """Retrieve and clear the saved track and queue snapshot for resuming after stop."""
        state = self.get_state(guild_id)
        with self._lock:
            track = state.last_stopped_track or state.last_track
            queued = list(state.last_stopped_queue)
            state.last_stopped_track = None
            state.last_stopped_queue = []
            return track, queued
