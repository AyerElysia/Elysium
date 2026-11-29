"""Historical aliases for recognizing previously saved summaries."""

from .context_stewardship import (
    LEGACY_SUMMARY_CLOSE as SUMMARY_CLOSE,
)
from .context_stewardship import (
    LEGACY_SUMMARY_INTRO as SUMMARY_INTRO,
)
from .context_stewardship import (
    LEGACY_SUMMARY_OPEN as SUMMARY_OPEN,
)
from .context_stewardship import (
    is_legacy_summary_payload as is_summary_payload,
)

__all__ = ["SUMMARY_CLOSE", "SUMMARY_INTRO", "SUMMARY_OPEN", "is_summary_payload"]
