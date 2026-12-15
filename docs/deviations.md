# Logged deviations

Review findings consciously left unfixed, with what would reopen them.

- 2026-12-15, fix/chat-clock-tick, M1 `speculative`: every board broadcast still rebuilds the whole chat list (`renderRows`). Reopen if the widget renderer climbs again on busy days; the fix is to update changed rows in place.
