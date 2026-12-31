import asyncio
from dataclasses import dataclass, field
import re
import discord
from config import settings

_REACT_TAG_RE = re.compile(r"^\s*\[REACT:\s*([^\]]{1,8}?)\s*\]\s*", re.IGNORECASE)
_SPEAKER_TAG_RE = re.compile(r"^\s*\[Speaker:\s*[^\]]+\]\s*", re.IGNORECASE)
_MAX_BUBBLES = 4


@dataclass
class BrainReply:
    """Structured response supporting multi-bubble texting and optional emoji reaction."""

    bubbles: list = field(default_factory=list)
    reaction: str = None
    spoken_text: str = ""
    tool_events: list = field(default_factory=list)


def _strip_leading_name_prefix(text, speaker_names):
    cleaned = _SPEAKER_TAG_RE.sub("", text).strip()
    if not speaker_names:
        return cleaned

    escaped = "|".join(re.escape(name) for name in speaker_names if name)
    if not escaped:
        return cleaned
    pattern = re.compile(rf"^\s*(?:{escaped})\s*:\s*", re.IGNORECASE)
    return pattern.sub("", cleaned).strip()


def parse_human_reply(raw_text, speaker_names=()):
    """Parse model output into natural chat bubbles and an optional emoji reaction."""
    text = (raw_text or "").strip()
    if not text:
        return BrainReply(bubbles=[], spoken_text="")

    reaction = None
    react_match = _REACT_TAG_RE.match(text)
    if react_match:
        candidate = react_match.group(1).strip()
        if 1 <= len(candidate) <= 4 and candidate.isascii() is False:
            reaction = candidate
        text = text[react_match.end() :].strip()

    names_to_strip = tuple(
        dict.fromkeys(
            [n.strip() for n in speaker_names if n and n.strip()]
            + [settings.ASSISTANT_NAME, "Elysia", "Syna", "Assistant"]
        )
    )

    if "|||" in text:
        parts = [p.strip() for p in text.split("|||")]
    elif "```" not in text and len(text) > 260 and "\n\n" in text:
        parts = [p.strip() for p in text.split("\n\n")]
    else:
        parts = [text]

    bubbles = []
    for part in parts:
        cleaned = _strip_leading_name_prefix(part, names_to_strip)
        if cleaned:
            bubbles.append(cleaned)
        if len(bubbles) >= _MAX_BUBBLES:
            break

    if not bubbles and reaction is None:
        return BrainReply(bubbles=[], spoken_text="")

    return BrainReply(
        bubbles=bubbles,
        reaction=reaction,
        spoken_text=" ".join(bubbles),
    )


class HumanChatController:
    """Handles message batching/debouncing, typing pacing, and bubble interruption."""

    def __init__(self, debounce_sec=None):
        self.debounce_sec = (
            float(debounce_sec)
            if debounce_sec is not None
            else settings.HUMAN_DEBOUNCE_SEC
        )
        self.active_channels = set()
        self._pending_buffers = {}
        self._pending_tasks = {}
        self._sending_tasks = {}

    def enable_channel(self, channel_id):
        self.active_channels.add(int(channel_id))

    def disable_channel(self, channel_id):
        self.active_channels.discard(int(channel_id))

    def is_active(self, channel_id):
        return int(channel_id) in self.active_channels

    def interrupt_channel(self, channel_id):
        """Cancel any in-flight multi-bubble send task when new user input arrives."""
        key = int(channel_id)
        task = self._sending_tasks.pop(key, None)
        if task and not task.done():
            task.cancel()

    def queue_message(self, message, cleaned_text, mode, callback, delay_override=None):
        """Debounce rapid consecutive messages from the same user in a channel."""
        self.interrupt_channel(message.channel.id)

        key = (int(message.channel.id), int(message.author.id))
        buf = self._pending_buffers.get(key)
        if buf is None:
            buf = {"messages": [], "texts": [], "mode": mode}
            self._pending_buffers[key] = buf

        buf["messages"].append(message)
        buf["texts"].append(cleaned_text)
        if mode == "assistant":
            buf["mode"] = "assistant"

        existing = self._pending_tasks.get(key)
        if existing and not existing.done():
            existing.cancel()

        delay = self.debounce_sec if delay_override is None else float(delay_override)

        async def flush():
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return

            batch = self._pending_buffers.pop(key, None)
            self._pending_tasks.pop(key, None)
            if not batch or not batch["texts"]:
                return

            combined_text = "\n".join(batch["texts"]).strip()
            last_message = batch["messages"][-1]
            await callback(last_message, combined_text, batch["mode"])

        self._pending_tasks[key] = asyncio.create_task(flush())

    async def send_bubbles(
        self, channel, reply, reference_message=None, use_reply_on_first=True
    ):
        """Send multi-bubble replies with natural typing delays and safe mentions."""
        if reply.reaction and reference_message is not None:
            try:
                await reference_message.add_reaction(reply.reaction)
            except discord.HTTPException:
                pass

        if not reply.bubbles:
            return

        allowed = discord.AllowedMentions(everyone=False, roles=False, users=True)
        channel_key = int(channel.id)
        current_task = asyncio.current_task()
        self._sending_tasks[channel_key] = current_task

        try:
            for idx, bubble in enumerate(reply.bubbles):
                # Keep typing duration proportional yet snappy.
                typing_time = min(max(len(bubble) * 0.022, 0.45), 1.8)
                async with channel.typing():
                    await asyncio.sleep(typing_time)

                if idx == 0 and use_reply_on_first and reference_message is not None:
                    try:
                        await reference_message.reply(
                            bubble, mention_author=False, allowed_mentions=allowed
                        )
                    except discord.HTTPException:
                        await channel.send(bubble, allowed_mentions=allowed)
                else:
                    await channel.send(bubble, allowed_mentions=allowed)

                if idx < len(reply.bubbles) - 1:
                    gap = min(max(len(reply.bubbles[idx + 1]) * 0.012, 0.45), 1.0)
                    await asyncio.sleep(gap)
        except asyncio.CancelledError:
            return
        finally:
            if self._sending_tasks.get(channel_key) is current_task:
                self._sending_tasks.pop(channel_key, None)

    def cancel_all(self):
        """Cancel all pending debounce and bubble-sending tasks during shutdown."""
        for task in list(self._pending_tasks.values()):
            if not task.done():
                task.cancel()
        for task in list(self._sending_tasks.values()):
            if not task.done():
                task.cancel()
        self._pending_tasks.clear()
        self._sending_tasks.clear()
        self._pending_buffers.clear()
