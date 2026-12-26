"""Workstation preferences shared by the launcher and both server modes."""

import json
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

MIN_BAR_WIDTH = 420
MAX_BAR_WIDTH = 16384


def _write(path: Path, values: dict[str, bool | int | float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}-{uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(values), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class BarPreference:
    bar_enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.bar_enabled, bool):
            raise ValueError("悬浮条开关必须是布尔值。")

    @classmethod
    def load(cls, data_root: Path) -> "BarPreference":
        try:
            saved = json.loads((data_root / "workstation.json").read_text(encoding="utf-8"))
            return cls(saved["bar_enabled"])
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            return cls()

    def save(self, data_root: Path) -> None:
        _write(data_root / "workstation.json", {"bar_enabled": self.bar_enabled})


@dataclass(frozen=True)
class BarWidthPreference:
    """Persist the bar width in logical pixels, independent of the current monitor's scaling."""

    width: int = 496

    def __post_init__(self) -> None:
        if type(self.width) is not int or not MIN_BAR_WIDTH <= self.width <= MAX_BAR_WIDTH:
            raise ValueError(f"悬浮条宽度必须是 {MIN_BAR_WIDTH} 到 {MAX_BAR_WIDTH} 之间的整数。")

    @classmethod
    def load(cls, data_root: Path) -> "BarWidthPreference":
        try:
            saved = json.loads((data_root / "bar-width.json").read_text(encoding="utf-8"))
            return cls(saved["width"])
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            return cls()

    def save(self, data_root: Path) -> None:
        _write(data_root / "bar-width.json", {"width": self.width})


def _travel(area: tuple[int, int, int, int], size: tuple[int, int]) -> tuple[int, int]:
    """Available travel of the bar's top-left corner inside the work area."""
    left, top, right, bottom = area
    width, height = size
    if any(type(v) is not int for v in (*area, *size)) or width < 0 or height < 0:
        raise ValueError("工作区和悬浮条尺寸必须使用有效的像素值。")
    return max(0, right - left - width), max(0, bottom - top - height)


@dataclass(frozen=True)
class BarPositionPreference:
    """Position within the bar's available travel, independent of screen resolution."""

    x: float
    y: float

    def __post_init__(self) -> None:
        if any(type(v) not in (int, float) or not 0 <= v <= 1 for v in (self.x, self.y)):
            raise ValueError("悬浮条位置比例必须是 0 到 1 之间的数字。")

    @classmethod
    def load(cls, data_root: Path) -> "BarPositionPreference | None":
        try:
            saved = json.loads((data_root / "bar-position.json").read_text(encoding="utf-8"))
            return cls(saved["x"], saved["y"])
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            return None

    def save(self, data_root: Path) -> None:
        _write(data_root / "bar-position.json", {"x": self.x, "y": self.y})

    @classmethod
    def from_pixels(
        cls, xy: tuple[int, int], area: tuple[int, int, int, int], size: tuple[int, int],
    ) -> "BarPositionPreference":
        x, y = xy
        if type(x) is not int or type(y) is not int:
            raise ValueError("悬浮条坐标必须是整数像素。")
        dx, dy = _travel(area, size)
        return cls(
            min(dx, max(0, x - area[0])) / dx if dx else 0.0,
            min(dy, max(0, y - area[1])) / dy if dy else 0.0,
        )

    def to_pixels(self, area: tuple[int, int, int, int], size: tuple[int, int]) -> tuple[int, int]:
        dx, dy = _travel(area, size)
        # Round nonnegative offsets before adding a possibly negative monitor origin.
        return area[0] + int(self.x * dx + 0.5), area[1] + int(self.y * dy + 0.5)


@dataclass(frozen=True)
class PreviewPreference:
    preview_enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.preview_enabled, bool):
            raise ValueError("思考预览开关必须是布尔值。")

    @classmethod
    def load(cls, data_root: Path) -> "PreviewPreference":
        # Keep the old floating bar's preference, including its privacy-safe error handling.
        try:
            saved = json.loads((data_root / "preview.json").read_text(encoding="utf-8"))
            return cls(saved["show"])
        except FileNotFoundError:
            return cls()
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            return cls(False)

    def save(self, data_root: Path) -> None:
        _write(data_root / "preview.json", {"show": self.preview_enabled})
