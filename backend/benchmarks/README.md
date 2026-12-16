# Benchmarks

Three scripts testing one claim.

| Script | Claim it tests | Output |
|---|---|---|
| `stress_double_booking.py` | No seat is ever sold twice, even with 200 buyers clicking at the same instant, and overlapping multi-seat carts never deadlock | Status-code counts, latency under contention, direct database checks |
| `locustfile.py` | The API holds up under a realistic browse/buy traffic mix | req/s, p50/p95/p99 per endpoint, failure rate |
| `index_benchmark.py` | The indexes in `01_schema.sql` matter at real data volume | Median ms and exact rows read with the index vs without it |

Results from one full run: [`RESULTS.md`](RESULTS.md).

## Setup

```bash
cd backend
pip install -r requirements.txt -r benchmarks/requirements.txt cryptography
```

Reset the database (`01_schema.sql` → `02_programmability.sql` → `03_seed.sql`), then start the
backend **without** `--reload`:

```bash
uvicorn app.main:app --port 8000 --workers 4
```

## Run

Use `127.0.0.1`, not `localhost`, everywhere. On Windows, `localhost` added about 2 s to roughly 1% of
requests (see "Pitfalls" below).

```bash
python scripts/smoke_test.py
```

```bash
python benchmarks/stress_double_booking.py --rounds 50 --concurrency 200 --db-url "mysql://eticket_app:PASSWORD@127.0.0.1:3306/eticket_booking"
```

Re-seed and restart the backend here: the stress test uses up seats.

```bash
locust -f benchmarks/locustfile.py --host http://127.0.0.1:8000 --headless -u 300 -r 50 -t 75s --reset-stats --only-summary
```

```bash
locust -f benchmarks/locustfile.py --host http://127.0.0.1:8000 --headless -u 1000 -r 100 -t 75s --reset-stats --only-summary
```

```bash
python benchmarks/index_benchmark.py --db-url "mysql://eticket_app:PASSWORD@127.0.0.1:3306/eticket_booking"
```

In the URL, write `#` in the password as `%23` and `@` as `%40`. The index benchmark deletes its 500k
synthetic rows when it finishes (`--keep` leaves them). Re-seed when you're done.

## Pitfalls found while building these, and how the scripts avoid them

- **`localhost` on Windows (2 s tail).** The p99 for GET requests sat at about 2,000–2,270 ms, tightly
  clustered, while p98 was 5–6 ms. Switching the target to `127.0.0.1` removed it entirely: p99 went
  from 2,100 ms to 30 ms and throughput from 736 to 970 req/s at 1,000 users. This fits Windows trying
  IPv6 `::1` first before falling back to IPv4, which uvicorn listens on.
- **Sign-ups inside the measured window.** bcrypt deliberately costs about 0.2 s of CPU per hash.
  Registering every simulated user during the test turned 4 ms endpoints into 13–28 s tails, so the
  load test registers a pool of accounts before the clock starts.
- **Python client delay on POSTs (Linux).** On Linux, Python HTTP clients added about 40 ms to every
  POST (headers and body go in separate TCP packets; Nagle plus delayed ACK). curl measured the same
  booking at about 6 ms. This did not happen on Windows, where Locust's POST timings matched server
  latency.
- **Tiny tables.** No index shows a difference on 17 seeded bookings, so the index benchmark inserts
  500k rows first.
- **`--reload`.** That's dev mode, with one worker and a file watcher. Benchmark with `--workers`.

## Known issue found by the benchmarks

`requirements.txt` was missing `cryptography`. On a fresh MySQL 8 server, the app fails at startup with
`RuntimeError: 'cryptography' package is required for ... caching_sha2_password`. It only worked
locally because another client, such as Workbench, had already logged in as `eticket_app` since the
server started. Add `cryptography` to `requirements.txt`.