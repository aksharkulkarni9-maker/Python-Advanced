import gzip
import urllib.parse
import urllib.request
import asyncio
import base64
import json
import random
import re
from pathlib import Path
import flet as ft
import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3
import pygame

try:
    from dbus_next.aio import MessageBus
    from dbus_next.service import ServiceInterface, method, dbus_property, signal, PropertyAccess
    from dbus_next import Variant
    HAS_DBUS = True
except ImportError:
    HAS_DBUS = False

APP_DIR = Path(__file__).parent
CONFIG_FILE = APP_DIR / "config.json"
TEMP_COVER_FILE = APP_DIR / ".current_cover.jpg"


def read_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text())
        except Exception:
            pass
    return {}


def write_config(updates: dict):
    data = read_config()
    data.update(updates)
    CONFIG_FILE.write_text(json.dumps(data, indent=2))


def save_last_folder(folder_path: str):
    write_config({"music_folder": folder_path})


def load_last_folder() -> str | None:
    saved_path = read_config().get("music_folder")
    if saved_path and Path(saved_path).is_dir():
        return saved_path
    return None


def save_favorites(fav_set: set[str]):
    write_config({"favorites": sorted(fav_set)})


def load_favorites() -> set[str]:
    return set(read_config().get("favorites", []))


def extract_album_art(file_path: Path) -> bytes | None:
    ext = file_path.suffix.lower()
    try:
        if ext == ".flac":
            audio = FLAC(file_path)
            if audio.pictures:
                return audio.pictures[0].data
        elif ext == ".mp3":
            tags = ID3(file_path)
            apic_frames = tags.getall("APIC")
            if apic_frames:
                return apic_frames[0].data
    except Exception:
        pass

    # Fallback: check for cover.jpg / folder.jpg in the same directory
    for name in ("cover.jpg", "cover.png", "folder.jpg", "folder.png"):
        candidate = file_path.parent / name
        if candidate.exists():
            return candidate.read_bytes()
    return None


ALBUM_COVER_CACHE: dict[tuple[str, str], str | None] = {}


def get_track_cover_uri(file_path: Path, artist: str, album: str) -> str | None:
    key = (artist, album) if album != "Unknown Album" else (str(file_path), "")
    if key not in ALBUM_COVER_CACHE:
        art_bytes = extract_album_art(file_path)
        if art_bytes:
            b64_str = base64.b64encode(art_bytes).decode("utf-8")
            ALBUM_COVER_CACHE[key] = f"data:image/jpeg;base64,{b64_str}"
        else:
            ALBUM_COVER_CACHE[key] = None
    return ALBUM_COVER_CACHE[key]


def get_audio_metadata(file_path: Path):
    ext = file_path.suffix.upper().lstrip(".")
    spec_text = ext
    is_hires = False
    try:
        audio = mutagen.File(file_path, easy=True)
        if audio is not None:
            title = str(audio.get("title", [file_path.stem])[0])
            artist = str(audio.get("artist", ["Unknown Artist"])[0])
            album = str(audio.get("album", ["Unknown Album"])[0])
            length = int(audio.info.length)

            parts = [ext]
            bits = getattr(audio.info, "bits_per_sample", None)
            sample_rate = getattr(audio.info, "sample_rate", None)
            bitrate = getattr(audio.info, "bitrate", None)

            if bits:
                parts.append(f"{bits}-bit")
                if bits >= 24:
                    is_hires = True
            if sample_rate:
                khz = sample_rate / 1000.0
                parts.append(f"{khz:.1f} kHz")
                if sample_rate > 48000:
                    is_hires = True
            if bitrate:
                parts.append(f"{int(bitrate // 1000)} kbps")
            spec_text = " • ".join(parts)
        else:
            title, artist, album, length = file_path.stem, "Unknown Artist", "Unknown Album", 0
    except Exception:
        title, artist, album, length = file_path.stem, "Unknown Artist", "Unknown Album", 0

    return {
        "path": str(file_path.resolve()),
        "title": title,
        "artist": artist,
        "album": album,
        "length": length,
        "format": ext,
        "spec": spec_text,
        "hires": is_hires,
        "cover_uri": get_track_cover_uri(file_path, artist, album),
    }


LRC_PATTERN = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)")


def load_song_lyrics(audio_path_str: str) -> tuple:
    audio_path = Path(audio_path_str)
    lrc_path = audio_path.with_suffix(".lrc")

    if lrc_path.exists():
        synced_lines = list()
        plain_fallback = list()
        try:
            for raw_line in lrc_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                matches = LRC_PATTERN.findall(raw_line)
                if matches:
                    _, _, last_text = matches[-1]
                    lyric_text = last_text.strip()
                    for mins_s, secs_s, _ in matches:
                        total_sec = int(mins_s) * 60 + float(secs_s)
                        synced_lines.append((total_sec, lyric_text or "♪"))
                elif raw_line.strip():
                    plain_fallback.append((0.0, raw_line.strip()))
            if synced_lines:
                synced_lines.sort(key=lambda item: item)
                return True, synced_lines
            if plain_fallback:
                return False, plain_fallback
        except Exception as err:
            print("LRC parse error:", err)

    return False, list()


