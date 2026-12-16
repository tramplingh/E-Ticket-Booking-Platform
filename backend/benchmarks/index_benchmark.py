"""Index benchmark: how much do the indexes in 01_schema.sql actually buy, at realistic data volume?

The seed has 17 bookings, where every query is instant and indexes prove nothing. This script:
  1. bulk-inserts --bookings rows (default 500,000) spread over two years for --users synthetic
     users (all tagged with emails bench.idx.N@example.com so they can be removed again);
  2. runs each query several ways and reports median time AND rows actually read by InnoDB
     (Handler_read_* counters, an exact count, not the optimiser's estimate):
        Q1  bookings on one date          (synopsis op 13 / GET /reports/bookings-by-date)
              a) half-open range, idx_booking_date          <- what the app does
              b) same range, IGNORE INDEX                   <- no index
              c) DATE(booking_date) = d                     <- function on the column, not sargable
        Q2  one user's latest 20 bookings  (booking history / GET /bookings/me)
              a) idx_booking_user (user_id, booking_date)
              b) IGNORE INDEX
  3. removes the synthetic rows (pass --keep to leave them for your own EXPLAIN experiments).

No DDL needed: index hints are used instead of dropping indexes, so the least-privilege
eticket_app account works.

Usage:
    python benchmarks/index_benchmark.py \
        --db-url "mysql://eticket_app:ChangeMe%232026@127.0.0.1:3306/eticket_booking"
"""
import argparse
import asyncio
import json
import random
import statistics
import time
import warnings
from datetime import date, datetime, timedelta
from urllib.parse import unquote, urlparse

import asyncmy

warnings.filterwarnings("ignore")  # asyncmy echoes EXPLAIN notes as warnings

TAG = "bench.idx."
DUMMY_HASH = "$2b$12$" + "x" * 53  # never used to log in


async def connect(url):
    u = urlparse(url.replace("mysql+asyncmy://", "mysql://"))
    return await asyncmy.connect(host=u.hostname, port=u.port or 3306, user=unquote(u.username or ""),
                                 password=unquote(u.password or ""), db=u.path.lstrip("/"), autocommit=True)


async def scalar(cur, sql, args=None):
    await cur.execute(sql, args)
    return (await cur.fetchone())[0]


async def cleanup(cur):
    await cur.execute(f"SELECT user_id FROM `user` WHERE email LIKE '{TAG}%'")
    ids = [r[0] for r in await cur.fetchall()]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ",".join(["%s"] * len(chunk))
        await cur.execute(f"DELETE FROM booking WHERE user_id IN ({ph})", chunk)
        await cur.execute(f"DELETE FROM `user` WHERE user_id IN ({ph})", chunk)
    return len(ids)


async def populate(cur, n_users, n_bookings, days):
    t0 = time.perf_counter()
    await cur.executemany(
        "INSERT INTO `user` (first_name, last_name, email, password, date_of_birth) VALUES (%s,%s,%s,%s,%s)",
        [("Idx", f"User{i}", f"{TAG}{i}@example.com", DUMMY_HASH, date(1990, 1, 1)) for i in range(n_users)],
    )
    await cur.execute(f"SELECT user_id FROM `user` WHERE email LIKE '{TAG}%'")
    user_ids = [r[0] for r in await cur.fetchall()]

    now = datetime.now().replace(microsecond=0)
    span = days * 86400
    batch = 10_000
    for start in range(0, n_bookings, batch):
        rows = [(random.choice(user_ids), now - timedelta(seconds=random.randrange(span)),
                 random.choice(("confirmed", "confirmed", "confirmed", "cancelled")),
                 round(random.uniform(200, 5000), 2))
                for _ in range(min(batch, n_bookings - start))]
        await cur.execute("BEGIN")
        await cur.executemany(
            "INSERT INTO booking (user_id, booking_date, booking_status, total_amount) VALUES (%s,%s,%s,%s)", rows)
        await cur.execute("COMMIT")
        if (start + len(rows)) % 100_000 == 0 or start + len(rows) == n_bookings:
            print(f"  inserted {start + len(rows):>9,} / {n_bookings:,} bookings", flush=True)
    await cur.execute("ANALYZE TABLE booking")
    await cur.fetchall()
    print(f"  done in {time.perf_counter() - t0:.1f}s")
    return user_ids


async def rows_read(cur):
    await cur.execute("SHOW SESSION STATUS LIKE 'Handler_read%'")
    return sum(int(v) for _, v in await cur.fetchall())


