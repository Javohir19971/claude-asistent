"""Posts that the owner approved in advance, published one by one at fixed times.

The queue is a JSON file in the data directory, so it needs a volume to survive a deployment.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as Time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional, Sequence

from .store import JsonFile

log = logging.getLogger(__name__)

# A slot missed for longer than this, because the bot was down, is skipped.
GRACE = timedelta(hours=2)
CHECK_SECONDS = 20

_MONTHS = (
    "yanvar", "fevral", "mart", "aprel", "may", "iyun",
    "iyul", "avgust", "sentabr", "oktabr", "noyabr", "dekabr",
)  # fmt: skip
_DAY_MONTH = re.compile(
    r"(?<!\d)(\d{1,2})[- ]?(" + "|".join(_MONTHS) + r")(?:\w*[ ,]+(20\d\d))?", re.IGNORECASE
)
_ISO = re.compile(r"(?<!\d)(20\d\d)-(\d\d)-(\d\d)(?!\d)")
_NUMERIC = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(20\d\d)(?!\d)")


@dataclass
class QueuedPost:
    key: int  # id of the draft message
    text: str
    entities: List[Dict[str, Any]] = field(default_factory=list)
    photo: Optional[str] = None
    deadline: str = ""  # ISO date of the earliest future date in the text

    @property
    def title(self) -> str:
        line = self.text.strip().splitlines()[0] if self.text.strip() else ""
        return line if len(line) <= 60 else line[:59] + "…"

    def expired(self, day: date) -> bool:
        return bool(self.deadline) and day.isoformat() > self.deadline


def find_deadline(text: str, today: date) -> str:
    """The earliest date in the text that is not over yet, or ""."""
    found = []
    for day, month, year in _DAY_MONTH.findall(text):
        number = _MONTHS.index(month.lower()) + 1
        years = [int(year)] if year else [today.year, today.year + 1]
        dates = [_date(y, number, int(day)) for y in years]
        # Without a year the next such day is meant.
        found += [value for value in dates if value and value >= today][:1]
    numeric = [(int(y), int(m), int(d)) for d, m, y in _NUMERIC.findall(text)]
    numeric += [(int(y), int(m), int(d)) for y, m, d in _ISO.findall(text)]
    for year, month, day in numeric:
        value = _date(year, month, day)
        if value and value >= today:
            found.append(value)
    return min(found).isoformat() if found else ""


def _date(year: int, month: int, day: int) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


class PostQueue:
    def __init__(
        self,
        path: Path,
        times: Sequence[Time],
        *,
        persistent: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.times = sorted(times)
        self.persistent = persistent
        self.clock = clock
        self._file = JsonFile(path)
        data = self._file.read({})
        self.posts: List[QueuedPost] = []
        for raw in data.get("posts") or []:
            try:
                self.posts.append(QueuedPost(**raw))
            except TypeError:
                log.error("A damaged entry of the post queue was skipped")
        last = data.get("last_slot")
        # Slots up to this moment are done.
        self._last_slot = float(last) if isinstance(last, (int, float)) else clock()

    def _save(self) -> None:
        self._file.write({"posts": [asdict(p) for p in self.posts], "last_slot": self._last_slot})

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock()).astimezone()

    def add(self, post: QueuedPost) -> None:
        post.deadline = find_deadline(post.text, self.now().date())
        self.posts.append(post)
        self._save()

    def remove(self, key: int) -> Optional[QueuedPost]:
        for post in self.posts:
            if post.key == key:
                self.posts.remove(post)
                self._save()
                return post
        return None

    def put_back(self, post: QueuedPost) -> None:
        self.posts.insert(0, post)
        self._save()

    def slots(self) -> Iterator[datetime]:
        """The coming publishing times."""
        now = self.now()
        day = now.date()
        while True:
            for moment in self.times:
                slot = datetime.combine(day, moment).astimezone()
                if slot > now:
                    yield slot
            day += timedelta(days=1)

    def due(self) -> Optional[QueuedPost]:
        """Takes the next post out of the queue if its time has come.

        It is removed before it is published: after a crash it is better to miss a post than to
        publish it twice.
        """
        now = self.now()
        passed = [
            slot
            for day in (now.date() - timedelta(days=1), now.date())
            for slot in (datetime.combine(day, moment).astimezone() for moment in self.times)
            if slot <= now
        ]
        if not passed or passed[-1].timestamp() <= self._last_slot:
            return None
        self._last_slot = passed[-1].timestamp()
        post = self.posts.pop(0) if self.posts and now - passed[-1] <= GRACE else None
        self._save()
        return post

    async def run(self, publish: Callable[[QueuedPost], Awaitable[None]]) -> None:
        while True:
            try:
                post = self.due()
                if post:
                    await publish(post)
            except Exception:  # the schedule must go on
                log.exception("Publishing from the queue failed")
            await asyncio.sleep(CHECK_SECONDS)


def describe_slot(slot: datetime, today: date) -> str:
    days = (slot.date() - today).days
    name = {0: "bugun", 1: "ertaga"}.get(days) or f"{slot.day}-{_MONTHS[slot.month - 1]}"
    return f"{name} {slot:%H:%M}"
