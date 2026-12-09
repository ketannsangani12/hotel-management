# Hotel day runner

A local Python program that operates the 20-room hotel from the interview exercise using its JSON API. The runner uses the Python standard library. It requires Python 3.10 or later and runs on macOS or Linux.

## Run a practice day

1. Open a terminal in this directory.
2. Start a practice day on the exercise page and immediately run the command below.
3. Enter the API key when prompted. The prompt hides what you type. You can also supply the key through the `HOTEL_API_KEY` environment variable.
4. Leave the terminal running until it reports that the hotel day finished. The exercise page shows your score.

```sh
python3 -m hotel
```

Repeat these steps for the final run after starting it on the exercise page. To recover from an interruption during the **same** day, use `python3 -m hotel --resume`. Start without `--resume` for each new day. The checkpoint contains simulation data and is ignored by Git. Run only one hotel operator against a day.

## How it makes decisions

- The event feed supplies current booking details. The hourly report fills in missing information and the live room list determines occupancy, cleanliness and cleaner availability.
- It assigns clean rooms to arriving guests and looks up to 15 hotel minutes ahead. It enforces room size and step-free access, uses recognized room and floor preferences, and matches competing bookings against available rooms. It normally keeps guests in their existing rooms.
- Cleaning is queued by checkout time. The runner dispatches up to two cleaners to vacant rooms and sends one repair worker at a time.
- Replies follow the documented message topics and escalate refund requests and safety issues. The repair queue prioritizes the earliest deadline.
- Requests are paced below the five-per-second API limit. The runner saves its event cursor and work to a checkpoint so it can resume after interruption.

Room preferences, messages and notices are interpreted with rules. The simulator supplies room numbers and floors but no room layout or amenities. Requests that depend on information outside that inventory, and language outside the supported patterns, may require review.

## Handle a midday notice

The terminal prints the notice and event ID. The runner recognizes common room and floor closures, vacancy requests, cleaning and repairs. Check the notice text against the actions in the terminal. To update the plan while the runner is active, save `notice-overrides.json` in this directory. Use the actual event ID as the key.

```json
{
  "75": {
    "block": [301, 302, 303, 304, 305],
    "move": [301, 302, 303, 304, 305],
    "repair": [304],
    "deadline": "14:30",
    "until": "16:00"
  }
}
```

An override replaces the automatic action lists for that event. Omitted action lists are empty. Omitted times preserve the parsed times. `block` reserves rooms out of inventory, `move` also relocates their occupants, and `clean` and `repair` queue staff. Scheduled actions start as soon as possible. Remove the sample override before using a new day with the same event IDs.

## Verify locally

```sh
python3 -m unittest discover -s tests -v
```

The tests use a local mock API. The runner also accepts `--url` to point it at a compatible simulator.
