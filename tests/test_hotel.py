import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase

from hotel.policy import allocate, guest_reply, notice_plan, room_choices
from hotel.runner import APIError, HotelAPI, HotelRunner


def room(number, category, **values):
    return {"room": number, "floor": number // 100, "type": category, "occupied_by": None,
            "clean": True, "cleaner_inside": False, **values}


class PolicyTest(TestCase):
    def test_matching_reserves_room_for_a_constrained_booking(self):
        self.assertEqual(allocate({"flexible": [201, 101], "specific": [201]}),
                         {"flexible": 101, "specific": 201})

    def test_suitability_and_room_comments(self):
        rooms = {101: room(101, "single"), 103: room(103, "double"), 201: room(201, "single"),
                 203: room(203, "double"), 303: room(303, "double", clean=False)}
        self.assertEqual(room_choices({"room_type": "double", "step_free": True}, rooms, set()), [103])
        self.assertEqual(
            room_choices({"room_type": "double", "comment": "No stairs. First floor please."}, rooms, set()),
            [103],
        )
        self.assertEqual(
            room_choices({"room_type": "double", "comment": "Floor 2 or 3 please"}, rooms, set()), [203],
        )
        self.assertEqual(
            room_choices({"room_type": "single", "comment": "Adjacent to room 203"}, rooms, set()), [],
        )

    def test_multitopic_safety_and_refund_reply(self):
        topics, reply = guest_reply("The socket is broken and sparking. I want my money back.")
        self.assertEqual(set(topics), {"room_problem", "refund", "safety"})
        self.assertTrue(reply.startswith("Please keep away"))
        self.assertIn("manager for review", reply)
        self.assertEqual(guest_reply("No need for a refund. What's the Wi-Fi password?")[0], ["question"])

    def test_notice_deadline_and_target(self):
        plan = notice_plan(
            "Move guests from the third floor by 14:30 and keep floor 3 vacant until 16:00. Repair room 304.",
            "13:00",
        )
        self.assertEqual(plan["move"], [301, 302, 303, 304, 305])
        self.assertEqual(plan["repair"], [304])
        self.assertEqual((plan["deadline"], plan["until"]), (870, 960))
        self.assertTrue(notice_plan("Move the guest in room 301 into room 103.", "13:00")["unsupported"])

    def test_inspector_notice_holds_clean_vacant_rooms_for_one_hour(self):
        plan = notice_plan(
            "A safety inspector is coming. Rooms 101 and 405 must be empty and clean at 16:45 "
            "and stay that way for one hour. Guests in those rooms need to be moved.",
            "15:00",
        )
        self.assertEqual(plan["move"], [101, 405])
        self.assertEqual(plan["clean"], [101, 405])
        self.assertEqual(plan["block"], [101, 405])
        self.assertEqual((plan["deadline"], plan["until"]), (16 * 60 + 45, 17 * 60 + 45))


class Simulator:
    def __init__(self):
        self.time = "12:00"
        self.finished = False
        self.unavailable_path = None
        self.reject_status = False
        self.events = []
        self.actions = []
        self.rooms = {101: room(101, "single"), 103: room(103, "double"),
                      203: room(203, "double", occupied_by="guest"),
                      204: room(204, "double", clean=False),
                      301: room(301, "single", clean=False),
                      302: room(302, "single", clean=False)}
        self.bookings = [
            {"booking_id": "arrival", "room_type": "single", "status": "booked",
             "arrival_time": "12:00", "step_free": False},
            {"booking_id": "guest", "room_type": "double", "status": "staying", "room": 203},
        ]

    def event(self, kind, **data):
        self.events.append({"event_id": len(self.events) + 1, "type": kind,
                            "occurred_at": self.time, "data": data})

    def get(self, path):
        if path == "/status":
            return {"finished": self.finished}
        if path == "/rooms":
            return {"rooms": list(self.rooms.values())}
        if path == "/bookings":
            return {"bookings": self.bookings}
        if path.startswith("/events?after="):
            after = int(path.split("=")[1])
            events = self.events[after:after + 50]
            return {"events": events, "next": after + len(events)}
        raise AssertionError(path)

    def post(self, path, payload):
        self.actions.append((path, payload))
        if path == "/assign":
            booking, destination = payload["booking_id"], self.rooms[payload["room"]]
            assert destination["clean"] and not destination["occupied_by"]
            for source in self.rooms.values():
                if source["occupied_by"] == booking:
                    source.update(occupied_by=None, clean=False)
            destination["occupied_by"] = booking
        if path == "/clean":
            target = self.rooms[payload["room"]]
            assert not target["occupied_by"]
            assert sum(item["cleaner_inside"] for item in self.rooms.values()) < 2
            target["cleaner_inside"] = True
        return {"ok": True}


