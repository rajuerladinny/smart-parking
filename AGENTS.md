# Working on Smart Parking

Number-plate-based parking: entry and exit gates, bookings, passes, pricing, payments and a live dashboard. Python 3.10+, FastAPI, SQLite or PostgreSQL. `ROADMAP.md` lists milestones; each one ships as its own pull request.

## Layout

- `smart_parking/pipeline.py`, `vision.py`, `voting.py`, `plates.py` camera frames to a corrected plate
- `smart_parking/parking.py`, `pricing.py`, `payments.py`, `gateway.py` sessions and money
- `smart_parking/api.py` and `static/` API and dashboard
- `smart_parking/edge.py` offline-capable gate devices
- `config.yaml` lanes, pricing, reports

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m smart_parking serve --demo      # http://127.0.0.1:8000
```

## Checks before a pull request

```bash
pip install -r requirements-dev.txt
pytest -q
```

## Project rules

- Camera and model packages are optional (`requirements-vision.txt`). The demo and tests must work without them.
- Payment webhooks must stay signed and safe to receive twice.
- A slow notification provider must never hold up the barrier.
- `db.py` and `pg.py` cover SQLite and PostgreSQL. Check both when storage changes.
- Do not commit real plate images, camera addresses or model weights.

## Git

- Work on a branch and open a pull request. Do not push to `main`.
- Commit in the repo owner's name only, with no co-author or tool attribution lines.
- Never commit `.env` files, keys, local databases or build output.

## Handoff between AI tools

This project is worked on from more than one coding agent (Claude Code, Codex). `HANDOFF.md` in the repo root is how one picks up where the other stopped. It is git-ignored: never commit it.

**When you start:** if `HANDOFF.md` exists, read it, then run `git status`, `git diff` and `git log --oneline -5`. If the notes and the code disagree, trust the code and say so. Continue from "Next steps" unless the user asks for something else.

**While you work:** rewrite `HANDOFF.md` after each finished step, and before any long-running task. Do not wait for the end: a usage limit can stop the session without warning. Keep it under 60 lines, replace old notes instead of appending, and never put secrets or personal data in it.

Use this layout:

```markdown
# Handoff
Updated: <date, time, tool> | Branch: <branch>

## Goal
## Done
## In progress (files touched, what is half-finished)
## Decisions (and why)
## Checks run (command and result; say what was not run)
## Next steps (first one specific enough to start at once)
## Blockers or questions for the owner
```
