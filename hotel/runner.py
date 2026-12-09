"""Poll the hotel API and carry out work using current inventory and event history."""
import json
import logging
import os
import ssl
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from .policy import allocate, guest_reply, minute, notice_plan, room_choices

LOG = logging.getLogger("hotel")
END_OF_DAY = 22 * 60
TERMINAL = {"cancelled", "canceled", "checked_out", "departed", "left", "no_show"}
STAYING = {"staying", "checked_in", "occupied", "in_house"}
BOOKING_FIELDS = {"booking_id", "guest", "room_type", "children", "step_free", "nights",
                  "status", "room", "comment", "arrival_time", "checkout_due"}


class APIError(Exception):
    def __init__(self, status, detail, path=None):
        self.status = status
        self.detail = detail
        location = f" on {path}" if path else ""
        super().__init__(f"HTTP {status}{location}: {detail or 'No response body'}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep the bearer token on the configured hotel origin.
        return None


class HotelAPI:
    def __init__(self, url, key):
        self.url = url.rstrip("/")
        self.key = key
        handlers = [NoRedirect()]
        if self.url.startswith("https://"):
            context = ssl.create_default_context()
            paths = ssl.get_default_verify_paths()
            system_bundle = Path("/etc/ssl/cert.pem")
            # The python.org macOS installer may leave its CA bundle uninitialized.
            if (sys.platform == "darwin" and not paths.cafile and not paths.capath
                    and "SSL_CERT_FILE" not in os.environ and "SSL_CERT_DIR" not in os.environ
                    and system_bundle.is_file()):
                context.load_verify_locations(cafile=str(system_bundle))
            handlers.append(HTTPSHandler(context=context))
        self.opener = build_opener(*handlers)
        self.next_request = 0.0
        self.hotel_time = None

    def request(self, path, payload=None):
        wait = self.next_request - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.next_request = time.monotonic() + 0.23
        request = Request(
            self.url + path,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                     "Content-Type": "application/json"},
            method="GET" if payload is None else "POST",
        )
        try:
            with self.opener.open(request, timeout=4) as response:
                result = json.load(response)
        except HTTPError as error:
            if error.code in {429, 503}:
                try:
                    delay = float(error.headers.get("Retry-After", "1"))
                except ValueError:
                    delay = 1
                self.next_request = time.monotonic() + max(1, delay)
            with error:
                detail = error.read(512).decode(errors="replace").replace(self.key, "[redacted]")
            raise APIError(error.code, detail, path) from None
        except (URLError, OSError, ValueError) as error:
            reason = error.reason if isinstance(error, URLError) else error
            detail = str(reason).replace(self.key, "[redacted]")[:512]
            raise APIError(0, f"{type(reason).__name__}: {detail}", path) from None
        if not isinstance(result, dict):
            raise APIError(0, "Expected a JSON object", path)
        self.hotel_time = minute(result.get("hotel_time")) or self.hotel_time
        if result.get("ok") is False or result.get("success") is False or result.get("error"):
            detail = str(result.get("error") or result.get("message") or "Request rejected")
            raise APIError(400, detail[:512].replace(self.key, "[redacted]"), path)
        return result


def room_number(value):
    return int(value) if str(value).isdigit() else None


def status_name(value):
    return str(value or "").lower().replace("-", "_").replace(" ", "_")


def fresh_state():
    return {
        "cursor": 0, "bookings": {}, "arrivals": {}, "messages": {}, "dirty": {},
        "repairs": {}, "repairing": None, "notices": {}, "observed_time": None,
    }