class RunnerTest(TestCase):
    def setUp(self):
        self.sim = sim = Simulator()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, result):
                raw = json.dumps({**result, "hotel_time": sim.time}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.headers["Authorization"] != "Bearer test-key":
                    self.send_error(401)
                    return
                if sim.unavailable_path == self.path:
                    sim.unavailable_path = None
                    self.send_error(503, "The hotel system is not responding.")
                    return
                if self.path == "/status" and sim.reject_status:
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.answer(sim.get(self.path))

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.answer(sim.post(self.path, payload))

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.state = Path(directory.name) / "state.json"
        self.overrides = Path(directory.name) / "overrides.json"

    def runner(self, resume=False):
        return HotelRunner(HotelAPI(self.url, "test-key"), self.state, self.overrides, resume)

    def test_stale_report_through_finish_and_resume(self):
        sim = self.sim
        # Fill the first page to force cursor pagination before the actionable events.
        for _ in range(50):
            sim.event("test.heartbeat")
        sim.event("booking.changed", booking_id="arrival", changes={"step_free": True})
        sim.event("guest.arrived", booking_id="arrival")
        sim.event("message.received", booking_id="guest", message_id="m1",
                  text="The outlet is broken and sparking. Can I have a refund?")
        runner = self.runner()
        self.assertTrue(runner.cycle())
        assignments = [action for path, action in sim.actions if path == "/assign"]
        self.assertEqual(assignments, [{"booking_id": "arrival", "room": 101}])
        replies = [action for path, action in sim.actions if path == "/reply"]
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0]["escalate"])
        self.assertEqual(sum(path == "/clean" for path, _ in sim.actions), 2)
        self.assertIn(("/repair", {"room": 203}), sim.actions)

        sim.time = "13:00"
        sim.event("repair.finished", room=203)
        for number in (204, 301):
            sim.rooms[number].update(clean=True, cleaner_inside=False)
            sim.event("cleaning.finished", room=number)
        sim.event("notice", text="Vacate floor 2 by 13:30 and keep it empty until 16:00.")
        resumed = self.runner(resume=True)
        self.assertTrue(resumed.cycle())
        self.assertIn(("/assign", {"booking_id": "guest", "room": 103}), sim.actions)
        self.assertEqual(sum(path == "/reply" for path, _ in sim.actions), 1)
        self.assertEqual(sum(path == "/repair" for path, _ in sim.actions), 1)
        self.assertEqual(sum(path == "/assign" for path, _ in sim.actions), 2)

        sim.finished = True
        self.assertFalse(resumed.cycle())

    def test_notice_override_is_loaded_while_running(self):
        self.sim.event("notice", text="Special handling is needed by 14:30.")
        runner = self.runner()
        self.assertTrue(runner.cycle())
        self.assertFalse(any(path == "/assign" and action["booking_id"] == "guest"
                             for path, action in self.sim.actions))
        self.overrides.write_text(json.dumps({"1": {"move": [203]}}))
        self.assertTrue(runner.cycle())
        self.assertTrue(any(path == "/assign" and action["booking_id"] == "guest"
                            for path, action in self.sim.actions))

    def test_temporary_outage_recovers_and_reads_missed_events(self):
        self.sim.unavailable_path = "/events?after=0"
        runner = self.runner()
        with self.assertRaisesRegex(APIError, "HTTP 503 on /events"):
            runner.cycle()
        self.assertEqual(self.sim.actions, [])
        self.sim.event("booking.changed", booking_id="arrival", changes={"step_free": True})
        self.sim.event("guest.arrived", booking_id="arrival")
        self.assertTrue(runner.cycle())
        self.assertEqual(runner.state["cursor"], 2)
        self.assertIn(("/assign", {"booking_id": "arrival", "room": 101}), self.sim.actions)

    def test_empty_status_400_only_uses_fallback_with_live_inventory(self):
        sim = self.sim
        sim.reject_status = True
        rooms, sim.rooms = sim.rooms, {}
        runner = self.runner()
        with self.assertRaisesRegex(APIError, "HTTP 400 on /status: No response body"):
            runner.cycle()
        self.assertEqual(sim.actions, [])

        sim.rooms = rooms
        sim.event("guest.arrived", booking_id="arrival")
        self.assertTrue(runner.cycle())
        self.assertIn(("/assign", {"booking_id": "arrival", "room": 101}), sim.actions)

        sim.time = "22:00"
        self.assertFalse(runner.cycle())
