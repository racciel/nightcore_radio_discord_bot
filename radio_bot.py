"""
Nightcore Radio - a 24/7 Discord radio station fed by the YouTube playlist
downloader in main.py.

How it works
  * One shared "station" decides what is on air (shuffled; new songs jump the queue).
  * Every server the bot has joined hears the same song at the same position,
    like a real radio. Joining a voice channel tunes in to whatever is on air now.
  * A background task re-runs the downloader every SYNC_INTERVAL_MINUTES, so songs
    you add to the YouTube playlist show up on air automatically.
  * The bot reconnects to its voice channels after a restart (radio_state.json).

Run:  python radio_bot.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional

import discord
from discord import app_commands
from dotenv import load_dotenv

import main as downloader          # your existing downloader (main.py), unchanged
from radio_library import TrackLibrary

# Everything (Nightcore/, archive.txt, radio_state.json) lives next to this file,
# no matter where the bot is started from.
BASE_DIR = Path(__file__).resolve().parent
os.chdir(BASE_DIR)
load_dotenv(BASE_DIR / ".env")

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
SYNC_INTERVAL_MINUTES = float(os.getenv("SYNC_INTERVAL_MINUTES", "30"))
DEFAULT_VOLUME = min(max(float(os.getenv("DEFAULT_VOLUME", "50")), 0.0), 100.0) / 100
MUSIC_DIR = BASE_DIR / downloader.OUTPUT_DIR
STATE_FILE = BASE_DIR / "radio_state.json"

log = logging.getLogger("radio")


# --------------------------------------------------------------------------- #
# Station: decides what is on air, for everybody
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Track:
    path: Path
    duration: float

    @property
    def title(self) -> str:
        return self.path.stem


async def probe_duration(path: Path) -> Optional[float]:
    """Song length in seconds, via ffprobe (installed together with ffmpeg)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        duration = float(out.decode().strip())
    except (OSError, ValueError):
        return None
    return duration if duration > 1 else None


class Station:
    def __init__(self, library: TrackLibrary):
        self.library = library
        self.current: Optional[Track] = None
        self.started: float = 0.0
        self._skip = asyncio.Event()

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def skip(self) -> None:
        self._skip.set()

    async def _pick(self) -> Optional[Track]:
        for _ in range(20):                      # skip unreadable files, but don't spin forever
            path = self.library.next_track()
            if path is None:
                return None
            duration = await probe_duration(path)
            if duration:
                return Track(path, duration)
            log.warning("Could not read %s, skipping it", path.name)
        return None

    async def run(self, on_change: Callable[[Track], Awaitable[None]]) -> None:
        while True:
            track = await self._pick()
            if track is None:
                self.current = None
                log.info("Off air: no playable tracks yet, checking again in 30s")
                await asyncio.sleep(30)
                continue
            self._skip.clear()
            self.current = track
            self.started = time.monotonic()
            await on_change(track)
            try:
                await asyncio.wait_for(self._skip.wait(), timeout=track.duration)
            except asyncio.TimeoutError:
                pass                              # song ended naturally


# --------------------------------------------------------------------------- #
# Speaker: one server's connection to the station
# --------------------------------------------------------------------------- #
class Speaker:
    def __init__(self, vc: discord.VoiceClient, volume: float):
        self.vc = vc
        self.volume = volume

    def humans(self) -> int:
        channel = self.vc.channel
        return sum(1 for m in channel.members if not m.bot) if channel else 0

    def silence(self) -> None:
        if self.vc.is_playing() or self.vc.is_paused():
            self.vc.stop()

    def tune_in(self, track: Track, offset: float = 0.0) -> None:
        """Play `track` from `offset` seconds in (so late joiners hear the live position)."""
        self.silence()
        if not self.vc.is_connected() or self.humans() == 0:
            return                                # nobody listening: save the bandwidth
        before = f"-ss {offset:.2f}" if offset >= 1 else None
        source = discord.PCMVolumeTransformer(
            discord.FFmpegPCMAudio(str(track.path), before_options=before, options="-vn"),
            volume=self.volume,
        )
        try:
            self.vc.play(source, after=self._after)
        except discord.ClientException as exc:
            log.warning("Could not start playback: %s", exc)

    @staticmethod
    def _after(error: Optional[Exception]) -> None:
        if error:
            log.error("Playback error: %s", error)


