"""Shared tmux projection names without loading activity evidence detectors."""

ACTIVITY_MARKER_OPTION = "@tmux-window-wrap-activity"
ACTIVITY_WAITING_OPTION = "@tmux-window-wrap-waiting"
ACTIVITY_REPORTER_OPTION = "@tmux-window-wrap-activity-reporter"
ACTIVITY_UPDATED_AT_OPTION = "@tmux-window-wrap-activity-updated-at"
ACTIVITY_RECORD_OPTION = "@tmux-window-wrap-activity-record"
PANE_AGENT_OPTION = "@tmux-window-wrap-agent"
ACTIVITY_OPTIONS = (
    ACTIVITY_WAITING_OPTION,
    ACTIVITY_MARKER_OPTION,
    ACTIVITY_REPORTER_OPTION,
    ACTIVITY_UPDATED_AT_OPTION,
    ACTIVITY_RECORD_OPTION,
)
PANE_IDENTITY_OWNER_OPTION = "@aipane-ident-owner"
PANE_IDENTITY_CHIP_OPTION = "@aipane-ident-chip"
PANE_IDENTITY_TONE_OPTION = "@aipane-ident-tone"
PANE_IDENTITY_RECORD_OPTION = "@aipane-ident-record"
IDENTITY_OPTIONS = (
    PANE_IDENTITY_OWNER_OPTION,
    PANE_IDENTITY_CHIP_OPTION,
    PANE_IDENTITY_TONE_OPTION,
    PANE_IDENTITY_RECORD_OPTION,
)
ACTIVITY_FIELD_SEPARATOR = "\x1f"


class ActivityError(RuntimeError):
    """Base error for the Agent Activity interface."""
