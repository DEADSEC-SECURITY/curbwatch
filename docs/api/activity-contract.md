# Selectable map history

Both GET `/api/activity` (account session required) and GET `/api/shared/activity` (restricted bearer token required) accept `day`, `hour` and `history_days`. The private route additionally supports `car_id`. Both unfiltered maps use the last verified Syracuse snapshot when available (`source: syracuse_public`). Vehicle-filtered results and pre-import fallback use `source: monitored_plates`.

`history_days` is 7,30,90,180,365 or 0. Default 90 corresponds to three months; 0 selects all verified history up to the chosen date. Windows include the end date and exactly N calendar dates in America/New_York; observations after that date are excluded. Invalid periods return HTTP 422. Period, hour and vehicle changes are read-only.

Response `period` includes `history_days`, `start`, `end`, `ticket_count` and `all_history`. `hourly_counts` contains 24 unweighted exact-hour totals for the selected period.

For city data, the comparable dates are dates in the selected period and published coverage that match the selected weekday. The selected date and the latest issue date are excluded from the estimate because they may be incomplete. For each street the score is the fraction of comparable dates with at least one ticket in the selected hour. A score requires a mapped street, at least one eligible ticket in the period and at least four comparable dates. `observed_days` is the denominator and `distinct_days` is the numerator. Outcomes marked dismissed, void or canceled are excluded from these metrics. `dataset` includes the row count, excluded-outcome count, source dates, last check, last import and sync failure flag.

Monitored-plate results keep the observed sample as their denominator. The score is the fraction of a street's ticketed dates with a ticket at the selected hour and requires at least three tickets across at least two dates at that hour. Both score types use cutoffs of 0.25 for moderate and 0.60 for high. These measures describe recorded street activity. A per-vehicle probability would require records of where and when vehicles parked.

Private `GET /api/tickets` pairs monitored tickets to city records by displayed `ticket_number` and returns the city's fields and import time under nullable `public_record`. Portal status, amounts, issue time and notifications use the existing monitored ticket fields.

The Syracuse layer encodes its issue clock time as UTC in the raw ArcGIS field. Comparisons to portal records in winter and summer showed that the encoded clock is Syracuse local time. The importer preserves the raw milliseconds and interprets the wall clock in America/New_York before building hour and weekday summaries.

Shared responses allowlist aggregate fields and geometry only. They never return license plates, emails, user records, car IDs, individual ticket rows or exact issue timestamps. Period/date changes cannot bypass restricted-link expiry/revocation.
