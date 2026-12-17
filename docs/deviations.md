# Logged deviations

Review findings consciously left unfixed, with what would reopen them.

- 2026-12-17, fix/widget-clock-tick, `speculative`: the server broadcasts the whole board (400 rows, ~257 KB) for a one-row change, and about one broadcast in six repeats the rows unchanged. Pages now rebuild only changed rows, so this costs bandwidth and a JSON parse, not DOM. Reopen if the socket traffic matters; the fix is a row delta frame or skipping unchanged broadcasts.
