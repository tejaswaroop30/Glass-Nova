"""nova.walkthroughs.core - Core walkthrough data structures.

Defines the display-only model for step-by-step guided walkthroughs:
- WalkthroughStep: A single guidance step with optional UI element targeting
- Walkthrough: A complete guided sequence with navigation state

Walkthroughs are guidance-only: the UI renders instructions and optional
highlights; no clicks, typing, or state changes are performed by this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Any


@dataclass
class WalkthroughStep:
    """A single step in a guided walkthrough.

    Attributes:
        title: Brief step title (e.g., "Open Settings").
        instruction: Full user-facing instruction text.
        target_label: Optional accessible name of the UI element to highlight
            (e.g., "Settings" button). Used by the UI for visual highlighting.
        caution: Optional safety note or prerequisite warning.
    """
    title: str
    instruction: str
    target_label: Optional[str] = None
    caution: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serializable dictionary."""
        return {
            "title": self.title,
            "instruction": self.instruction,
            "target_label": self.target_label,
            "caution": self.caution,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WalkthroughStep":
        """Create a WalkthroughStep from a dictionary."""
        return cls(
            title=str(data.get("title", "")).strip(),
            instruction=str(data.get("instruction", "")).strip(),
            target_label=data.get("target_label"),
            caution=data.get("caution"),
        )

    def __post_init__(self):
        self.title = str(self.title or "").strip()
        self.instruction = str(self.instruction or "").strip()
        self.target_label = self.target_label.strip() if isinstance(self.target_label, str) else None
        self.caution = self.caution.strip() if isinstance(self.caution, str) else None


class Walkthrough:
    """A complete guided walkthrough with navigation state.

    Walkthroughs are guidance-only: they provide step-by-step instructions
    with optional UI element highlights. They never click, type, or change
    application state. The user advances manually through steps.

    Attributes:
        title: Walkthrough title (e.g., "How to enable Dark Mode").
        steps: List of WalkthroughStep objects in order.
        index: Current step index (0-based).
        active: Whether the walkthrough is currently active.
        paused: Whether the walkthrough is temporarily paused.
    """
    def __init__(self, title: str, steps: list[WalkthroughStep]):
        if not steps:
            raise ValueError("A walkthrough needs at least one step.")
        self.title = str(title or "").strip()
        self.steps = list(steps)
        self.index = 0
        self.active = True
        self.paused = False

    @property
    def current(self) -> Optional[WalkthroughStep]:
        """Return the current step, or None if not active."""
        if not self.active:
            return None
        if not self.steps:
            return None
        if self.index < 0 or self.index >= len(self.steps):
            return None
        return self.steps[self.index]

    @property
    def progress(self) -> tuple[int, int]:
        """Return (current_step_1_based, total_steps)."""
        return self.index + 1, len(self.steps)

    def next(self) -> Optional[WalkthroughStep]:
        """Advance to the next step. Returns the new current step, or None if finished."""
        if not self.active:
            return None
        if self.index + 1 >= len(self.steps):
            self.active = False
            return None
        self.index += 1
        return self.current

    def back(self) -> Optional[WalkthroughStep]:
        """Go back to the previous step. Returns the new current step."""
        if self.active:
            self.index = max(0, self.index - 1)
        return self.current

    def pause(self) -> None:
        """Pause the walkthrough (keeps current step visible)."""
        if self.active:
            self.paused = True

    def resume(self) -> None:
        """Resume a paused walkthrough."""
        if self.active:
            self.paused = False

    def stop(self) -> None:
        """Stop the walkthrough and reset state."""
        self.active = False
        self.paused = False
        self.index = 0

    def __repr__(self) -> str:
        status = "active" if self.active else "stopped"
        if self.paused:
            status += " (paused)"
        return f"Walkthrough(title={self.title!r}, step={self.index+1}/{len(self.steps)}, {status})"


def walkthrough_from_plan(title: str, plan: list[dict]) -> Walkthrough:
    """Convert an AI-generated guidance plan into a Walkthrough.

    Args:
        title: Walkthrough title.
        plan: List of step dictionaries with keys:
            - "title": Step title (required)
            - "instruction" or "description": Instruction text (required)
            - "target_label": Optional UI element label to highlight
            - "caution": Optional safety note

    Returns:
        A new Walkthrough instance ready for display and navigation.

    Raises:
        ValueError: If plan is empty or contains no valid steps.
    """
    if not plan:
        raise ValueError("Plan cannot be empty.")

    steps = []
    for item in plan:
        if not isinstance(item, dict):
            continue
        steps.append(WalkthroughStep(
            title=str(item.get("title") or "Next step").strip(),
            instruction=str(item.get("instruction") or item.get("description") or "").strip(),
            target_label=item.get("target_label"),
            caution=item.get("caution"),
        ))

    if not steps:
        raise ValueError("Plan contains no valid steps.")

    return Walkthrough(title=title, steps=steps)


__all__ = ["WalkthroughStep", "Walkthrough", "walkthrough_from_plan"]