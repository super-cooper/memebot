from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase

import pytest

from memebot.commands.schedule import Poll, available, busy_times, download, make_slots


class ScheduleTest(IsolatedAsyncioTestCase):
    async def test_calendar(self) -> None:
        start = datetime(2030, 1, 1, tzinfo=UTC)
        end = start + timedelta(days=2)
        slots = make_slots(start, end, 120)
        busy = busy_times(
            b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:example
DTSTART:20300101T020000Z
DTEND:20300101T030000Z
RRULE:FREQ=DAILY;COUNT=2
END:VEVENT
END:VCALENDAR""",
            start,
            end,
        )
        choices = available(slots, busy)
        assert set(range(24)) - choices == {1, 13}
        poll = Poll(1, "Game", slots)
        poll.votes[1] = choices
        assert "0/1 free" in poll.summary().description
        assert len(poll.finish.options) == 24
        with pytest.raises(ValueError, match="slots"):
            make_slots(start, end, 5)

    async def test_only_google_feeds(self) -> None:
        with pytest.raises(ValueError, match="Unsupported"):
            await download("https://example.org/calendar/ical/feed.ics")
