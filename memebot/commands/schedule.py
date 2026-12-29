"""Opt-in availability polls. Never store calendar URLs or event descriptions."""

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit

import aiohttp
import discord
import recurring_ical_events
from discord import app_commands
from icalendar import Calendar

schedule = app_commands.Group(
    name="schedule", description="Find a time to play together"
)
type Interval = tuple[datetime, datetime]
calendars: dict[int, tuple[datetime, datetime, list[Interval]]] = {}


def utc(value: date) -> datetime:
    if not isinstance(value, datetime):
        return datetime.combine(value, time.min, UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def busy_times(data: bytes, start: datetime, end: datetime) -> list[Interval]:
    calendar = Calendar.from_ical(data)
    if calendar.name != "VCALENDAR":
        raise ValueError("Invalid calendar")
    result = []
    for item in recurring_ical_events.of(calendar).between(start, end):
        if item.get("TRANSP") == "TRANSPARENT" or item.get("STATUS") == "CANCELLED":
            continue
        result.append((utc(item.start), utc(item.end)))
    return result


def available(slots: list[Interval], busy: list[Interval]) -> set[int]:
    return {
        i
        for i, (start, end) in enumerate(slots)
        if not any(start < stop and begin < end for begin, stop in busy)
    }


def make_slots(start: datetime, end: datetime, minutes: int) -> list[Interval]:
    if not 5 <= minutes <= 1440:
        raise ValueError("Use a duration of 5 to 1440 minutes.")
    step = timedelta(minutes=minutes)
    count = (end - start) // step
    if not 1 <= count <= 25:
        raise ValueError("Choose a range containing 1-25 full time slots.")
    return [(start + i * step, start + (i + 1) * step) for i in range(count)]


async def download(url: str) -> bytes:
    # Only allow the provider's direct ICS endpoint. Never follow redirects.
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "calendar.google.com"
        or not parts.path.startswith("/calendar/ical/")
        or not parts.path.endswith(".ics")
    ):
        raise ValueError("Unsupported calendar address")
    async with (
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session,
        session.get(url, allow_redirects=False) as response,
    ):
        if response.status != 200:
            raise ValueError("Calendar unavailable")
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            data.extend(chunk)
            if len(data) > 2_000_000:
                raise ValueError("Calendar too large")
        return bytes(data)


