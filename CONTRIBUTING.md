# Contributing

Bug reports, ideas and pull requests are all welcome, including ones that take the integration
somewhere new. You don't need to ask before opening a PR. For something larger, an issue first is a
good way to agree on the shape before you've spent much time on it.

## Reporting a bug

The sensor's attributes (`airplay_flags`, `raop_flags`, `info_flags`) are usually the most useful
thing to include, along with:

- the Express's model and firmware version
- what was streaming to it (an iPhone, a Mac, a HomePod, Music Assistant), because
  [the sender matters](README.md#confirmed-against-real-hardware)
- your Home Assistant version and the integration's version

## Setting up

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements_test.txt ruff
pytest -q
ruff check .
```

CI runs those two checks on every pull request, on Python 3.13, plus Home Assistant's and HACS's own
validation. The tests need no hardware.

`state.py` (what a reading means) and `monitor.py` (collecting readings and debouncing them) don't
import Home Assistant, so they can be tested as plain Python. Please keep them that way.

## Pull requests

- One change per PR is easiest to review and release. Small ones are very welcome.
- A bug fix should come with a test that fails without it.
- If behaviour depends on what the hardware does, say what you tested with. Not being able to test
  something isn't a blocker; just mention it.
- Existing entity IDs, options and actions are used in people's automations, so avoid changing how
  they behave unless that's the point of the PR.
- There's no need to change the version or `CHANGELOG.md`. That happens at release, with credit to
  you.

## Captures from other hardware

Readings from other firmware versions, models and senders are valuable even without any code.
`scripts/phase0_diagnostic.py` logs what a device reports over time, and
[`tests/fixtures`](tests/fixtures) holds the captures the tests use. Add new files rather than
replacing the existing ones, and swap out serial numbers, MAC addresses and anything else you'd
rather not publish.