class HotelRunner:
    def __init__(self, api, state_path, overrides_path, resume=False):
        self.api = api
        self.state_path = Path(state_path)
        self.overrides_path = Path(overrides_path)
        self.state = json.loads(self.state_path.read_text()) if resume else fresh_state()
        self.last_report_hour = None
        self.rooms = {}
        self.occupants = {}
        self.overrides = {}
        self.override_contents = None
        self.retry_after = {}

    @property
    def now(self):
        return self.api.hotel_time

    def save(self):
        temporary = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        temporary.write_text(json.dumps(self.state, ensure_ascii=False))
        temporary.replace(self.state_path)

    def booking(self, identifier):
        return self.state["bookings"].setdefault(str(identifier), {"booking_id": identifier})

    def queue_repair(self, room, due):
        queue = self.state["repairs"]
        queue[str(room)] = min(queue.get(str(room), due), due)

    def event(self, item):
        kind = item["type"]
        data = item["data"]
        identifier = data.get("booking_id")
        booking = self.booking(identifier) if identifier is not None else None
        when = minute(item.get("occurred_at"))
        when = self.now if when is None else when
        when = 360 if when is None else when
        room = room_number(data.get("room"))
        key = str(identifier)
        if kind in {"booking.created", "booking.changed"}:
            for patch in (data, data.get("booking"), data.get("changes"), data.get("changed")):
                if isinstance(patch, dict):
                    patch_id = patch.get("booking_id", identifier)
                    if patch_id is not None:
                        self.booking(patch_id).update(
                            {field: value for field, value in patch.items() if field in BOOKING_FIELDS}
                        )
        elif kind == "booking.cancelled" and booking is not None:
            booking.update(status="cancelled", room=None)
            self.state["arrivals"].pop(key, None)
        elif kind == "guest.arrived" and booking is not None:
            booking["status"] = "arrived"
            self.state["arrivals"][key] = when
        elif kind == "guest.checked_out" and booking is not None:
            room = room or room_number(booking.get("room"))
            booking.update(status="checked_out", room=None)
            self.state["arrivals"].pop(key, None)
            if room:
                self.state["dirty"][str(room)] = when
        elif kind == "cleaning.finished" and room:
            self.state["dirty"].pop(str(room), None)
            for notice in self.state["notices"].values():
                notice["cleaned"].append(room)
        elif kind == "repair.finished" and room:
            self.state["repairs"].pop(str(room), None)
            if self.state["repairing"] == room:
                self.state["repairing"] = None
            for notice in self.state["notices"].values():
                notice["repaired"].append(room)
        elif kind == "message.received":
            message_id = data["message_id"]
            self.state["messages"].setdefault(str(message_id), {**data, "when": when})
        elif kind == "notice":
            text = data["text"]
            event_id = str(item["event_id"])
            plan = notice_plan(text, item.get("occurred_at"))
            self.state["notices"][event_id] = {"plan": plan, "cleaned": [], "repaired": []}
            LOG.warning("Notice %s at %s: %s", event_id, item.get("occurred_at"), text)
            if plan["unsupported"]:
                LOG.warning("Notice %s needs review. A plan can be saved to %s while the runner is active.",
                            event_id, self.overrides_path)

    def read_events(self):
        while True:
            cursor = self.state["cursor"]
            response = self.api.request("/events?" + urlencode({"after": cursor}))
            events = response["events"]
            for item in events:
                self.event(item)
            next_cursor = response.get("next", events[-1]["event_id"] if events else cursor)
            if next_cursor is None or str(next_cursor) == str(cursor):
                return
            self.state["cursor"] = next_cursor
            if len(events) < 50:
                return

    def read_bookings(self):
        hour = None if self.now is None else self.now // 60
        if self.last_report_hour is not None and self.last_report_hour == hour:
            return
        report = self.api.request("/bookings")
        for entry in report["bookings"]:
            booking = self.booking(entry["booking_id"])
            # The hourly report can lag behind events and successful assignments.
            for field, value in entry.items():
                booking.setdefault(field, value)
        self.last_report_hour = None if self.now is None else self.now // 60

    def read_rooms(self):
        self.rooms = {int(room["room"]): room for room in self.api.request("/rooms")["rooms"]}
        self.occupants = {
            str(room["occupied_by"]): number for number, room in self.rooms.items()
            if room.get("occupied_by")
        }
        for identifier, room in self.occupants.items():
            self.booking(self.rooms[room]["occupied_by"])["room"] = room
            self.state["arrivals"].pop(identifier, None)
        for number, room in self.rooms.items():
            if room.get("clean") is True:
                self.state["dirty"].pop(str(number), None)
            elif not room.get("occupied_by"):
                self.state["dirty"].setdefault(str(number), self.now)

    def read_overrides(self):
        try:
            contents = self.overrides_path.read_text() if self.overrides_path.exists() else "{}"
            if contents == self.override_contents:
                return
            overrides = json.loads(contents)
            if not isinstance(overrides, dict):
                raise ValueError("expected an object keyed by notice event ID")
            for value in overrides.values():
                if not isinstance(value, dict):
                    raise ValueError("each notice override must be an object")
                for key, rooms in value.items():
                    if key in {"deadline", "until"}:
                        if rooms is not None and minute(rooms) is None:
                            raise ValueError(f"{key} must use HH:MM")
                    elif (key not in {"block", "move", "clean", "repair"} or not isinstance(rooms, list)
                          or any(type(room) is not int or room // 100 not in range(1, 5)
                                 or room % 100 not in range(1, 6) for room in rooms)):
                        raise ValueError(f"invalid override field {key}")
            self.overrides = overrides
            self.override_contents = contents
            if overrides:
                LOG.info("Loaded notice overrides for %s", ", ".join(overrides))
        except (OSError, ValueError) as error:
            LOG.warning("Could not load notice overrides: %s", error)

    def action(self, path, payload):
        signature = (path, tuple((key, str(value)) for key, value in payload.items()
                                 if key != "text" and key != "topics"))
        if time.monotonic() < self.retry_after.get(signature, 0):
            return False
        try:
            self.api.request(path, payload)
        except APIError as error:
            if path == "/reply" and error.status in {400, 409, 422} and "already" in error.detail.lower():
                return True
            if error.status in {401, 403, 429, 503}:
                raise
            self.retry_after[signature] = time.monotonic() + 2
            LOG.warning("%s rejected or unconfirmed: %s", path, error)
            return False
        self.retry_after.pop(signature, None)
        LOG.info("%s %s", path, {key: value for key, value in payload.items() if key != "text"})
        return True

    def plan_notices(self):
        blocked, moves, clean, repair = set(), {}, {}, {}
        for identifier, record in self.state["notices"].items():
            plan = record["plan"]
            if identifier in self.overrides:
                override = self.overrides[identifier]
                plan = {key: override.get(key, []) for key in ("block", "move", "clean", "repair")} | {
                    key: minute(override[key]) if key in override else plan[key]
                    for key in ("deadline", "until")
                }
            if plan["until"] is not None and self.now >= plan["until"]:
                continue
            due = plan["deadline"] if plan["deadline"] is not None else END_OF_DAY
            blocked.update(plan["block"])
            blocked.update(plan["move"])
            for room in plan["move"]:
                moves[room] = min(moves.get(room, due), due)
            for room in set(plan["clean"]) - set(record["cleaned"]):
                clean[room] = min(clean.get(room, due), due)
            for room in set(plan["repair"]) - set(record["repaired"]):
                repair[room] = min(repair.get(room, due), due)
        return blocked | set(clean) | set(repair), moves, clean, repair

    def reply_to_messages(self):
        pending = []
        for identifier, message in self.state["messages"].items():
            topics, reply = guest_reply(message["text"])
            escalated = "safety" in topics or "refund" in topics
            due = message["when"] + (30 if "safety" in topics else 120)
            pending.append((due, identifier, topics, reply, escalated))
        for _, identifier, topics, reply, escalated in sorted(pending):
            message = self.state["messages"][identifier]
            room = self.occupants.get(str(message.get("booking_id")))
            if "room_problem" in topics and room and self.state["repairing"] != room:
                self.queue_repair(room, message["when"] + 120)
            payload = {"message_id": message["message_id"], "text": reply,
                       "topics": topics, "escalate": escalated}
            if self.action("/reply", payload):
                del self.state["messages"][identifier]
                self.save()

    def assign_rooms(self, blocked, moves):
        reserved, waiting = set(), []
        for identifier, booking in self.state["bookings"].items():
            status = status_name(booking.get("status"))
            existing = room_number(booking.get("room"))
            occupied = self.occupants.get(identifier)
            if occupied:
                if occupied in moves:
                    waiting.append((moves[occupied], 0, identifier))
                continue
            if status in TERMINAL or status in STAYING:
                continue
            arrived = self.state["arrivals"].get(identifier)
            expected = minute(booking.get("arrival_time"))
            if arrived is None and status in {"arrived", "waiting"}:
                arrived = expected if expected is not None else self.now
            if arrived is not None and self.now >= arrived + 30:
                continue
            if (existing in self.rooms and existing not in blocked
                    and existing in room_choices(booking, self.rooms, reserved)):
                reserved.add(existing)
                continue
            if arrived is not None:
                waiting.append((arrived + 30, 1, identifier))
            # A short lookahead allows ready rooms to be assigned before arrival.
            elif expected is not None and self.now <= expected <= self.now + 15:
                waiting.append((expected + 30, 2, identifier))
        options = {
            identifier: room_choices(self.state["bookings"][identifier], self.rooms, blocked | reserved)
            for _, _, identifier in sorted(waiting)
        }
        assignments = allocate(options)
        for identifier in options:
            if identifier not in assignments:
                continue
            destination = assignments[identifier]
            booking = self.state["bookings"][identifier]
            previous = self.occupants.get(identifier)
            if self.action("/assign", {"booking_id": booking["booking_id"], "room": destination}):
                booking["room"] = destination
                if previous:
                    self.state["dirty"][str(previous)] = self.now
                self.save()

    def send_staff(self, notice_clean, notice_repair):
        cleaners = 2 - sum(bool(room.get("cleaner_inside")) for room in self.rooms.values())
        cleanup = {int(room): since + 240 for room, since in self.state["dirty"].items()}
        for room, due in notice_clean.items():
            cleanup[room] = min(cleanup.get(room, due), due)
        for number, _ in sorted(cleanup.items(), key=lambda item: (item[1], item[0])):
            room = self.rooms.get(number)
            if cleaners <= 0:
                break
            if (not room or room.get("occupied_by") or room.get("cleaner_inside")
                    or self.state["repairing"] == number):
                continue
            if self.action("/clean", {"room": number}):
                cleaners -= 1
                room["cleaner_inside"] = True

        if self.state["repairing"] is not None:
            return
        repairs = {int(room): due for room, due in self.state["repairs"].items()}
        for room, due in notice_repair.items():
            repairs[room] = min(repairs.get(room, due), due)
        for number, _ in sorted(repairs.items(), key=lambda item: (item[1], item[0])):
            room = self.rooms.get(number)
            if room and not room.get("cleaner_inside") and self.action("/repair", {"room": number}):
                self.state["repairing"] = number
                self.save()
                break

    def cycle(self):
        try:
            status = self.api.request("/status")
        except APIError as error:
            if error.status != 400 or error.detail.strip():
                raise
            # A live inventory and clock let the runner continue if only /status fails.
            status = self.api.request("/rooms")
            if not status.get("rooms") or minute(status.get("hotel_time")) is None:
                raise error from None
        state = status_name(status.get("status") or status.get("state"))
        previous = self.state["observed_time"]
        if self.now is not None and previous is not None and self.now < previous:
            raise ValueError("The hotel clock moved backwards. Start without --resume for a new day.")
        if (status.get("finished") is True or status.get("done") is True
                or status.get("day_finished") is True
                or state in {"finished", "complete", "completed", "ended"}):
            return False
        if self.now is None or self.now < 360 or state in {"idle", "not_started", "waiting", "ready"}:
            return True
        if self.now >= END_OF_DAY:
            return False
        self.read_bookings()
        self.read_events()
        self.read_rooms()
        self.state["observed_time"] = self.now
        self.save()
        if self.now >= END_OF_DAY:
            return False
        self.read_overrides()
        blocked, moves, clean, repair = self.plan_notices()
        self.reply_to_messages()
        blocked.update(int(room) for room in self.state["repairs"])
        if self.state["repairing"] is not None:
            blocked.add(self.state["repairing"])
        self.assign_rooms(blocked, moves)
        self.send_staff(clean, repair)
        return True
