"""Step-by-step visual walkthrough model for Nova.

The UI layer can render each instruction as a card/highlight. The user advances
manually. This module never clicks, types, or changes application state.
"""
from __future__ import annotations

from nova.walkthroughs.core import WalkthroughStep, Walkthrough, walkthrough_from_plan
