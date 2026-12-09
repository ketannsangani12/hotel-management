"""Interpret guest requests and choose rooms using the hotel inventory."""
import re

ROOM_SIZE = {"single": 0, "double": 1, "family": 2}
FLOORS = {"first": 1, "second": 2, "third": 3, "fourth": 4,
          "ground": 1, "top": 4, "lowest": 1, "highest": 4}
FLOOR_WORD = r"[1-4](?:st|nd|rd|th)?|first|second|third|fourth|ground|top|lowest|highest"
ROOM_NUMBER = r"[1-4]0[1-5]"


def minute(value):
    match = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)", str(value or ""))
    return int(match[1]) * 60 + int(match[2]) if match else None


def floor_number(value):
    return FLOORS[value] if value in FLOORS else int(value[0])


def mentioned_floors(text):
    pattern = rf"\b(?:floor\s+({FLOOR_WORD})|({FLOOR_WORD})\s+floor)\b"
    floors = {floor_number(left or right) for left, right in re.findall(pattern, text)}
    for first, connector, last in re.findall(
        rf"\bfloors?\s+({FLOOR_WORD})\s*(and|or|,|to|through|-|–)\s*({FLOOR_WORD})\b", text
    ):
        start, end = floor_number(first), floor_number(last)
        if connector in {"to", "through", "-", "–"}:
            floors.update(range(min(start, end), max(start, end) + 1))
        else:
            floors.update({start, end})
    return floors


def mentioned_rooms(text):
    match = re.search(rf"\b({ROOM_NUMBER})\s*(?:-|–|to|through)\s*({ROOM_NUMBER})\b", text)
    rooms = {int(room) for room in re.findall(rf"\b{ROOM_NUMBER}\b", text)}
    if match:
        rooms.update(room for room in range(int(match[1]), int(match[2]) + 1)
                     if 1 <= room % 100 <= 5)
    return rooms


