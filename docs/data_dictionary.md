# Data dictionary

Describes the tables that SQL in DataScope can query (DuckDB dialect). Column meanings and code tables are written in
our own words, based on the NYC Taxi & Limousine Commission's published *Data Dictionary – Yellow Taxi Trip Records*
(nyc.gov/site/tlc/about/tlc-trip-record-data.page) and the Open-Meteo Historical Weather API documentation.
This file is also part of the AI analyst's retrieval knowledge base: each `##` / `###` section is one retrievable chunk.

## trips (one row per cleaned yellow-taxi trip)

Built by the ETL pipeline from the monthly TLC Parquet files. Rows that failed a data-quality rule are not here
(they are in the `quarantine` view). The table is Hive-partitioned by `year` and `month`.

### trips: time columns
- `pickup_at` / `dropoff_at` (TIMESTAMP): when the meter was engaged / disengaged, New York local time.
- `pickup_date` (DATE): calendar date of `pickup_at`. Use `CAST(dropoff_at AS DATE)` for the dropoff date.
- `pickup_hour` (0-23): hour of `pickup_at`.
- `pickup_dow`: ISO day of week of `pickup_at`, 1 = Monday ... 7 = Sunday (weekend = 6, 7).
- `year`, `month`: partition columns derived from the pickup month; filtering on them skips whole files.
- `duration_min`: minutes from pickup to dropoff. `avg_speed_mph`: trip_distance / hours.

### trips: location columns
- `pu_zone_id`: TLC taxi zone where the meter was engaged (pickup). `do_zone_id`: zone where it was disengaged (dropoff).
- Both reference `zones.zone_id`. "Trips from X" / "picked up in X" use `pu_zone_id`; "trips to X" / "ending at X" use `do_zone_id`.

### trips: money columns
- `fare_amount`: the time-and-distance metered fare only.
- `tip_amount`: tip; recorded automatically for credit-card tips, cash tips are usually NOT recorded (so cash trips show 0).
- `tolls_amount`: bridge and tunnel tolls paid during the trip.
- `total_amount`: everything charged to the passenger (fare + extras + taxes + surcharges + tolls + tip). Cash tips excluded.
- `cbd_congestion_fee`: the Manhattan Congestion Relief Zone toll passed to the passenger (0.75 USD per yellow-taxi
  trip that starts, ends or passes through the zone), charged from 5 January 2025; 0 before that date.

### trips: payment_type codes
How the passenger paid:
- 0 = flex fare / unknown in older files
- 1 = credit card
- 2 = cash
- 3 = no charge
- 4 = dispute
- 5 = unknown
- 6 = voided trip

### trips: passengers and vendor
- `passenger_count`: number of passengers entered by the driver. Missing or 0 values were imputed to 1 by the ETL and
  `passenger_imputed` is TRUE for those rows.
- `vendor_id`: technology provider that supplied the record: 1 = Creative Mobile Technologies, 2 = Curb Mobility
  (formerly VeriFone), 6 = Myle Technologies, 7 = Helix.
- `trip_distance`: trip distance in miles reported by the taximeter.
- `trip_id`: surrogate key created by the ETL (year*1e10 + month*1e8 + row number), unique per row.

### Raw TLC columns not loaded into trips
`RatecodeID` (1 standard, 2 JFK flat fare, 3 Newark, 4 Nassau/Westchester, 5 negotiated, 6 group ride, 99 unknown),
`store_and_fwd_flag` (Y = record stored in the vehicle and forwarded later), `extra`, `mta_tax`,
`improvement_surcharge`, `congestion_surcharge` and `Airport_fee` exist in the raw files but are not columns of
`trips`; they are part of `total_amount`.

## zones (TLC taxi zone lookup)
- `zone_id`: 1-265, the key used by `pu_zone_id` / `do_zone_id`.
- `borough`: Manhattan, Brooklyn, Queens, Bronx, Staten Island, EWR (Newark airport), Unknown / N/A.
- `zone`: zone name, e.g. 'JFK Airport', 'LaGuardia Airport', 'Newark Airport', 'Times Sq/Theatre District',
  'Penn Station/Madison Sq West', 'Upper East Side North'. Match names exactly (or with LIKE for groups such as
  'Upper East Side%'). Join `zones` on `pu_zone_id` for pickups and on `do_zone_id` for dropoffs; the value catalog
  lists every zone name with its id.
- `service_zone`: 'Yellow Zone' (Manhattan core), 'Boro Zone' (outer boroughs and upper Manhattan),
  'Airports' (JFK, LaGuardia), 'EWR' (Newark), 'N/A'.

## weather_hourly (Open-Meteo, New York City)
- `ts`: start of the hour (local time). Join to trips with `weather_hourly.ts = date_trunc('hour', trips.pickup_at)`.
- `temperature_c`: air temperature at 2 m in degrees Celsius.
- `precipitation_mm`: total precipitation (rain + snow water equivalent) in that hour, millimetres.
- `is_rain`: TRUE when `precipitation_mm >= 0.1`.

## quarantine
Rows rejected by the ETL, with the raw TLC columns plus `dq_reason` (the first rule the row violated, e.g.
'negative_amount', 'duplicate_rows', 'non_positive_distance', 'out_of_period'), `source_file` and `run_id`.

## Metadata tables
`etl_manifest` (processed files), `dq_results` (rule violations per file), `dq_constraints`, `dq_metrics`,
`dq_alerts`, `lineage_events`, `openlineage_events`, `datasets`, `query_history`.
