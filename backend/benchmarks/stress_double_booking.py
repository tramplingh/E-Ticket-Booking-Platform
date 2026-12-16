"""Double-booking stress test: many buyers, one seat, the same instant.

Two scenarios, both through the real HTTP API:

  1. CONTESTED SEAT   Each round, N different users POST /bookings for the SAME seat at once.
                      Exactly one must get 201; everyone else must get 409.
  2. OVERLAPPING CARTS  Each round, N users each try to book 2 seats drawn from a small pool of
                      overlapping seats. Without consistent lock ordering this deadlocks
                      (MySQL error 1213 -> HTTP 500). Every request must end 201 or 409, and no
                      seat may be sold twice.

Afterwards it checks the database directly (if --db-url is given):
  * no event_seat has more than one live ticket            (double booking)
  * every 'booked' seat has a live ticket and vice versa  (seat status drift)
  * booking.total_amount == sum of its live ticket prices  (trigger correctness)

Usage (backend running, seeded DB):
    python benchmarks/stress_double_booking.py --rounds 50 --concurrency 200 \
        --db-url "mysql://root:PASSWORD@127.0.0.1:3306/eticket_booking"

Needs: httpx (pip install httpx). asyncmy is already in requirements.txt.
WARNING: books real seats. Re-run 01 -> 02 -> 03 afterwards for clean demo data.
"""
import argparse
import asyncio
import json
import random
import statistics
import sys
import time
import uuid
from collections import Counter

import httpx

PASSWORD = "Bench@12345"


def pct(values, p):
    if not values:
        return 0.0
    values = sorted(values)
    k = max(0, min(len(values) - 1, round(p / 100 * (len(values) - 1))))
    return values[k]


async def register_users(client, n, tag):
    """Register n throwaway users concurrently; return their bearer tokens."""
    sem = asyncio.Semaphore(20)

    async def one(i):
        async with sem:
            r = await client.post("/auth/register", json={
                "first_name": "Bench", "last_name": f"User{i}",
                "email": f"bench.{tag}.{i}@example.com", "password": PASSWORD,
                "date_of_birth": "1995-01-01",
            })
            r.raise_for_status()
            return r.json()["access_token"]

    return await asyncio.gather(*(one(i) for i in range(n)))


async def available_seats(client):
    """All currently available event_seat_ids, grouped by upcoming event."""
    events = (await client.get("/events")).json()
    by_event = {}
    for ev in events:
        seats = (await client.get(f"/events/{ev['event_id']}/seats")).json()
        free = [s["event_seat_id"] for s in seats if s["availability_status"] == "available"]
        if free:
            by_event[ev["event_id"]] = free
    return by_event


async def fire(client, tokens, carts):
    """POST /bookings for every (token, cart) pair, released at the same instant."""
    gate = asyncio.Event()

    async def one(token, cart):
        await gate.wait()
        t0 = time.perf_counter()
        try:
            r = await client.post("/bookings", json={"event_seat_ids": cart, "payment_method": "card"},
                                  headers={"Authorization": f"Bearer {token}"})
            code = r.status_code
        except httpx.HTTPError as exc:
            code = f"net:{type(exc).__name__}"
        return code, (time.perf_counter() - t0) * 1000

    tasks = [asyncio.create_task(one(t, c)) for t, c in zip(tokens, carts)]
    await asyncio.sleep(0.05)  # let every task reach the gate
    gate.set()
    return await asyncio.gather(*tasks)


async def scenario_contested(client, tokens, seat_pool, rounds):
    codes, latencies, bad_rounds = Counter(), [], 0
    for _ in range(rounds):
        seat = seat_pool.pop()
        results = await fire(client, tokens, [[seat]] * len(tokens))
        round_codes = Counter(c for c, _ in results)
        codes.update(round_codes)
        latencies += [ms for _, ms in results]
        if round_codes.get(201, 0) != 1 or round_codes.get(201, 0) + round_codes.get(409, 0) != len(tokens):
            bad_rounds += 1
    return codes, latencies, bad_rounds


