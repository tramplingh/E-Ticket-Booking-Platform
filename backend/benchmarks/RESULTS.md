# Benchmark results

**Machine:** `<laptop model>`, `<CPU>`, `<RAM>` GB RAM, Windows `<version>`, MySQL `<version>`,
Python `<version>`, uvicorn with 4 workers. Everything ran on localhost (`127.0.0.1`), and the load
generator shared the CPU with the server and database, so throughput is a lower bound.
Date: 2026-12-16.

## 1. Double-booking stress test

| Scenario | Requests | 201 | 409 | Other | Broken rounds |
|---|---|---|---|---|---|
| 200 buyers → 1 seat, × 50 rounds | 10,000 | 50 | 9,950 | 0 | 0 |
| 200 buyers × 2-seat carts from 6 shared seats, × 20 rounds (deadlock check) | 4,000 | 60 (the maximum possible) | 3,940 | 0 | 0 |

Database checks afterwards: **0** seats with more than one live ticket, **0** seat-status/ticket mismatches,
**0** bookings whose stored total disagrees with their tickets.

Latency under 200-way contention on one row lock: p50 305 ms, p95 554 ms, p99 607 ms. This is mostly
time spent queueing for a database connection (4 workers × 10-connection pool).

An earlier run had 1 request out of 14,000 time out (120 s, no response) with integrity intact. It did
not happen again on the next run.

## 2. Load test (8:1 browse:buy mix, 0.5–2 s think time, 75 s steady state)

| Users | Throughput | Errors | p50 | p95 | p99 | Max | `POST /bookings` p50 / p99 |
|---|---|---|---|---|---|---|---|
| 300 | 293.5 req/s | 0 / 19,617 | 3 ms | 9 ms | 12 ms | 61 ms | 8 / 15 ms |
| 1,000 | **969.9 req/s** | **0 / 65,835** | 4 ms | 18 ms | **30 ms** | 299 ms | 15 / 42 ms |

Reads (`/events`, event detail, seat map) at 1,000 users: p50 3–4 ms, p99 17–19 ms.
At 1,000 users the median is still 4 ms, so the server was not saturated: think time capped the
request rate. These figures are not a measured maximum.

### Same tests with `--host http://localhost:8000` (for comparison)

| Users | Throughput | p99 |
|---|---|---|
| 300 | 289 req/s | 2,000 ms |
| 1,000 | 736 req/s | 2,100 ms |

Only GETs were affected: about 1% of them, clustered at 2.0–2.27 s. See the README for the cause.

## 3. Index benchmark (500,017 bookings)

| Query | With index | Without index | Rows read (with → without) |
|---|---|---|---|
| Bookings on one date (operation 13) | **2.54 ms** | 244 ms (**96× slower**) | 640 → 500,020 |
| Same query written `DATE(booking_date) = d` | n/a | 251 ms (**99× slower**, not sargable: full scan even though the index exists) | 500,020 |
| One user's latest 20 bookings | **0.52 ms** | 265 ms (**513× slower**) | 20 → 80,314 |

Rows read come from InnoDB's `Handler_read_*` counters: an exact count, not the optimiser's estimate.

## 4. Functional suite

`scripts/smoke_test.py`: 91 / 91 checks passed.