# --------------------------------------------------------------------------- #
# The bot
# --------------------------------------------------------------------------- #
def fmt_time(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    return f"{seconds // 60}:{seconds % 60:02d}"


async def forever(name: str, factory: Callable[[], Awaitable[None]]) -> None:
    """Run a background job and restart it if it ever crashes."""
    while True:
        try:
            await factory()
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s crashed, restarting in 10s", name)
            await asyncio.sleep(10)


class RadioBot(discord.Client):
    def __init__(self) -> None:
        super().__init__(intents=discord.Intents.default())   # default includes voice states
        self.tree = app_commands.CommandTree(self)
        self.library = TrackLibrary(MUSIC_DIR, downloader.AUDIO_FORMAT)
        self.station = Station(self.library)
        self.speakers: dict[int, Speaker] = {}
        self.state: dict[str, int] = self._load_state()       # guild id -> voice channel id
        self.sync_lock = asyncio.Lock()
        self._restored = False
        self._closing = False
        self._tasks: list[asyncio.Task] = []

    # ---- persistence ------------------------------------------------------ #
    @staticmethod
    def _load_state() -> dict[str, int]:
        try:
            return {str(k): int(v) for k, v in json.loads(STATE_FILE.read_text()).items()}
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        try:
            STATE_FILE.write_text(json.dumps(self.state, indent=2))
        except OSError:
            log.exception("Could not save %s", STATE_FILE.name)

    # ---- lifecycle -------------------------------------------------------- #
    async def setup_hook(self) -> None:
        await self.tree.sync()
        self._tasks = [
            asyncio.create_task(forever("station", lambda: self.station.run(self._on_track_change))),
            asyncio.create_task(forever("playlist sync", self._sync_loop)),
        ]

    async def close(self) -> None:
        self._closing = True          # shutting down is not "being kicked": keep radio_state.json
        for task in self._tasks:
            task.cancel()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s, in %d server(s)", self.user, len(self.guilds))
        if not self._restored:
            self._restored = True
            await self._restore_channels()
        await self._update_presence()

    async def _restore_channels(self) -> None:
        for guild_id, channel_id in list(self.state.items()):
            channel = self.get_channel(channel_id)
            if not isinstance(channel, discord.VoiceChannel):
                log.info("Saved channel %s for server %s no longer exists, forgetting it", channel_id, guild_id)
                self.state.pop(guild_id, None)
                self._save_state()
                continue
            try:
                await self.tune(channel)
                log.info("Reconnected to #%s in %s", channel.name, channel.guild.name)
            except Exception:
                log.exception("Could not reconnect to #%s in %s", channel.name, channel.guild.name)

    # ---- the station ------------------------------------------------------ #
    async def _on_track_change(self, track: Track) -> None:
        log.info("On air: %s (%s)", track.title, fmt_time(track.duration))
        for speaker in list(self.speakers.values()):
            speaker.tune_in(track, 0)
        await self._update_presence()

    async def _update_presence(self) -> None:
        if not self.is_ready():
            return
        track = self.station.current
        activity = (
            discord.Activity(type=discord.ActivityType.listening, name=track.title[:120])
            if track else None
        )
        try:
            await self.change_presence(activity=activity)
        except Exception:
            log.debug("Could not update presence", exc_info=True)

    # ---- playlist sync ---------------------------------------------------- #
    async def sync_playlist(self) -> Optional[int]:
        """Run the downloader. Returns how many new tracks arrived, or None if a sync is already running."""
        if self.sync_lock.locked():
            return None
        async with self.sync_lock:
            log.info("Checking the YouTube playlist for new songs...")
            try:
                await asyncio.to_thread(
                    downloader.download_playlist,
                    downloader.PLAYLIST_URL,
                    downloader.OUTPUT_DIR,
                    downloader.AUDIO_FORMAT,
                    downloader.SLEEP_SECONDS,
                )
            except (Exception, SystemExit):
                log.exception("Playlist sync failed (the radio keeps playing what it has)")
            new = self.library.refresh()
            if new:
                log.info("%d new song(s) added to the rotation", len(new))
            return len(new)

    async def _sync_loop(self) -> None:
        await self.wait_until_ready()
        while True:
            await self.sync_playlist()
            await asyncio.sleep(max(SYNC_INTERVAL_MINUTES, 1) * 60)

    # ---- voice ------------------------------------------------------------ #
    async def tune(self, channel: discord.VoiceChannel) -> Speaker:
        """Connect (or move) to `channel` and tune in to what is on air."""
        guild = channel.guild
        vc = guild.voice_client
        if vc is not None and vc.is_connected():
            if vc.channel.id != channel.id:
                await vc.move_to(channel)
        else:
            vc = await channel.connect()

        speaker = self.speakers.get(guild.id)
        if speaker is None:
            speaker = self.speakers[guild.id] = Speaker(vc, DEFAULT_VOLUME)
        speaker.vc = vc

        self.state[str(guild.id)] = channel.id
        self._save_state()

        if self.station.current:
            speaker.tune_in(self.station.current, self.station.elapsed)
        return speaker

    async def leave(self, guild: discord.Guild) -> bool:
        self.speakers.pop(guild.id, None)
        self.state.pop(str(guild.id), None)
        self._save_state()
        vc = guild.voice_client
        if vc is None:
            return False
        await vc.disconnect(force=True)
        return True

    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState) -> None:
        guild_id = member.guild.id

        if member.id == self.user.id:
            # we were disconnected by a moderator (or the channel was deleted)
            if after.channel is None and not self._closing and guild_id in self.speakers:
                self.speakers.pop(guild_id, None)
                self.state.pop(str(guild_id), None)
                self._save_state()
            return

        speaker = self.speakers.get(guild_id)
        if speaker is None or not speaker.vc.is_connected():
            return
        if speaker.vc.channel not in (before.channel, after.channel):
            return

        if speaker.humans() == 0:
            speaker.silence()                                 # empty room: stop streaming
        elif not speaker.vc.is_playing() and self.station.current:
            speaker.tune_in(self.station.current, self.station.elapsed)   # first listener: go live


