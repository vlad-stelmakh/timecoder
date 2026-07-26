"""Полуавтоматическая проверка таймкодов по превью-кадрам.

Каркас, не зависящий от Telegram: держит список голов с текущими секундами,
позволяет двигать таймкод (`nudge`), подтверждать (`confirm`) и отдаёт кадр
текущего гола из нужного видео (1-й/2-й тайм).
"""

from __future__ import annotations

from dataclasses import dataclass

from generator import goal_to_seconds
from parser import Goal, Half
from video import FrameSource


@dataclass
class Timecode:
    goal: Goal
    seconds: int


class ConfirmSession:
    def __init__(
        self,
        goals: list[Goal],
        first_source: FrameSource,
        second_source: FrameSource,
    ) -> None:
        self.items: list[Timecode] = [
            Timecode(goal=g, seconds=goal_to_seconds(g)) for g in goals
        ]
        self.first_source = first_source
        self.second_source = second_source
        self.index = 0

    def total(self) -> int:
        return len(self.items)

    def done(self) -> bool:
        return self.index >= len(self.items)

    def current(self) -> Timecode:
        if self.done():
            raise IndexError("Все голы уже подтверждены.")
        return self.items[self.index]

    def _source_for(self, goal: Goal) -> FrameSource:
        return self.first_source if goal.half == Half.FIRST else self.second_source

    def frame(self) -> bytes:
        cur = self.current()
        return self._source_for(cur.goal).frame_at(cur.seconds)

    def nudge(self, delta: int) -> int:
        cur = self.current()
        cur.seconds = max(0, cur.seconds + int(delta))
        return cur.seconds

    def confirm(self) -> bool:
        """Подтвердить текущий гол. Возвращает True, если это был последний."""
        self.index += 1
        return self.done()

    def results(self) -> list[Timecode]:
        return self.items

    def close(self) -> None:
        for source in {self.first_source, self.second_source}:
            try:
                source.close()
            except Exception:  # noqa: BLE001 - закрытие не должно ронять бота
                pass
