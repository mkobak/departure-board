"""Layout constants for the departure board display."""

# Board size defaults (can override with CLI)
DEFAULT_ROWS = 64
DEFAULT_COLS = 128

# Layout constants
LINE_ID_DEST_GAP = 5
DEST_MINS_GAP = 4
RIGHT_MARGIN = 1
MIN_IDENT_CHARS = 2
BOARD_MARGIN = 1  # ensure 1px dark border on all sides

# Shared screen layout (departures, direct trains, weather): one blank pixel on every
# side, so content runs from x=BOARD_MARGIN to x=cols-1-BOARD_MARGIN (1..126).
HEADER_Y = BOARD_MARGIN       # header text rows 1..7, descenders down to 9
RULE_Y = 11                   # rule under the header
CONTENT_TOP = RULE_Y + 3      # first content row: two blank rows under the rule
DEPARTURE_PITCH = 10          # five departure rows at 14, 24, 34, 44, 54