bot = RadioBot()


# --------------------------------------------------------------------------- #
# Slash commands
# --------------------------------------------------------------------------- #
def owner_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        return await interaction.client.is_owner(interaction.user)
    return app_commands.check(predicate)


@bot.tree.command(name="join", description="Tune the radio in to a voice channel")
@app_commands.describe(channel="Voice channel (defaults to the one you are in)")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def join(interaction: discord.Interaction, channel: Optional[discord.VoiceChannel] = None):
    if channel is None:
        voice = getattr(interaction.user, "voice", None)
        channel = voice.channel if voice else None
    if not isinstance(channel, discord.VoiceChannel):
        await interaction.response.send_message(
            "Join a voice channel first, or pick one in the command.", ephemeral=True)
        return

    perms = channel.permissions_for(interaction.guild.me)
    if not (perms.view_channel and perms.connect and perms.speak):
        await interaction.response.send_message(
            f"I need **View Channel**, **Connect** and **Speak** in {channel.mention}.", ephemeral=True)
        return

    await interaction.response.defer()
    try:
        await bot.tune(channel)
    except Exception:
        log.exception("Failed to join %s", channel)
        await interaction.followup.send("I couldn't connect to that channel. Check the bot logs.")
        return

    track = bot.station.current
    on_air = f"Now on air: **{track.title}**" if track else "We're off air at the moment, music starts soon."
    await interaction.followup.send(f"📻 Tuned in to {channel.mention}. {on_air}")


@bot.tree.command(name="leave", description="Switch the radio off in this server")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def leave(interaction: discord.Interaction):
    left = await bot.leave(interaction.guild)
    await interaction.response.send_message("📴 Radio off. See you!" if left else "I'm not in a voice channel here.")


@bot.tree.command(name="nowplaying", description="What is on air right now?")
async def nowplaying(interaction: discord.Interaction):
    track = bot.station.current
    if track is None:
        await interaction.response.send_message("📻 Off air: no songs in the library yet.")
        return
    await interaction.response.send_message(
        f"🎶 **{track.title}**\n`{fmt_time(bot.station.elapsed)} / {fmt_time(track.duration)}`"
        f"  •  {bot.library.count} songs in rotation"
    )


@bot.tree.command(name="volume", description="Set the radio volume for this server (0-100)")
@app_commands.describe(percent="0 to 100")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def volume(interaction: discord.Interaction, percent: app_commands.Range[int, 0, 100]):
    speaker = bot.speakers.get(interaction.guild.id)
    if speaker is None:
        await interaction.response.send_message("I'm not in a voice channel here.", ephemeral=True)
        return
    speaker.volume = percent / 100
    if isinstance(speaker.vc.source, discord.PCMVolumeTransformer):
        speaker.vc.source.volume = speaker.volume
    await interaction.response.send_message(f"🔊 Volume set to {percent}%.")


@bot.tree.command(name="skip", description="Skip the current song for every server (owner only)")
@owner_only()
async def skip(interaction: discord.Interaction):
    if bot.station.current is None:
        await interaction.response.send_message("Nothing is on air.", ephemeral=True)
        return
    bot.station.skip()
    await interaction.response.send_message("⏭️ Skipped.", ephemeral=True)


@bot.tree.command(name="sync", description="Check the YouTube playlist for new songs now (owner only)")
@owner_only()
async def sync(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    new = await bot.sync_playlist()
    if new is None:
        await interaction.followup.send("A sync is already running.")
    else:
        await interaction.followup.send(f"Sync finished: {new} new song(s). {bot.library.count} songs in rotation.")


@bot.tree.error
async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        text = "You need the **Manage Server** permission for that."
    elif isinstance(error, app_commands.CheckFailure):
        text = "Only the station owner can use that command."
    else:
        log.error("Command error", exc_info=error)
        text = "Something went wrong. Check the bot logs."
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


# --------------------------------------------------------------------------- #
def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if not TOKEN:
        sys.exit("DISCORD_TOKEN is missing. Copy env.example to .env and paste your bot token in it.")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found. Install ffmpeg (it includes ffprobe) and make sure it is on your PATH.")
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    bot.run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