def room_choices(booking, rooms, unavailable):
    requested_size = ROOM_SIZE.get(str(booking.get("room_type", "")).lower())
    if requested_size is None:
        return []

    text = str(booking.get("comment") or "").lower()
    floors, excluded_floors, exact, excluded_rooms, nearby = set(), set(), set(), set(), set()
    step_free = booking.get("step_free") is True or re.search(
        r"\b(step[- ]free|wheelchair|no stairs|can't (?:use|climb) stairs|cannot (?:use|climb) stairs)\b",
        text,
    )
    for clause in re.split(r"[.;!?]|\b(?:but|and)\s+(?=not|avoid|away|near|next to)", text):
        clause_floors = mentioned_floors(clause)
        clause_rooms = mentioned_rooms(clause)
        if re.search(r"\b(?:next to|adjacent to|near|close to|same floor as)\b", clause):
            nearby.update(clause_rooms)
        elif re.search(r"\b(?:not|no|avoid|away from|different from|except)\s+(?:the\s+)?"
                       rf"(?:rooms?\b|floors?\b|(?:{FLOOR_WORD})\s+floor|{ROOM_NUMBER})", clause):
            excluded_floors.update(clause_floors)
            excluded_rooms.update(clause_rooms)
        else:
            floors.update(clause_floors)
            exact.update(clause_rooms)

    eligible = []
    for number, room in rooms.items():
        size = ROOM_SIZE.get(str(room.get("type", "")).lower(), -1)
        floor = number // 100
        if (number in unavailable or room.get("occupied_by") or room.get("clean") is not True
                or room.get("cleaner_inside") or size < requested_size
                or floor in excluded_floors or number in excluded_rooms):
            continue
        if (step_free and floor != 1) or (floors and not step_free and floor not in floors):
            continue
        if exact and number not in exact:
            continue
        if nearby and (number in nearby or all(number // 100 != other // 100 for other in nearby)):
            continue
        if nearby and re.search(r"\b(?:next to|adjacent to)\b", text):
            if all(abs(number - other) != 1 for other in nearby):
                continue
        low_floor = re.search(r"\b(?:low|lower) floor\b", text)
        high_floor = re.search(r"\b(?:high|higher|upper) floor\b", text)
        floor_rank = floor if low_floor else -floor if high_floor else floor == 1
        room_rank = min((abs(number - other) for other in nearby), default=0)
        eligible.append(((size - requested_size, room_rank, floor_rank, number), number))
    return [number for _, number in sorted(eligible)]


def allocate(choices):
    """Match as many bookings as possible, keeping earlier bookings' choices where possible."""
    owners = {}

    def place(booking_id, seen):
        options = choices[booking_id]
        for room in options:
            if room not in owners and room not in seen:
                owners[room] = booking_id
                return True
        for room in options:
            if room in seen:
                continue
            seen.add(room)
            if place(owners[room], seen):
                owners[room] = booking_id
                return True
        return False

    for booking_id in choices:
        place(booking_id, set())
    return {booking_id: room for room, booking_id in owners.items()}


TOPICS = {
    "room_problem": r"\b(broken|leak\w*|out of order|blocked|clogged|jammed|won['’]t (?:turn|open|close|lock|flush|work|switch|stop)|not (?:working|flushing|draining|heating|cooling)|doesn['’]t (?:work|flush|open|close|lock|turn)|no (?:hot water|heat|power)|not (?:hot|cold) enough|faulty|flicker\w*|cracked|shattered|exposed wire\w*|maintenance)\b",
    "noise": r"\b(nois\w*|loud\w*|banging|shouting|party|can['’]t sleep|thin walls)\b",
    "late_arrival": r"\b(?:late (?:arrival|check[- ]?in)|running late|delayed|arriv\w*[^.!?]{0,35}\blate(?:r)?\b|after midnight)\b",
    "early_checkin": r"\b(?:early check[- ]?in|check[- ]?in early|check in (?:now|before|ahead of)|arriv\w*[^.!?]{0,35}\bearl(?:y|ier)\b|room ready yet)\b",
    "refund": r"\b(refund\w*|reimburse\w*|money back|compensat\w*|reverse (?:the |my )?charge|return (?:the |my )?payment)\b",
    "lost_property": r"\b((?:i|we) (?:lost|left|forgot|misplaced)|lost property|left behind|missing (?:item|wallet|bag|phone|passport|keys)|did you find my)\b",
    "safety": r"\b(unsafe|danger\w*|hazard\w*|injur\w*|hurt|bleed\w*|sparks?|sparking|smoke|fire|electric shock|gas (?:smell|leak)|smell\w* (?:of |like )?gas|exposed wir\w*|shattered glass|broken glass|flood\w*|cannot lock|won['’]t lock|doesn['’]t lock|can['’]t lock|slip\w* (?:on|hazard)|someone could (?:fall|get hurt))\b",
}

REPLIES = {
    "room_problem": "Thank you for reporting the issue. We'll arrange for maintenance to check it.",
    "noise": "I'm sorry about the noise. We'll look into the disturbance.",
    "late_arrival": "Thanks for letting us know. We've noted your later arrival. Please check in with reception when you get here.",
    "early_checkin": "Please check with reception when you arrive. Early check-in depends on whether a suitable room is ready.",
    "refund": "I've passed your refund request to the manager for review. The manager will confirm the outcome.",
    "lost_property": "We'll check with reception and housekeeping. If you haven't already, please tell us where you last saw the item.",
    "safety": "Please keep away from the hazard and alert reception immediately. I've escalated your report for urgent attention.",
    "question": "Thanks for getting in touch. Please check with reception for help with your question.",
}


def guest_reply(text):
    cleaned = re.sub(r"\b(?:no need for|not asking for|don['’]t want) (?:a )?refund\b", "", text.lower())
    topics = [topic for topic, pattern in TOPICS.items() if re.search(pattern, cleaned)]
    asks_question = re.search(
        r"\b(?:wifi|wi-fi|breakfast|parking|password|pool hours|checkout time|check-out time|luggage storage|directions)\b",
        cleaned,
    )
    if asks_question or not topics:
        topics.append("question")
    ordered = ["safety"] + [topic for topic in topics if topic != "safety"]
    return topics, " ".join(REPLIES[topic] for topic in ordered if topic in topics)


def notice_plan(text, occurred_at):
    """Translate common maintenance and clearance notices into room actions."""
    text = text.lower()
    start = minute(occurred_at)
    deadline_match = re.search(
        r"\b(?:by|before|deadline(?:\s+(?:is|at))?|no later than|"
        r"(?:empty|vacant|clean|ready)\s+at)\s+(\d{1,2}:\d{2})", text,
    )
    relative = re.search(r"\bwithin\s+(\d+)\s+(hotel\s+)?(minutes?|hours?)\b", text)
    deadline = minute(deadline_match[1]) if deadline_match else None
    if deadline is None and relative and start is not None:
        deadline = start + int(relative[1]) * (60 if relative[3].startswith("hour") else 1)
    until_match = re.search(r"\b(?:until|through)\s+(\d{1,2}:\d{2})", text)
    until = minute(until_match[1]) if until_match else None
    hold = re.search(
        r"\b(?:stay|remain|keep)\b[^.!?]*?\bfor\s+(?:the next\s+)?"
        r"(\d+|a|an|one|two|three|four)\s+(?:hotel\s+)?(minutes?|hours?)\b", text,
    )
    if until is None and hold and (deadline is not None or start is not None):
        quantities = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4}
        amount = int(hold[1]) if hold[1].isdigit() else quantities[hold[1]]
        until = (deadline if deadline is not None else start) + amount * (
            60 if hold[2].startswith("hour") else 1
        )
    if until is None and re.search(r"\b(?:for|rest of) the (?:day|run)\b|\brest of today\b", text):
        until = 22 * 60

    actions = {key: set() for key in ("block", "move", "clean", "repair")}
    unsupported = False
    last_rooms = set()
    clauses = re.split(
        r"[.\n;!?]+|\band\s+(?=(?:repair|clean|move|relocate|block|keep|vacate|do not)\b)", text,
    )
    for clause in clauses:
        rooms = mentioned_rooms(clause)
        rooms.update(floor * 100 + offset for floor in mentioned_floors(clause) for offset in range(1, 6))
        if rooms:
            last_rooms = rooms
        rooms = rooms or last_rooms
        if not rooms:
            continue
        move = re.search(
            r"\b(mov(?:e|ed|ing)|relocat(?:e|ed|ing)|rehouse|evacuat(?:e|ed)|vacat(?:e|ed)|"
            r"clear(?:ed)?|empty|vacant|out of (?:the )?room)\b", clause,
        )
        if re.search(r"\b(?:do not|don['’]t|must not)\s+(?:move|relocate|evacuate|vacate)\b", clause):
            move = None
        block = re.search(
            r"\b(block|clos(?:ed|e)|unavailable|out of (?:service|use|order)|off[- ]limits|do not (?:assign|use|book)|"
            r"must (?:be |stay |remain )?(?:empty|vacant)|keep[^.;]*\b(?:clear|empty|vacant|out of service))\b", clause,
        )
        clean = re.search(r"\b(clean|deep[- ]clean|cleaning|housekeeping|sanitize|sanitise)\b", clause)
        repair = re.search(r"\b(repair|fix|maintenance|technician)\b", clause)
        if move:
            destination = re.search(r"\b(?:to|into)\s+(.+)$", clause)
            if destination and (mentioned_rooms(destination[1]) or mentioned_floors(destination[1])):
                unsupported = True
                continue
            source = re.search(r"\b(?:from|out of)\s+(.+?)(?:\s+(?:to|into)\s+(?!\d{1,2}:)|$)", clause)
            if source:
                source_rooms = mentioned_rooms(source[1])
                source_rooms.update(
                    floor * 100 + offset for floor in mentioned_floors(source[1]) for offset in range(1, 6)
                )
                rooms = source_rooms or rooms
            actions["move"].update(rooms)
            actions["block"].update(rooms)
        if block:
            actions["block"].update(rooms)
        if clean and not re.search(r"\b(?:do not|don['’]t|no)\s+(?:send\s+)?(?:a\s+)?clean", clause):
            actions["clean"].update(rooms)
        if repair and not re.search(r"\b(?:do not|don['’]t|no)\s+(?:send\s+)?(?:a\s+)?(?:repair|fix|maintenance)", clause):
            actions["repair"].update(rooms)

    return {**{key: sorted(value) for key, value in actions.items()},
            "deadline": deadline, "until": until, "unsupported": unsupported or not any(actions.values())}