async def measure(cur, sql, args, runs):
    """Median wall time over `runs` executions, plus exact InnoDB rows read for one execution."""
    await cur.execute(sql, args)  # warm the buffer pool so we compare access paths, not disk
    await cur.fetchall()
    before = await rows_read(cur)
    await cur.execute(sql, args)
    result_rows = len(await cur.fetchall())
    read = await rows_read(cur) - before
    times = []
    for _ in range(runs):
        t0 = time.perf_counter()
        await cur.execute(sql, args)
        await cur.fetchall()
        times.append((time.perf_counter() - t0) * 1000)
    await cur.execute("EXPLAIN " + sql, args)
    cols = [d[0] for d in cur.description]
    plan = dict(zip(cols, await cur.fetchone()))
    return {"median_ms": round(statistics.median(times), 3), "rows_read": read, "rows_returned": result_rows,
            "access_type": plan.get("type"), "key": plan.get("key")}


def report(title, variants):
    print(f"\n{title}")
    print(f"  {'variant':<44}{'median':>10}{'rows read':>12}{'returned':>10}  plan")
    base = variants[0][1]
    for name, r in variants:
        speed = f"   ({r['median_ms'] / base['median_ms']:.0f}x slower)" if r is not base and base["median_ms"] else ""
        print(f"  {name:<44}{r['median_ms']:>8.2f}ms{r['rows_read']:>12,}{r['rows_returned']:>10,}  "
              f"{r['access_type']}/{r['key']}{speed}")


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db-url", required=True)
    ap.add_argument("--bookings", type=int, default=500_000)
    ap.add_argument("--users", type=int, default=5_000)
    ap.add_argument("--days", type=int, default=730, help="spread bookings over this many past days")
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--keep", action="store_true", help="leave the synthetic data in place")
    ap.add_argument("--json", help="write results to this file")
    args = ap.parse_args()

    conn = await connect(args.db_url)
    async with conn.cursor() as cur:
        await cur.execute("SET SESSION sql_notes = 0")  # keep EXPLAIN's rewritten-query note off the screen
        removed = await cleanup(cur)
        if removed:
            print(f"Removed {removed} synthetic users left by an earlier run.")
        print(f"Populating {args.bookings:,} bookings for {args.users:,} users over {args.days} days ...")
        user_ids = await populate(cur, args.users, args.bookings, args.days)
        total = await scalar(cur, "SELECT COUNT(*) FROM booking")
        print(f"booking table now holds {total:,} rows")

        day = date.today() - timedelta(days=30)
        lo, hi = datetime.combine(day, datetime.min.time()), datetime.combine(day + timedelta(days=1), datetime.min.time())
        cols = "booking_id, booking_date, booking_status, total_amount"
        q1 = [
            ("a) range + idx_booking_date  (app)",
             f"SELECT {cols} FROM booking WHERE booking_date >= %s AND booking_date < %s ORDER BY booking_date", (lo, hi)),
            ("b) range, IGNORE INDEX",
             f"SELECT {cols} FROM booking IGNORE INDEX (idx_booking_date) "
             f"WHERE booking_date >= %s AND booking_date < %s ORDER BY booking_date", (lo, hi)),
            ("c) DATE(booking_date) = d  (not sargable)",
             f"SELECT {cols} FROM booking WHERE DATE(booking_date) = %s ORDER BY booking_date", (day,)),
        ]
        uid = random.choice(user_ids)
        q2 = [
            ("a) idx_booking_user (user_id, booking_date)",
             f"SELECT {cols} FROM booking WHERE user_id = %s ORDER BY booking_date DESC LIMIT 20", (uid,)),
            ("b) IGNORE INDEX",
             f"SELECT {cols} FROM booking IGNORE INDEX (idx_booking_user, fk_booking_user) "
             f"WHERE user_id = %s ORDER BY booking_date DESC LIMIT 20", (uid,)),
        ]
        results = {"table_rows": total}
        for key, title, variants in (("q1_bookings_by_date", f"Q1  bookings on {day}", q1),
                                     ("q2_user_history", f"Q2  latest 20 bookings of one user", q2)):
            measured = []
            for name, sql, qargs in variants:
                try:
                    measured.append((name, await measure(cur, sql, qargs, args.runs)))
                except asyncmy.errors.OperationalError:
                    if "fk_booking_user" in sql:  # no separate FK index exists: retry without naming it
                        sql = sql.replace(", fk_booking_user", "")
                        measured.append((name, await measure(cur, sql, qargs, args.runs)))
                    else:
                        raise
            report(title, measured)
            results[key] = {n: r for n, r in measured}

        if not args.keep:
            await cleanup(cur)
            print("\nSynthetic data removed.")

    conn.close()
    if args.json:
        with open(args.json, "w") as f:
            json.dump(results, f, indent=2, default=str)


if __name__ == "__main__":
    asyncio.run(main())