async def scenario_overlap(client, tokens, seat_pool, rounds, pool_size):
    codes, latencies, bad_rounds = Counter(), [], 0
    for _ in range(rounds):
        pool = seat_pool.pop()  # pool_size seats, all from one event
        # shuffled order inside each cart: the server must still lock in a consistent order
        carts = [random.sample(pool, 2) for _ in tokens]
        results = await fire(client, tokens, carts)
        round_codes = Counter(c for c, _ in results)
        codes.update(round_codes)
        latencies += [ms for _, ms in results]
        # each winner takes 2 of pool_size seats, so at most pool_size // 2 can win
        if (round_codes.get(201, 0) + round_codes.get(409, 0) != len(tokens)
                or round_codes.get(201, 0) > pool_size // 2):
            bad_rounds += 1
    return codes, latencies, bad_rounds


async def db_invariants(db_url):
    import asyncmy
    from urllib.parse import unquote, urlparse
    u = urlparse(db_url.replace("mysql+asyncmy://", "mysql://"))
    conn = await asyncmy.connect(host=u.hostname, port=u.port or 3306, user=unquote(u.username or ""),
                                 password=unquote(u.password or ""), db=u.path.lstrip("/"))
    checks = {
        "seats with >1 live ticket (double bookings)":
            "SELECT COUNT(*) FROM (SELECT event_seat_id FROM ticket WHERE ticket_status <> 'cancelled' "
            "GROUP BY event_seat_id HAVING COUNT(*) > 1) x",
        "'booked' seats with no live ticket":
            "SELECT COUNT(*) FROM event_seat es WHERE es.availability_status = 'booked' AND NOT EXISTS "
            "(SELECT 1 FROM ticket t WHERE t.event_seat_id = es.event_seat_id AND t.ticket_status <> 'cancelled')",
        "live tickets on a seat not marked 'booked'":
            "SELECT COUNT(*) FROM ticket t JOIN event_seat es ON es.event_seat_id = t.event_seat_id "
            "WHERE t.ticket_status <> 'cancelled' AND es.availability_status <> 'booked'",
        "bookings whose total_amount != sum of live tickets":
            "SELECT COUNT(*) FROM booking b WHERE b.total_amount <> (SELECT COALESCE(SUM(ticket_price), 0) "
            "FROM ticket t WHERE t.booking_id = b.booking_id AND t.ticket_status <> 'cancelled')",
        "total tickets in database":
            "SELECT COUNT(*) FROM ticket",
    }
    out = {}
    async with conn.cursor() as cur:
        for label, sql in checks.items():
            await cur.execute(sql)
            out[label] = (await cur.fetchone())[0]
    conn.close()
    return out


def summarize(name, codes, latencies, bad_rounds, rounds, elapsed):
    total = sum(codes.values())
    print(f"\n== {name}")
    print(f"   requests        {total}  in {rounds} rounds  ({elapsed:.1f}s)")
    print(f"   status codes    {dict(sorted(codes.items(), key=lambda kv: str(kv[0])))}")
    print(f"   rounds broken   {bad_rounds}")
    print(f"   latency ms      p50 {pct(latencies, 50):.0f}   p95 {pct(latencies, 95):.0f}   "
          f"p99 {pct(latencies, 99):.0f}   max {max(latencies):.0f}   mean {statistics.mean(latencies):.0f}")
    return {"requests": total, "codes": {str(k): v for k, v in codes.items()}, "bad_rounds": bad_rounds,
            "p50_ms": pct(latencies, 50), "p95_ms": pct(latencies, 95), "p99_ms": pct(latencies, 99),
            "seconds": round(elapsed, 2)}


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--rounds", type=int, default=50)
    ap.add_argument("--concurrency", type=int, default=200, help="simultaneous buyers per round")
    ap.add_argument("--overlap-rounds", type=int, default=20)
    ap.add_argument("--overlap-pool", type=int, default=6, help="seats shared by each overlap round")
    ap.add_argument("--db-url", help="mysql://user:pass@host:port/eticket_booking for invariant checks")
    ap.add_argument("--json", help="write results to this file")
    args = ap.parse_args()

    limits = httpx.Limits(max_connections=args.concurrency + 10, max_keepalive_connections=args.concurrency + 10)
    async with httpx.AsyncClient(base_url=args.api, timeout=120, limits=limits, trust_env=False) as client:
        by_event = await available_seats(client)
        # a booking may only hold seats of one event, so seats are grouped per event
        biggest = sorted(by_event.values(), key=len, reverse=True)
        if not biggest:
            sys.exit("No free seats on upcoming events. Re-seed (01 -> 02 -> 03).")

        print(f"Registering {args.concurrency} buyers ...")
        tokens = await register_users(client, args.concurrency, uuid.uuid4().hex[:8])

        contested_pool = list(biggest[0])
        if len(contested_pool) < args.rounds:
            sys.exit("Not enough free seats in one event for --rounds")
        # whatever the contested scenario will not use, cut into per-event groups of --overlap-pool
        leftovers = [contested_pool[:-args.rounds]] + [list(v) for v in biggest[1:]]
        overlap_pool = [grp[i:i + args.overlap_pool] for grp in leftovers
                        for i in range(0, len(grp) - args.overlap_pool + 1, args.overlap_pool)]

        t0 = time.perf_counter()
        r1 = summarize("CONTESTED SEAT  (N buyers -> 1 seat, exactly one may win)",
                       *await scenario_contested(client, tokens, contested_pool, args.rounds),
                       args.rounds, time.perf_counter() - t0)

        if len(overlap_pool) < args.overlap_rounds:
            sys.exit("Not enough free seats for the overlap scenario; lower --overlap-rounds")
        t0 = time.perf_counter()
        r2 = summarize(f"OVERLAPPING CARTS  (N buyers x 2 seats from a pool of {args.overlap_pool}, deadlock check)",
                       *await scenario_overlap(client, tokens, overlap_pool, args.overlap_rounds, args.overlap_pool),
                       args.overlap_rounds, time.perf_counter() - t0)

    results = {"contested": r1, "overlap": r2, "concurrency": args.concurrency}
    if args.db_url:
        inv = await db_invariants(args.db_url)
        print("\n== DATABASE INVARIANTS (all except the total must be 0)")
        for k, v in inv.items():
            print(f"   {v:>6}  {k}")
        results["invariants"] = inv

    if args.json:
        with open(args.json, "w") as f:
            json.dump(results, f, indent=2)

    errors = sum(v for k, v in {**r1["codes"], **r2["codes"]}.items() if k not in ("201", "409"))
    ok = r1["bad_rounds"] == 0 and r2["bad_rounds"] == 0 and errors == 0
    if args.db_url:
        ok = ok and all(v == 0 for k, v in results["invariants"].items() if not k.startswith("total"))
    print("\nRESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(main())