def _clean_query_text(text: str) -> str:
    text = re.sub(r"^\d+\[\.\-\s\]+", "", text)
    text = re.sub(r"\(.*?\)|\[.*?\]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def fetch_lyrics_from_lrclib(track: dict, custom_query: str = "") -> tuple[bool, str]:
    if custom_query.strip():
        query = custom_query.strip()
        clean_title = query
    else:
        clean_title = _clean_query_text(track["title"])
        clean_artist = _clean_query_text(track["artist"]) if track["artist"] != "Unknown Artist" else ""
        query = f"{clean_artist} {clean_title}".strip()

    print(f"[LYRICS DEBUG] Searching for: {query!r}")
    try:
        import syncedlyrics
        lrc_text = syncedlyrics.search(query, providers=["Lrclib", "NetEase"])
        print(f"[LYRICS DEBUG] Result length: {len(lrc_text) if lrc_text else 0}")
        if not lrc_text and clean_title != query:
            lrc_text = syncedlyrics.search(clean_title, providers=["Lrclib", "NetEase"])
        if lrc_text and lrc_text.strip():
            Path(track["path"]).with_suffix(".lrc").write_text(lrc_text.strip(), encoding="utf-8")
            return True, f"Saved lyrics for: {query}"
        return False, f"No lyrics found for: {query}"
    except Exception as err:
        return False, f"Error ({type(err).__name__}): {err}"


def format_time(seconds: int) -> str:
    mins, secs = divmod(max(0, int(seconds)), 60)
    return f"{mins:02d}:{secs:02d}"
# --- Part 2: Ubuntu MPRIS D-Bus Interfaces ---

if HAS_DBUS:
    class MprisRootInterface(ServiceInterface):
        def __init__(self):
            super().__init__("org.mpris.MediaPlayer2")

        @method()
        def Raise(self):
            pass

        @method()
        def Quit(self):
            pass

        @dbus_property(access=PropertyAccess.READ)
        def CanQuit(self) -> "b":
            return False

        @dbus_property(access=PropertyAccess.READ)
        def CanRaise(self) -> "b":
            return False

        @dbus_property(access=PropertyAccess.READ)
        def HasTrackList(self) -> "b":
            return False

        @dbus_property(access=PropertyAccess.READ)
        def Identity(self) -> "s":
            return "Music"

        @dbus_property(access=PropertyAccess.READ)
        def DesktopEntry(self) -> "s":
            return "music-player"

        @dbus_property(access=PropertyAccess.READ)
        def SupportedUriSchemes(self) -> "as":
            return ["file"]

        @dbus_property(access=PropertyAccess.READ)
        def SupportedMimeTypes(self) -> "as":
            return ["audio/flac", "audio/mpeg"]


    class MprisPlayerInterface(ServiceInterface):
        def __init__(self, callbacks: dict):
            super().__init__("org.mpris.MediaPlayer2.Player")
            self.cb = callbacks
            self._status = "Stopped"
            self._metadata = {"mpris:trackid": Variant("o", "/org/mpris/MediaPlayer2/TrackList/NoTrack")}

        @method()
        def Next(self):
            self.cb["next"]()

        @method()
        def Previous(self):
            self.cb["prev"]()

        @method()
        def Pause(self):
            self.cb["pause"]()

        @method()
        def PlayPause(self):
            self.cb["toggle"]()

        @method()
        def Stop(self):
            self.cb["pause"]()

        @method()
        def Play(self):
            self.cb["play"]()

        @dbus_property(access=PropertyAccess.READ)
        def PlaybackStatus(self) -> "s":
            return self._status

        @dbus_property(access=PropertyAccess.READ)
        def Metadata(self) -> "a{sv}":
            return self._metadata

        @dbus_property(access=PropertyAccess.READ)
        def CanGoNext(self) -> "b":
            return True

        @dbus_property(access=PropertyAccess.READ)
        def CanGoPrevious(self) -> "b":
            return True

        @dbus_property(access=PropertyAccess.READ)
        def CanPlay(self) -> "b":
            return True

        @dbus_property(access=PropertyAccess.READ)
        def CanPause(self) -> "b":
            return True

        @dbus_property(access=PropertyAccess.READ)
        def CanSeek(self) -> "b":
            return False

        @dbus_property(access=PropertyAccess.READ)
        def CanControl(self) -> "b":
            return True

        def update_state(self, status: str, metadata: dict):
            self._status = status
            self._metadata = metadata
            self.emit_properties_changed({"PlaybackStatus": status, "Metadata": metadata})
# --- Part 3: Main App ---

def main(page: ft.Page):
    page.title = "Music"
    page.theme_mode = ft.ThemeMode.DARK
    page.window.width = 480
    page.window.height = 780
    page.padding = 20

    pygame.mixer.init(frequency=48000, size=-16, channels=2, buffer=2048)

    playlist = []
    current_index = -1
    is_playing = False
    is_paused = False
    track_offset = 0.0
    shuffle_enabled = False
    repeat_mode = "all"  # cycles: "all" -> "one" -> "off"
    favorites = load_favorites()
    show_favorites_only = False
    search_focused = False
    is_mini_mode = False
    show_lyrics_view = False
    lyrics_is_synced = False
    current_lyrics: list[tuple[float, str]] = []
    active_lyric_idx = -1
    previous_volume = 1.0
    has_active_cover = False
    mpris_player = None

    cover_image = ft.Image(
        src="", width=84, height=84, fit=ft.BoxFit.COVER, border_radius=10, visible=False
    )
    cover_fallback = ft.Container(
        content=ft.Icon(ft.Icons.ALBUM, size=44, color=ft.Colors.GREEN_400),
        width=84, height=84, bgcolor=ft.Colors.GREY_800, border_radius=10, alignment=ft.Alignment(0, 0),
    )

    song_title = ft.Text("No folder selected", size=19, weight=ft.FontWeight.BOLD, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
    song_artist = ft.Text("Tap 'Choose Folder' to load music", size=13, color=ft.Colors.GREY_400, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
    spec_label = ft.Text("LOSSLESS & MP3 READY", size=11, weight=ft.FontWeight.W_600, color=ft.Colors.GREY_400)
    spec_badge = ft.Container(
        content=spec_label,
        padding=ft.Padding.symmetric(horizontal=8, vertical=3),
        bgcolor=ft.Colors.GREY_800,
        border_radius=6,
    )
    time_label = ft.Text("00:00 / 00:00", size=12, color=ft.Colors.GREY_400)
    track_list_view = ft.ListView(expand=True, spacing=8)

    def sync_notification_center():
        if not mpris_player:
            return
        status = "Playing" if (is_playing and not is_paused) else ("Paused" if is_paused else "Stopped")
        if 0 <= current_index < len(playlist):
            track = playlist[current_index]
            meta = {
                "mpris:trackid": Variant("o", f"/org/mpris/MediaPlayer2/Track/{current_index}"),
                "mpris:length": Variant("x", int(track["length"] * 1_000_000)),
                "xesam:title": Variant("s", track["title"]),
                "xesam:artist": Variant("as", [track["artist"]]),
                "xesam:album": Variant("s", track["album"]),
            }
            if has_active_cover and TEMP_COVER_FILE.exists():
                meta["mpris:artUrl"] = Variant("s", TEMP_COVER_FILE.resolve().as_uri())
        else:
            meta = {"mpris:trackid": Variant("o", "/org/mpris/MediaPlayer2/TrackList/NoTrack")}
        mpris_player.update_state(status, meta)

    async def on_seek(e):
        nonlocal track_offset
        if current_index != -1 and is_playing:
            new_pos = float(e.control.value)
            track_offset = new_pos
            pygame.mixer.music.play(start=new_pos)
            if is_paused:
                pygame.mixer.music.pause()

    seek_slider = ft.Slider(min=0, max=100, value=0, disabled=True, on_change_end=on_seek)

    def on_volume_change(e):
        pygame.mixer.music.set_volume(float(e.control.value))

    volume_slider = ft.Slider(min=0.0, max=1.0, value=1.0, width=140, on_change=on_volume_change)

    def update_now_playing_heart():
        if 0 <= current_index < len(playlist):
            is_fav = playlist[current_index]["path"] in favorites
            now_playing_fav_btn.icon = ft.Icons.FAVORITE if is_fav else ft.Icons.FAVORITE_BORDER
            now_playing_fav_btn.icon_color = ft.Colors.RED_400 if is_fav else ft.Colors.GREY_500
            now_playing_fav_btn.disabled = False
        else:
            now_playing_fav_btn.icon = ft.Icons.FAVORITE_BORDER
            now_playing_fav_btn.icon_color = ft.Colors.GREY_600
            now_playing_fav_btn.disabled = True

    def play_song(index: int):
        nonlocal current_index, is_playing, is_paused, track_offset, has_active_cover, search_focused
        search_focused = False
        if 0 <= index < len(playlist):
            current_index = index
            selected = playlist[index]
            track_offset = 0.0

            pygame.mixer.music.load(selected["path"])
            pygame.mixer.music.play()

            art_bytes = extract_album_art(Path(selected["path"]))
            if art_bytes:
                b64_str = base64.b64encode(art_bytes).decode("utf-8")
                cover_image.src = f"data:image/jpg;base64,{b64_str}"
                cover_image.visible = True
                cover_fallback.visible = False
                TEMP_COVER_FILE.write_bytes(art_bytes)
                has_active_cover = True
            else:
                cover_image.visible = False
                cover_fallback.visible = True
                has_active_cover = False

            is_playing = True
            is_paused = False
            song_title.value = selected["title"]
            song_artist.value = f"{selected['artist']}  •  {selected['album']}"
            spec_label.value = selected["spec"]
            if selected["hires"]:
                spec_label.color = ft.Colors.AMBER_300
                spec_badge.bgcolor = ft.Colors.AMBER_900
            elif selected["format"] == "FLAC":
                spec_label.color = ft.Colors.GREEN_300
                spec_badge.bgcolor = ft.Colors.GREEN_900
            else:
                spec_label.color = ft.Colors.BLUE_200
                spec_badge.bgcolor = ft.Colors.BLUE_900
            play_btn.icon = ft.Icons.PAUSE_CIRCLE_FILLED

            duration = max(1, selected["length"])
            seek_slider.max = duration
            seek_slider.value = 0
            seek_slider.disabled = False
            time_label.value = f"00:00 / {format_time(duration)}"
            update_now_playing_heart()
            lyrics_is_synced, current_lyrics = load_song_lyrics(selected.get("path", ""))
            render_lyrics_panel()
            page.update()
            sync_notification_center()

    def toggle_play(e=None):
        nonlocal is_playing, is_paused
        if not playlist:
            return
        if current_index == -1:
            play_song(0)
            return

        if is_playing and not is_paused:
            pygame.mixer.music.pause()
            is_paused = True
            play_btn.icon = ft.Icons.PLAY_CIRCLE_FILLED
        else:
            pygame.mixer.music.unpause()
            is_paused = False
            play_btn.icon = ft.Icons.PAUSE_CIRCLE_FILLED
        page.update()
        sync_notification_center()

    def play_only():
        if not is_playing or is_paused:
            toggle_play()

    def pause_only():
        if is_playing and not is_paused:
            toggle_play()

    def stop_playback():
        nonlocal is_playing, is_paused
        pygame.mixer.music.stop()
        is_playing = False
        is_paused = False
        play_btn.icon = ft.Icons.PLAY_CIRCLE_FILLED
        seek_slider.value = 0
        page.update()
        sync_notification_center()

    def play_next(e=None, auto_advance: bool = False):
        if not playlist:
            return
        if auto_advance and repeat_mode == "one" and current_index != -1:
            play_song(current_index)
            return
        if shuffle_enabled and len(playlist) > 1:
            choices = [i for i in range(len(playlist)) if i != current_index]
            play_song(random.choice(choices))
            return
        next_idx = current_index + 1
        if next_idx >= len(playlist):
            if auto_advance and repeat_mode == "off":
                stop_playback()
                return
            next_idx = 0
        play_song(next_idx)

    def play_prev(e=None):
        if not playlist:
            return
        if shuffle_enabled and len(playlist) > 1:
            choices = [i for i in range(len(playlist)) if i != current_index]
            play_song(random.choice(choices))
            return
        play_song((current_index - 1) % len(playlist))

    def toggle_shuffle(e):
        nonlocal shuffle_enabled
        shuffle_enabled = not shuffle_enabled
        shuffle_btn.icon_color = ft.Colors.GREEN_400 if shuffle_enabled else ft.Colors.GREY_500
        shuffle_btn.tooltip = "Shuffle: On" if shuffle_enabled else "Shuffle: Off"
        page.update()

    def cycle_repeat(e):
        nonlocal repeat_mode
        if repeat_mode == "all":
            repeat_mode = "one"
            repeat_btn.icon = ft.Icons.REPEAT_ONE
            repeat_btn.icon_color = ft.Colors.GREEN_400
            repeat_btn.tooltip = "Repeat: Current Track"
        elif repeat_mode == "one":
            repeat_mode = "off"
            repeat_btn.icon = ft.Icons.REPEAT
            repeat_btn.icon_color = ft.Colors.GREY_500
            repeat_btn.tooltip = "Repeat: Off"
        else:
            repeat_mode = "all"
            repeat_btn.icon = ft.Icons.REPEAT
            repeat_btn.icon_color = ft.Colors.GREEN_400
            repeat_btn.tooltip = "Repeat: All"
        page.update()

    async def start_mpris():
        nonlocal mpris_player
        if not HAS_DBUS:
            return
        try:
            bus = await MessageBus().connect()
            root_iface = MprisRootInterface()
            mpris_player = MprisPlayerInterface({
                "next": play_next,
                "prev": play_prev,
                "toggle": toggle_play,
                "play": play_only,
                "pause": pause_only,
            })
            bus.export("/org/mpris/MediaPlayer2", root_iface)
            bus.export("/org/mpris/MediaPlayer2", mpris_player)
            await bus.request_name("org.mpris.MediaPlayer2.music")
            print("Ubuntu Notification Center connected via dbus-next!")
        except Exception as err:
            print("D-Bus notice:", err)

    page.run_task(start_mpris)

    async def progress_loop():
        while True:
            if is_playing and not is_paused and current_index != -1:
                if not pygame.mixer.music.get_busy():
                    play_next(auto_advance=True)
                else:
                    pos_ms = pygame.mixer.music.get_pos()
                    if pos_ms >= 0:
                        current_sec = track_offset + (pos_ms / 1000.0)
                        duration = playlist[current_index]["length"]
                        seek_slider.value = min(current_sec, duration)
                        time_label.value = f"{format_time(current_sec)} / {format_time(duration)}"
                        update_synced_lyric_highlight(current_sec)
                        page.update()
            await asyncio.sleep(0.5)

    page.run_task(progress_loop)

    def load_music_folder(folder_path: str):
        nonlocal current_index, is_playing, is_paused
        playlist.clear()
        track_list_view.controls.clear()
        current_index = -1
        is_playing = False
        is_paused = False

        supported_exts = {".flac", ".mp3"}
        audio_files = sorted(
            f for f in Path(folder_path).rglob("*")
            if f.is_file() and f.suffix.lower() in supported_exts
        )

        for file_path in audio_files:
            playlist.append(get_audio_metadata(file_path))

        search_field.value = ""
        render_track_list()
        song_title.value = f"Loaded {len(playlist)} tracks"
        song_artist.value = "Tap any song below to play"
        page.update()

    lyrics_list_view = ft.Column(
        height=340,
        spacing=10,
        scroll=ft.ScrollMode.AUTO,
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
    )
    lyrics_panel = ft.Container(
        content=lyrics_list_view,
        bgcolor=ft.Colors.GREY_900,
        border_radius=12,
        padding=10,
        visible=False,
    )
    fetch_status_text = ft.Text("", size=12, color=ft.Colors.GREY_400)

    def on_lyric_search_change(e):
        nonlocal search_focused
        search_focused = True

    lyric_search_input = ft.TextField(
        hint_text="Edit artist & song name to search...",
        border_radius=8,
        dense=True,
        width=320,
        on_change=on_lyric_search_change,
    )

    async def handle_fetch_lyrics(e):
        nonlocal lyrics_is_synced, current_lyrics, search_focused
        search_focused = False
        if current_index < 0 or current_index >= len(playlist):
            return
        e.control.disabled = True
        fetch_status_text.value = "Searching Lrclib & NetEase..."
        fetch_status_text.color = ft.Colors.GREEN_400
        page.update()
        selected = playlist[current_index]
        success, msg = await asyncio.to_thread(fetch_lyrics_from_lrclib, selected, lyric_search_input.value or "")
        if success:
            lyrics_is_synced, current_lyrics = load_song_lyrics(selected.get("path", ""))
            render_lyrics_panel()
        else:
            e.control.disabled = False
            fetch_status_text.value = msg
            fetch_status_text.color = ft.Colors.AMBER_400
        page.update()

    def seek_to_timestamp(target_sec: float):
        nonlocal track_offset
        if current_index != -1 and is_playing:
            duration = max(1, playlist[current_index]["length"])
            clamped = max(0.0, min(float(duration - 1), target_sec))
            track_offset = clamped
            seek_slider.value = clamped
            time_label.value = f"{format_time(clamped)} / {format_time(duration)}"
            pygame.mixer.music.play(start=clamped)
            if is_paused:
                pygame.mixer.music.pause()
            update_synced_lyric_highlight(clamped)
            page.update()

    def render_lyrics_panel():
        nonlocal active_lyric_idx, lyrics_list_view
        active_lyric_idx = -1
        # Build a brand-new Column every time so Flet never hits frozen controls!
        fresh_col = ft.Column(
            height=340,
            spacing=10,
            scroll=ft.ScrollMode.AUTO,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
        )
        if not current_lyrics:
            fetch_status_text.value = ""
            if 0 <= current_index < len(playlist):
                t = playlist[current_index]
                clean_t = _clean_query_text(t["title"])
                clean_a = _clean_query_text(t["artist"]) if t["artist"] != "Unknown Artist" else ""
                lyric_search_input.value = f"{clean_a} {clean_t}".strip()
            else:
                lyric_search_input.value = ""
            fetch_btn = ft.Button(
                "Fetch Synced Lyrics",
                icon=ft.Icons.CLOUD_DOWNLOAD,
                on_click=handle_fetch_lyrics,
                disabled=(current_index == -1),
            )
            fresh_col.controls.append(
                ft.Container(
                    content=ft.Column(
                        list((
                            ft.Icon(ft.Icons.LYRICS_OUTLINED, size=42, color=ft.Colors.GREY_600),
                            ft.Text("No lyrics found for this track", size=15, color=ft.Colors.GREY_400),
                            lyric_search_input,
                            fetch_btn,
                            fetch_status_text,
                        )),
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                        spacing=10,
                    ),
                    padding=20,
                    alignment=ft.Alignment(0, 0),
                )
            )
        else:
            fresh_col.controls.append(ft.Container(height=40))
            for idx, (ts, line) in enumerate(current_lyrics):
                txt = ft.Text(
                    line,
                    size=18 if lyrics_is_synced else 15,
                    weight=ft.FontWeight.W_600,
                    color=ft.Colors.WHITE if lyrics_is_synced else ft.Colors.GREY_200,
                    text_align=ft.TextAlign.CENTER,
                )
                row_box = ft.Container(
                    content=txt,
                    padding=ft.Padding.symmetric(horizontal=16, vertical=8),
                    border_radius=12,
                    opacity=0.42 if lyrics_is_synced else 0.95,
                    scale=1.0,
                    animate_opacity=ft.Animation(320, ft.AnimationCurve.EASE_OUT_CUBIC),
                    animate_scale=ft.Animation(320, ft.AnimationCurve.EASE_OUT_CUBIC),
                    animate=ft.Animation(320, ft.AnimationCurve.EASE_OUT_CUBIC),
                    on_click=(lambda _, t_sec=ts: seek_to_timestamp(t_sec)) if lyrics_is_synced else None,
                )
                fresh_col.controls.append(row_box)
            fresh_col.controls.append(ft.Container(height=120))

        lyrics_list_view = fresh_col
        lyrics_panel.content = lyrics_list_view
        if show_lyrics_view:
            try:
                lyrics_panel.update()
            except Exception:
                pass

    def update_synced_lyric_highlight(current_sec: float):
        nonlocal active_lyric_idx
        if not lyrics_is_synced or not current_lyrics or not show_lyrics_view:
            return
        new_idx = -1
        for i, (ts, _) in enumerate(current_lyrics):
            if current_sec >= ts:
                new_idx = i
            else:
                break
        if new_idx != active_lyric_idx and 0 <= new_idx < len(current_lyrics):
            try:
                if 0 <= active_lyric_idx < len(current_lyrics):
                    prev_box = lyrics_list_view.controls[active_lyric_idx + 1]
                    prev_box.opacity = 0.42
                    prev_box.scale = 1.0
                    prev_box.bgcolor = None
                    prev_box.content.color = ft.Colors.GREY_300
                    prev_box.content.weight = ft.FontWeight.W_500
                curr_box = lyrics_list_view.controls[new_idx + 1]
                curr_box.opacity = 1.0
                curr_box.scale = 1.08
                curr_box.bgcolor = ft.Colors.with_opacity(0.12, ft.Colors.GREEN_400)
                curr_box.content.color = ft.Colors.GREEN_300
                curr_box.content.weight = ft.FontWeight.BOLD
                active_lyric_idx = new_idx
                target_y = max(0, (new_idx * 54) - 90)
                page.run_task(
                    lyrics_list_view.scroll_to,
                    offset=target_y,
                    duration=450,
                    curve=ft.AnimationCurve.EASE_IN_OUT_CUBIC,
                )
            except Exception:
                pass

    def toggle_lyrics_view(e=None):
        nonlocal show_lyrics_view
        if is_mini_mode:
            return
        show_lyrics_view = not show_lyrics_view
        lyrics_btn.icon_color = ft.Colors.GREEN_400 if show_lyrics_view else ft.Colors.GREY_400
        search_bar_row.visible = not show_lyrics_view
        track_list_view.visible = not show_lyrics_view
        lyrics_panel.visible = show_lyrics_view
        page.update()
        if show_lyrics_view:
            render_lyrics_panel()
            page.update()

    lyrics_btn = ft.IconButton(
        icon=ft.Icons.LYRICS_OUTLINED,
        icon_size=24,
        icon_color=ft.Colors.GREY_400,
        tooltip="Toggle Synced Lyrics (L)",
        on_click=toggle_lyrics_view,
    )

    def toggle_favorite_path(track_path: str):
        if track_path in favorites:
            favorites.remove(track_path)
        else:
            favorites.add(track_path)
        save_favorites(favorites)
        update_now_playing_heart()
        render_track_list(search_field.value)

    def toggle_current_favorite(e=None):
        if 0 <= current_index < len(playlist):
            toggle_favorite_path(playlist[current_index]["path"])

    now_playing_fav_btn = ft.IconButton(
        icon=ft.Icons.FAVORITE_BORDER,
        icon_size=26,
        icon_color=ft.Colors.GREY_600,
        tooltip="Favorite current track (F)",
        disabled=True,
        on_click=lambda e: toggle_current_favorite(e),
    )

    def render_track_list(query: str = ""):
        track_list_view.controls.clear()
        q = (query or "").strip().lower()
        for index, metadata in enumerate(playlist):
            if show_favorites_only and metadata["path"] not in favorites:
                continue
            if q and (
                q not in metadata["title"].lower()
                and q not in metadata["artist"].lower()
                and q not in metadata["album"].lower()
            ):
                continue

            badge_color = ft.Colors.GREEN_400 if metadata["format"] == "FLAC" else ft.Colors.BLUE_300
            is_fav = metadata["path"] in favorites
            if metadata.get("cover_uri"):
                leading_art = ft.Image(
                    src=metadata["cover_uri"],
                    width=44,
                    height=44,
                    fit=ft.BoxFit.COVER,
                    border_radius=6,
                )
            else:
                leading_art = ft.Container(
                    content=ft.Icon(ft.Icons.ALBUM, color=badge_color, size=24),
                    width=44,
                    height=44,
                    bgcolor=ft.Colors.GREY_800,
                    border_radius=6,
                    alignment=ft.Alignment(0, 0),
                )

            track_list_view.controls.append(
                ft.ListTile(
                    leading=leading_art,
                    title=ft.Text(metadata["title"], max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                    subtitle=ft.Text(f"{metadata['artist']} • {metadata['album']}", max_lines=1),
                    trailing=ft.Row(
                        controls=[
                            ft.Text(
                                f"{metadata['format']} • {format_time(metadata['length'])}",
                                size=12,
                                color=badge_color,
                            ),
                            ft.IconButton(
                                icon=ft.Icons.FAVORITE if is_fav else ft.Icons.FAVORITE_BORDER,
                                icon_size=20,
                                icon_color=ft.Colors.RED_400 if is_fav else ft.Colors.GREY_500,
                                tooltip="Toggle Favorite",
                                on_click=lambda _, path=metadata["path"]: toggle_favorite_path(path),
                            ),
                        ],
                        tight=True,
                        spacing=4,
                    ),
                    on_click=lambda _, i=index: play_song(i),
                )
            )
        page.update()

    def toggle_favorites_filter(e):
        nonlocal show_favorites_only
        show_favorites_only = not show_favorites_only
        fav_filter_btn.icon = ft.Icons.FAVORITE if show_favorites_only else ft.Icons.FAVORITE_BORDER
        fav_filter_btn.icon_color = ft.Colors.RED_400 if show_favorites_only else ft.Colors.GREY_400
        fav_filter_btn.tooltip = "Showing: Favorites Only" if show_favorites_only else "Show Favorites Only"
        render_track_list(search_field.value)

    fav_filter_btn = ft.IconButton(
        icon=ft.Icons.FAVORITE_BORDER,
        icon_size=24,
        icon_color=ft.Colors.GREY_400,
        tooltip="Show Favorites Only",
        on_click=toggle_favorites_filter,
    )

    def on_search_change(e):
        nonlocal search_focused
        search_focused = True
        render_track_list(e.control.value)

    def clear_search(e):
        nonlocal search_focused
        search_focused = False
        search_field.value = ""
        render_track_list("")

    def on_search_focus(e):
        nonlocal search_focused
        search_focused = True
    def on_search_blur(e):
        nonlocal search_focused
        search_focused = False

    lyric_search_input.on_focus = on_search_focus
    lyric_search_input.on_blur = on_search_blur

    search_field = ft.TextField(
        hint_text="Search",
        prefix_icon=ft.Icons.SEARCH,
        suffix=ft.IconButton(icon=ft.Icons.CLEAR, icon_size=18, on_click=clear_search),
        border_radius=10,
        dense=True,
        expand=True,
        on_change=on_search_change,
    )

    search_bar_row = ft.Row(
        controls=[search_field, fav_filter_btn],
        spacing=8,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )

    folder_picker = ft.FilePicker()

    async def pick_folder(e):
        selected_path=await folder_picker.get_directory_path()
        if not selected_path:
            return
        save_last_folder(selected_path)
        load_music_folder(selected_path)

    shuffle_btn = ft.IconButton(
        icon=ft.Icons.SHUFFLE,
        icon_size=24,
        icon_color=ft.Colors.GREY_500,
        tooltip="Shuffle: Off",
        on_click=toggle_shuffle,
    )
    repeat_btn = ft.IconButton(
        icon=ft.Icons.REPEAT,
        icon_size=24,
        icon_color=ft.Colors.GREEN_400,
        tooltip="Repeat: All",
        on_click=cycle_repeat,
    )
    play_btn = ft.IconButton(
        icon=ft.Icons.PLAY_CIRCLE_FILLED, icon_size=54, icon_color=ft.Colors.GREEN_400, on_click=toggle_play
    )
    library_title = ft.Text("Songs", size=24, weight=ft.FontWeight.BOLD)
    choose_folder_btn = ft.Button("Choose Folder", icon=ft.Icons.FOLDER_OPEN, on_click=pick_folder)
    top_divider = ft.Divider()
    bottom_divider = ft.Divider()

    def toggle_mini_mode(e=None):
        nonlocal is_mini_mode
        is_mini_mode = not is_mini_mode

        library_title.visible = not is_mini_mode
        choose_folder_btn.visible = not is_mini_mode
        top_divider.visible = not is_mini_mode
        bottom_divider.visible = not is_mini_mode
        search_bar_row.visible = (not is_mini_mode) and (not show_lyrics_view)
        track_list_view.visible = (not is_mini_mode) and (not show_lyrics_view)
        lyrics_panel.visible = (not is_mini_mode) and show_lyrics_view

        if is_mini_mode:
            mini_btn.icon = ft.Icons.OPEN_IN_FULL
            mini_btn.tooltip = "Expand Full Library (C)"
            page.window.height = 285
            page.window.always_on_top = True
        else:
            mini_btn.icon = ft.Icons.CLOSE_FULLSCREEN
            mini_btn.tooltip = "Compact Mini-Player (C)"
            page.window.height = 780
            page.window.always_on_top = False
        page.update()

    mini_btn = ft.IconButton(
        icon=ft.Icons.CLOSE_FULLSCREEN,
        icon_size=22,
        icon_color=ft.Colors.GREY_400,
        tooltip="Compact Mini-Player (C)",
        on_click=toggle_mini_mode,
    )

    icon_file = APP_DIR / "icon.png"
    if icon_file.exists():
        splash_logo = ft.Image(
            src=str(icon_file.resolve()),
            width=110,
            height=110,
            fit=ft.BoxFit.CONTAIN,
            border_radius=22,
        )
    else:
        splash_logo = ft.Container(
            content=ft.Icon(ft.Icons.MUSIC_NOTE, size=60, color=ft.Colors.GREEN_400),
            width=110,
            height=110,
            bgcolor=ft.Colors.GREY_900,
            border_radius=24,
            alignment=ft.Alignment(0, 0),
        )

    splash_status = ft.Text("Loading your library...", size=13, color=ft.Colors.GREY_400)
    splash_view = ft.Container(
        content=ft.Column(
            controls=[
                splash_logo,
                ft.Text("Welcome", size=24, weight=ft.FontWeight.BOLD),
                ft.ProgressRing(width=26, height=26, stroke_width=3, color=ft.Colors.GREEN_400),
                splash_status,
            ],
            alignment=ft.MainAxisAlignment.CENTER,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=16,
        ),
        expand=True,
        alignment=ft.Alignment(0, 0),
    )

    main_view = ft.Column(
        expand=True,
        visible=False,
        controls=[
        ft.Row(
            [
                library_title,
                ft.Row([choose_folder_btn, mini_btn], spacing=6),
            ],
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
        ),
        top_divider,
        ft.Container(
            content=ft.Column([
                ft.Row([cover_fallback, cover_image, ft.Column([song_title, song_artist, spec_badge], expand=True, spacing=4), lyrics_btn, now_playing_fav_btn], spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                seek_slider,
                ft.Row([ft.Icon(ft.Icons.VOLUME_UP, size=20, color=ft.Colors.GREY_400), volume_slider, time_label], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                ft.Row([
                    shuffle_btn,
                    ft.IconButton(icon=ft.Icons.SKIP_PREVIOUS, icon_size=36, on_click=play_prev),
                    play_btn,
                    ft.IconButton(icon=ft.Icons.SKIP_NEXT, icon_size=36, on_click=play_next),
                    repeat_btn,
                ], alignment=ft.MainAxisAlignment.SPACE_EVENLY),
            ]),
            padding=15,
            bgcolor=ft.Colors.GREY_900,
            border_radius=12,
        ),
        bottom_divider,
        search_bar_row,
        track_list_view,
        lyrics_panel,
    ])

    page.add(splash_view, main_view)

    def seek_by(delta_sec: float):
        nonlocal track_offset
        if current_index != -1 and is_playing:
            duration = max(1, playlist[current_index]["length"])
            pos_ms = pygame.mixer.music.get_pos()
            cur = track_offset + (max(0, pos_ms) / 1000.0)
            new_pos = max(0.0, min(float(duration - 1), cur + delta_sec))
            track_offset = new_pos
            seek_slider.value = new_pos
            time_label.value = f"{format_time(new_pos)} / {format_time(duration)}"
            pygame.mixer.music.play(start=new_pos)
            if is_paused:
                pygame.mixer.music.pause()
            page.update()

    def adjust_volume(delta: float):
        new_vol = round(max(0.0, min(1.0, float(volume_slider.value) + delta)), 2)
        volume_slider.value = new_vol
        pygame.mixer.music.set_volume(new_vol)
        page.update()

    def on_keyboard(e: ft.KeyboardEvent):
        nonlocal previous_volume
        if search_focused:
            return
        key = e.key
        if key == " ":
            toggle_play()
        elif key == "Arrow Right":
            if e.ctrl:
                play_next()
            else:
                seek_by(5.0)
        elif key == "Arrow Left":
            if e.ctrl:
                play_prev
            else:
                seek_by(-5.0)
        elif key == "Arrow Up":
            adjust_volume(0.05)
        elif key == "Arrow Down":
            adjust_volume(-0.05)
        elif key in ("m", "M"):
            cur_vol = float(volume_slider.value)
            if cur_vol > 0:
                previous_volume = cur_vol
                volume_slider.value = 0.0
                pygame.mixer.music.set_volume(0.0)
            else:
                volume_slider.value = previous_volume
                pygame.mixer.music.set_volume(previous_volume)
            page.update()

    page.on_keyboard_event = on_keyboard

    async def startup_sequence():
        saved_folder = load_last_folder()
        if saved_folder:
            splash_status.value = f"Scanning {Path(saved_folder).name}..."
            page.update()
            await asyncio.sleep(0.15)
            await asyncio.to_thread(load_music_folder, saved_folder)
        else:
            await asyncio.sleep(0.8)

        splash_view.visible = False
        main_view.visible = True
        page.update()

    page.run_task(startup_sequence)


ft.run(main)