class CalendarForm(discord.ui.Modal, title="Import Google Calendar availability"):
    link = discord.ui.TextInput(
        label="Private iCal address (Google Calendar)", max_length=1500
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        start = datetime.now(UTC)
        end = start + timedelta(days=60)
        try:
            data = await download(self.link.value.strip())
            busy = await asyncio.to_thread(busy_times, data, start, end)
        except Exception:
            # Calendar URLs are credentials. Do not include them in error logs.
            await interaction.followup.send(
                "Cannot import this Google iCal feed. Try manual voting.",
                ephemeral=True,
            )
            return
        calendars[interaction.user.id] = (start, end, busy)
        await interaction.followup.send(
            "Imported 60 days of busy times into memory. Use `Vote from calendar` in a poll to share availability. "
            "Use /schedule remove to forget this snapshot.",
            ephemeral=True,
        )


class Poll(discord.ui.View):
    def __init__(self, owner: int, name: str, slots: list[Interval]) -> None:
        super().__init__(timeout=3600)
        self.owner = owner
        self.name = name
        self.slots = slots
        self.votes: dict[int, set[int]] = {}
        self.lock = asyncio.Lock()
        self.closed = False
        for i, (start, _) in enumerate(slots):
            for menu in (self.vote, self.finish):
                menu.add_option(
                    label=start.strftime("%Y-%m-%d %H:%M UTC"), value=str(i)
                )
        self.vote.max_values = len(slots)

    def summary(self) -> discord.Embed:
        rows = []
        for i, (start, end) in enumerate(self.slots):
            count = sum(i in choices for choices in self.votes.values())
            rows.append(
                f"<t:{int(start.timestamp())}:f> - <t:{int(end.timestamp())}:t> · {count}/{len(self.votes)} free"
            )
        return discord.Embed(title=self.name, description="\n".join(rows))

    async def record(self, interaction: discord.Interaction, choices: set[int]) -> None:
        async with self.lock:
            if self.closed:
                await interaction.response.send_message("Poll closed.", ephemeral=True)
                return
            self.votes[interaction.user.id] = choices
            await interaction.response.edit_message(embed=self.summary(), view=self)

    @discord.ui.select(placeholder="Select all times you are free", min_values=0)
    async def vote(
        self, interaction: discord.Interaction, menu: discord.ui.Select
    ) -> None:
        await self.record(interaction, {int(value) for value in menu.values})

    @discord.ui.button(label="Vote from calendar")
    async def calendar(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        snapshot = calendars.get(interaction.user.id)
        if (
            not snapshot
            or self.slots[0][0] < snapshot[0]
            or self.slots[-1][1] > snapshot[1]
        ):
            await interaction.response.send_message(
                "Import a calendar with /schedule add covering these slots.",
                ephemeral=True,
            )
            return
        await self.record(interaction, available(self.slots, snapshot[2]))

    @discord.ui.select(placeholder="Organizer: create event for this time")
    async def finish(
        self, interaction: discord.Interaction, menu: discord.ui.Select
    ) -> None:
        if (
            interaction.user.id != self.owner
            or not interaction.guild
            or not interaction.permissions.create_events
        ):
            await interaction.response.send_message(
                "Only the organizer with Create Events can do this.", ephemeral=True
            )
            return
        start, end = self.slots[int(menu.values[0])]
        async with self.lock:
            if self.closed or start <= datetime.now(UTC):
                await interaction.response.send_message(
                    "Poll closed or time already passed.", ephemeral=True
                )
                return
            await interaction.response.defer()
            try:
                event = await interaction.guild.create_scheduled_event(
                    name=self.name,
                    start_time=start,
                    end_time=end,
                    entity_type=discord.EntityType.external,
                    location="Discord",
                    privacy_level=discord.PrivacyLevel.guild_only,
                )
            except discord.HTTPException:
                await interaction.followup.send(
                    "Could not create the event. Check bot permissions.", ephemeral=True
                )
                return
            self.closed = True
            self.stop()
            await interaction.edit_original_response(content=event.url, view=None)


class EventForm(discord.ui.Modal, title="Schedule an event"):
    name = discord.ui.TextInput(label="Event name", min_length=2, max_length=100)
    start = discord.ui.TextInput(label="Start UTC (YYYY-MM-DD HH:MM)")
    end = discord.ui.TextInput(label="End UTC (YYYY-MM-DD HH:MM)")
    duration = discord.ui.TextInput(
        label="Duration in minutes", default="60", max_length=4
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            start, end = [
                datetime.strptime(field.value, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
                for field in (self.start, self.end)
            ]
            if start <= datetime.now(UTC):
                raise ValueError
            slots = make_slots(start, end, int(self.duration.value))
        except ValueError:
            await interaction.response.send_message(
                "Enter future UTC dates and 1-25 slots of 5-1440 minutes.",
                ephemeral=True,
            )
            return
        poll = Poll(interaction.user.id, self.name.value, slots)
        await interaction.response.send_message(embed=poll.summary(), view=poll)


@schedule.command(name="add", description="Import a Google Calendar snapshot privately")
async def add(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(CalendarForm())


@schedule.command(name="remove", description="Forget your imported calendar snapshot")
async def remove(interaction: discord.Interaction) -> None:
    calendars.pop(interaction.user.id, None)
    await interaction.response.send_message("Calendar removed.", ephemeral=True)


@schedule.command(name="event", description="Start a poll for a server event")
@app_commands.checks.has_permissions(create_events=True)
async def event(interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        await interaction.response.send_message(
            "Use this command in a server.", ephemeral=True
        )
        return
    await interaction.response.send_modal(EventForm())
