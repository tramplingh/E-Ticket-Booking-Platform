"""Load test: realistic traffic mix against the running API, reported as p50/p95/p99 and req/s.

Traffic mix per simulated user (weights):
    8  browse      GET /events, /events/{id}, /events/{id}/seats, /venues, /events?event_type=...
    1  buy+cancel  POST /bookings for one free seat, then POST /bookings/{id}/cancel
                   (cancelling puts the seat back on sale, so the run can go on as long as you like
                   without exhausting seat inventory; it also exercises the triggers on every cycle)

Accounts: a pool of --token-pool users is registered BEFORE the clock starts, and simulated
users share those tokens. Registering inside the measured window would put hundreds of bcrypt
hashes (deliberately slow, ~0.2 s of CPU each) into the results and hide the real latency.

Run headless (backend running WITHOUT --reload, e.g. `uvicorn app.main:app --workers 4`):
    locust -f benchmarks/locustfile.py --host http://localhost:8000 \
           --headless -u 100 -r 20 -t 60s --csv results/load --only-summary

Needs: pip install locust
"""
import random
import uuid

from locust import between, events, task
from locust.contrib.fasthttp import FastHttpUser

PASSWORD = "Bench@12345"
EVENT_IDS = []  # filled once on test start
TOKENS = []     # bearer tokens of pre-registered accounts


@events.init_command_line_parser.add_listener
def _(parser):
    parser.add_argument("--token-pool", type=int, default=50, help="accounts registered before the test")


@events.test_start.add_listener
def prepare(environment, **_):
    import requests
    from concurrent.futures import ThreadPoolExecutor
    no_proxy = {"http": None, "https": None}
    host = environment.host
    r = requests.get(f"{host}/events", timeout=30, proxies=no_proxy)
    EVENT_IDS[:] = [e["event_id"] for e in r.json()]
    if not EVENT_IDS:
        raise SystemExit("No upcoming events. Re-seed the database (01 -> 02 -> 03).")

    def register(_):
        res = requests.post(f"{host}/auth/register", proxies=no_proxy, timeout=60, json={
            "first_name": "Load", "last_name": "Test", "email": f"load.{uuid.uuid4().hex[:12]}@example.com",
            "password": PASSWORD, "date_of_birth": "1995-01-01"})
        res.raise_for_status()
        return res.json()["access_token"]

    n = environment.parsed_options.token_pool if environment.parsed_options else 50
    with ThreadPoolExecutor(8) as pool:
        TOKENS[:] = list(pool.map(register, range(n)))


# FastHttpUser, not HttpUser: python-requests sends a POST's headers and body in separate TCP
# packets, and Nagle + delayed ACK then add ~40 ms to every POST. That is a client artifact
# (curl measures the same booking at ~6 ms), so it must not end up in the numbers.
class Visitor(FastHttpUser):
    wait_time = between(0.5, 2)  # think time between actions, like a person clicking around

    def on_start(self):
        self.headers = {"Authorization": f"Bearer {random.choice(TOKENS)}"}

    # ---------------------------------------------------------------- browse (read path)

    @task(3)
    def list_events(self):
        self.client.get("/events", name="/events")

    @task(1)
    def filter_events(self):
        self.client.get("/events", params={"event_type": random.choice(["Comedy", "Concert", "Dance", "Family", "Theatre"])},
                        name="/events?event_type=")

    @task(2)
    def event_detail(self):
        self.client.get(f"/events/{random.choice(EVENT_IDS)}", name="/events/{id}")

    @task(2)
    def seat_map(self):
        self.client.get(f"/events/{random.choice(EVENT_IDS)}/seats", name="/events/{id}/seats")

    # ---------------------------------------------------------------- buy (write path)

    @task(1)
    def book_and_cancel(self):
        event_id = random.choice(EVENT_IDS)
        seats = self.client.get(f"/events/{event_id}/seats", name="/events/{id}/seats").json()
        free = [s["event_seat_id"] for s in seats if s["availability_status"] == "available"]
        if not free:
            return
        with self.client.post("/bookings", json={"event_seat_ids": [random.choice(free)], "payment_method": "upi"},
                              headers=self.headers, name="POST /bookings", catch_response=True) as r:
            if r.status_code == 409:
                r.success()  # someone else got the seat first: correct behaviour, not an error
                return
            if r.status_code != 201:
                r.failure(f"{r.status_code}: {r.text[:200]}")
                return
            booking_id = r.json()["booking_id"]
        self.client.post(f"/bookings/{booking_id}/cancel", headers=self.headers, name="POST /bookings/{id}/cancel")
