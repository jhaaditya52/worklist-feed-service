# Magnolia Bay worklist feed

Loads a health plan's paged member export and recent claims, keeps one record per member, and gives care managers a ranked list of who to call about open GSD and EED care gaps. All data is synthetic.

Live: https://worklist-feed-service-production.up.railway.app

## For reviewers: how to try it

Public pages need no key: `/`, `/healthz`, `/readyz`, `/status` (totals only), `/docs`.

Member data needs an API key. **The two keys are in the submission, not in this repo.** The demo key opens four invented members (care manager `Demo CM`). The other opens the Magnolia Bay test data.

1. Open [/docs](https://worklist-feed-service-production.up.railway.app/docs).
2. Click **Authorize** (top right), paste the **demo key** only (no `Bearer`), click **Authorize**, then **Close**.
3. **See the call list:** open `GET /v1/worklist`, click **Try it out**, type `Demo CM` in `care_manager`, click **Execute**.
4. **Log a call:** open `POST /v1/outcomes`, click **Try it out**. In `idempotency-key` type any 8 or more characters, for example your initials and the time. Use this body, with the first `member_id` from step 3, then **Execute**:
   `{"member_id": "DEMO-M-001", "outcome": "voicemail"}`
5. **Send it again** unchanged: the reply says `"replayed": true`, and the call is recorded once.
6. **List again** (step 3): that member is now last.

Please use the demo key for outcomes. `opted_out` cannot be undone.

| Endpoint | Role | Does |
|---|---|---|
| `POST /v1/imports` | operator | Upload `members` page files and a `claims` file |
| `GET /v1/members?care_manager=` | care_manager | Everyone assigned, with why anyone is left off |
| `POST /v1/members/lookup` | care_manager, agent | One member; contact details for care managers only |
| `GET /v1/worklist?care_manager=&list=` | care_manager, agent | `call` or `find_contact`, ranked |
| `GET /v1/todays-20?care_manager=&as_of=` | care_manager, agent | The 20 to call first, with the deadline boost |
| `POST /v1/outcomes` | care_manager | reached, voicemail, no_answer, wrong_number, opted_out |

## Run it

Needs Python 3.12 and Postgres.

```sh
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
createdb worklist && createdb worklist_test
python scripts/make_keys.py          # writes private/keys.env (ignored by Git)
export DATABASE_URL=postgresql://localhost/worklist
export KEY_HASHES="$(grep '^KEY_HASHES=' private/keys.env | cut -d= -f2-)"
uvicorn app.main:app
pytest                               # wipes worklist_test; refuses non-local databases
pytest --cov=app --cov-branch        # with coverage (99% at the last run)
```

### Load the demo data

With the server running, in a second terminal in the repo:

```sh
export DEMO_OPS_KEY="$(grep '^DEMO_OPS_KEY=' private/keys.env | cut -d= -f2-)"
curl -H "Authorization: Bearer $DEMO_OPS_KEY" \
  -F members=@demo_data/members_page_1.json \
  -F claims=@demo_data/claims.json \
  http://127.0.0.1:8000/v1/imports
```

Run it twice: the second run reports `new_versions: 0`.

Docker: `docker build -t worklist .` then run with `DATABASE_URL`, `KEY_HASHES` and `-p 8000:8000`.

Settings: `RECENT_DAYS_REACHED` (7), `RECENT_DAYS_ATTEMPT` (1).

GitHub Actions runs the tests and builds the Docker image on every push.

## Why this stack, database and login

- **FastAPI:** it validates input and gives reviewers a `/docs` page to try the API, with little code.
- **Postgres:** unique keys and transactions make imports and outcomes safe to repeat.
- **Railway:** app and Postgres in one project, deployed on each push, with sleep mode off. It is on the free trial.
- **API keys:** each key fixes the tenant and role, and there are no passwords to manage. Only hashes are stored.
- **What API keys give up:** no expiry, no single sign-on or second factor, anyone holding a key can use it, and changing one needs a redeploy.

## How it decides

- **Keys:** a key belongs to one tenant and one role. Callers never name the tenant. Only key hashes are stored.
- **Idempotency:** rows are keyed by tenant, source, record ID and content hash. An older export never overrides a newer one; between two rows with the same date, the one that forbids more contact wins. An import is one transaction and needs every page.
- **Gaps:** the export's open gaps, minus claims marked `closes_gap` for that measure in the measure year.
- **Never listed:** deceased, do not contact, opted out, pending, or a newest row that was rejected.
- **find_contact:** the number on file got `wrong_number`, or cannot be dialled. A new number returns the member.
- **Order:** recently contacted last; then more gaps, higher risk tier, longest since contact, member ID.
- **Privacy:** no member IDs in URLs or logs. Every member view is audited; if the audit fails, no data is returned.

## Today's 20

Twenty per care manager, from the call list only, with the same exclusions and claim closure. Score is 1000 per open gap plus risk tier. When fewer than 30 days remain in the measure year (ends 31 Dec 2026), each open gap adds 1000 more. Recently contacted members still rank last.

Because gaps already outrank risk tier, the boost raises scores but does not change today's order. `as_of` previews the boost and recency for a later date; gaps and claims stay at the snapshot date. To roll back, revert the Stage 3 commits, newest first: there is no database change.

## Confirmed by Tomas

- The measure year ends 31 Dec 2026.
- Today's 20 is per care manager, and short lists are fine.

## Assumptions to confirm

- Today is 29 Dec 2026. For recency only, the later of 29 Dec and the current date is used, because logged calls carry the real time.
- Risk tier 4 is the highest. Adding risk tier to the order is our choice.
- `A1C-LAB` claims do not close GSD: they have no result value and are marked informational.
- Pending members wait until active.

## Data issues found

| Issue | Handling |
|---|---|
| Export dated 23 Dec, snapshot given as 29 Dec | Use 29 Dec as today |
| 11 do-not-contact, 2 of them with `phone: true` | Never listed |
| 3 deceased, 2 pending | Never listed |
| 4 unusable phones (truncated, blank, N/A, 7 digits) | find_contact |
| 20 last outcomes are wrong_number | find_contact |
| 27 numbers shared by 66 members | Warning to confirm identity; never says who else |
| Two members with the same name and birth year, different IDs | Not merged |
| `open_gaps` order varies | Normalised |
| 6 care managers in the export, brief says 26 | Served as given |
| No tenant, Medicaid ID, claim ID, reversal status, lab or contact-log file | See cut list |

## Known limitations

- Not load-tested. Every worklist request rebuilds the tenant's lists in memory.
- No way to undo a mistaken opt-out.
- The shared-number warning appears on 45 of 77 calls, so it may be ignored.
- Any care manager key sees its whole tenant, including another manager's Today's 20.
- The API cannot list care manager names; you need one from the export.
- A rejected row without a member ID cannot hold anyone back.
- A file with a null character or NaN is refused whole.
- The upload is read before the key is checked, so the 5 MB limit is not enforced early.
- Members missing from a newer export are kept, not removed.
- `today` is a stored date; nothing advances it for gaps.

## Cut list

- Matching one person across different IDs: no Medicaid ID or full birth date to do it safely. Possible duplicates are not flagged.
- Reversals and a lab feed: not in the data.
- Queue, staging and precomputed lists: see [ARCHITECTURE.md](ARCHITECTURE.md).
- Metrics, dead-letter replay and a merge audit trail. Rejected rows are kept in a quarantine table.
- Per-care-manager access limits.

## AI usage

Claude wrote most of the code and helped with design and review; I made the decisions. I ran two Claude sessions that shared a notes file: one planned, reviewed and helped draft my written answer; Claude Code wrote the code, tests, Dockerfile and documents, and deployed to Railway. I passed findings between them.

Cross-checking caught real problems:

- The builder found the first design would have called members whose gaps were already closed, and spotted shared phone numbers.
- The reviewer found contacted members stayed at rank 1.
- A recency rule suggested in review never expired for logged calls.
- A final code scan found that a do-not-contact row could lose to another row with the same date.

All four were fixed. Checks: 92 automated tests, a repeat import, cross-tenant requests, and a Git history search for member data and keys.
