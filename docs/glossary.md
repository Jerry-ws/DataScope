# Business glossary

Definitions used throughout DataScope's analyses and Text-to-SQL questions. When a question uses one of these terms
without defining it, this is the intended meaning. Part of the AI analyst's retrieval knowledge base (one chunk per `##`).

## Revenue
Revenue = `sum(total_amount)`: everything charged to passengers. "Fare" alone means `fare_amount` (metered fare).
"Revenue per trip" = sum(total_amount) / count(*). "Revenue per active hour" of a zone = revenue / number of clock hours
in which the zone had at least one pickup.

## Tip rate
Tip rate = `sum(tip_amount) / sum(fare_amount)` (a weighted ratio), usually computed on credit-card trips
(payment_type = 1) because cash tips are not recorded. "Average tip rate per trip" = avg(tip_amount / fare_amount) with
fare_amount > 0 is a different quantity; use it only when asked for a per-trip average.

## Ratios and percentages
A "share", "fraction" or "ratio" is a number between 0 and 1. Express as 0-100 only when the question says percent.

## Rush hours and time of day
- Morning rush: pickup hours 7, 8 and 9 on weekdays.
- Evening rush: pickup hours 16 to 19 inclusive.
- Night: pickup hours 0-5. Weekend: pickup_dow 6 (Saturday) and 7 (Sunday).
- A week starts on Monday (`date_trunc('week', ...)`).

## Rainy hour, heavy rain, cold hour
- Rainy hour: `is_rain` (precipitation >= 0.1 mm in that hour). Dry hour: NOT is_rain.
- Heavy rain: precipitation_mm >= 2.5 in the hour. Light rain: 0.1 <= precipitation_mm < 2.5.
- Freezing / below zero: temperature_c < 0.
- "Trips per hour in rainy hours": first count trips per clock hour, then average those counts over rainy hours.

## Airports
Airport pickups/dropoffs: zones whose `service_zone = 'Airports'` (JFK Airport, LaGuardia Airport). Newark Airport is a
separate zone with service_zone 'EWR' and borough 'EWR'; include it only when the question says Newark or "all three".

## Congestion Relief Zone / congestion pricing
Manhattan's toll area south of and including 60th Street, tolled from 5 January 2025. A trip touched the zone when
`cbd_congestion_fee > 0`. Pickups inside the zone are always charged.

## Trip duration and speed
Duration = `duration_min` (pickup to dropoff). Speed = `avg_speed_mph`. "Long trip": trip_distance >= 10 miles unless
stated. "Short trip": trip_distance < 2 miles.

## Busiest, top, most
"Busiest day/hour/zone" = the one with the most trips (count(*)). Return the requested key and the count. When several
tie, break ties as the question says (otherwise by the key ascending).

## Daily and hourly series
"Daily trips" = count(*) grouped by pickup_date. "Hourly trips" = count(*) grouped by date_trunc('hour', pickup_at),
over clock hours with at least one trip. Day-over-day change uses the previous date present in the data.

## Outliers and data quality
The ETL already removed impossible rows (negative amounts, zero distance, dropoff before pickup, trips over 6 hours,
speeds over 90 mph, duplicates). Robust outliers in analyses: more than 3.5 robust standard deviations
(1.4826 x MAD) from the median.

## Relative time windows
"The last N days in the data" = pickup_date > max(pickup_date) - N days (the latest date and the N-1 days before it).
"The most recent month" = the latest calendar month present (date_trunc('month', max(pickup_at))). The data covers
2023-10..2024-03 and 2024-10..2025-03 with a gap in between.
