# Orderly

**Bringing order to uncertain orders.** Reliable execution and reconciliation for AI agents
that write into EMRs.

![Orderly's Overview: the naive agent placed 2 MRI orders, Orderly placed exactly 1](docs/overview.png)

**Live demo: <https://34-73-41-248.sslip.io>** (public; synthetic data only)

All data in this project is synthetic. No real patient information is used anywhere.

## The problem

An AI agent places an order in an electronic medical record: "MRI, left knee, for Sarah
Miller". Then it lets the patient know. Most of the time that just works.

Sometimes the EMR saves the order, but its answer never gets back to the agent. The network
drops, the request times out, or the screen freezes. Now the agent doesn't know whether the
order exists, and every obvious move is wrong:

- **Try again**, and the patient may end up with two MRI orders.
- **Assume it worked**, and the patient may never get the MRI.
- **Give up**, and a staff member has to dig through the record by hand.

Orderly never treats "the agent thinks it worked" as proof. It writes every step to a durable
ledger *before* doing it, checks the EMR's actual record whenever an answer is unclear, and only
then moves on. If it still can't tell, it stops and asks a person instead of guessing. The
patient is told about an order only after the order is confirmed.

The dashboard runs the same five failures against a naive agent (which simply retries) and
against Orderly. The naive agent ends up with duplicates; Orderly ends up with exactly one order,
or hands the case to a person.

| Scenario | What breaks | Naive agent | Orderly |
| --- | --- | --- | --- |
| Saved, but the confirmation was lost | The EMR saves the order, then the connection drops | 2 orders | 1 order |
| Saved late | The caller times out; the order appears 3 seconds later | 2 orders | 1 order |
| Failed before saving | The request fails before the EMR saves anything | 1 order | 1 order |
| A similar order already exists | The answer is lost, the EMR drops Orderly's identifier, and someone placed the same MRI by hand a minute earlier | 2 orders | Stops: a person decides |
| The agent crashed mid-task | The agent dies right after the order is saved, then restarts | 2 orders | 1 order |

## How to run it

You need Docker, Python 3.12 and [uv](https://docs.astral.sh/uv/). Use three terminals.

**1. Start the EMR** (HAPI FHIR R4 in Docker, at `http://localhost:8080/fhir`):

```sh
docker compose up -d
uv sync
uv run python -m scripts.seed --lookalike   # waits for HAPI (the first start takes a minute or two)
```

The seed script creates five synthetic patients, including Sarah Miller (MRN `SYN-0001`), and a
7-day-old MRI order for her that Orderly must never mistake for its own. It is safe to run again.

**2. Start the fault proxy** (it sits in front of HAPI and breaks requests on purpose):

```sh
uv run uvicorn orderly.fault_proxy:app --port 8081
```

**3. Start the dashboard:**

```sh
uv run uvicorn orderly.web.app:app --port 8000
```

Open <http://localhost:8000>.

- **Run demo**: pick a scenario and run the naive agent or Orderly. Orderly's timeline fills in
  live as it works ("Check 1 of 4: not found", "Waiting 2s before check 3 of 4…"). You can change
  how many checks it makes and how long it waits.
- **Run all scenarios** (on Run demo) runs the naive agent and Orderly for every scenario, one
  after the other, with progress shown. It takes under a minute. The look-alike scenario goes
  last, so its review card is still waiting when the run ends.
- **Overview** shows the results: orders per scenario, side by side.
- **Actions** lists every step in the ledger, including who resolved a review and when.
- **Review** shows the cases Orderly handed to a person. Each card lists the candidate orders
  side by side, with **This is ours** under each one and a **Not ours** button for the card.

The dashboard needs no internet connection: Chart.js 4.4.1 is included in
`orderly/web/static/vendor/` with its MIT license.

### From the command line

```sh
uv run python -m scripts.demo naive drop_after_commit     # MRI orders for Sarah Miller: 2
uv run python -m scripts.demo orderly drop_after_commit   # MRI orders for Sarah Miller: 1, after the ledger trail
uv run python -m scripts.demo orderly slow_commit --checks 1 --first-wait 0.1   # too few checks: 2 again
```

Scenarios: `pass`, `drop_after_commit`, `slow_commit`, `fail_before_commit`, `lookalike`,
`crash_recovery`. Every run first resets Sarah Miller's record: her orders and notifications
are cleared, and the 7-day-old order is kept. Results are saved to `orderly.db`, so the
dashboard's Overview shows them too.

To set the fault by hand: `curl -X POST localhost:8081/_faults -H 'content-type: application/json'
-d '{"mode": "drop_after_commit", "times": 1}'`.

### Settings

| Environment variable | Default | What it does |
| --- | --- | --- |
| `ORDERLY_DB` | `orderly.db` | SQLite file for the ledger and run results |
| `ORDERLY_PROXY_URL` | `http://localhost:8081` | Where the fault proxy runs |
| `ORDERLY_CHECKS` | `4` | Checks before Orderly decides "not saved" |
| `ORDERLY_CHECK_FIRST_DELAY_S` | `0.5` | Seconds before the first check |
| `ORDERLY_CHECK_BACKOFF` | `2.0` | Each wait is this many times the last one |
| `ORDERLY_RATE_LIMIT` | `10` (served app) | Runs, Run all, resets and review decisions per visitor address per minute; `0` turns it off |
| `ORDERLY_FAULT_MODE`, `ORDERLY_FAULT_DELAY_S`, `ORDERLY_FAULT_TIMES`, `ORDERLY_STRIP_IDENTIFIERS` | `pass`, `5`, unlimited, off | The fault proxy's starting state |

### Tests

```sh
uv run pytest
```

The tests run against the real HAPI in Docker (they skip if it isn't up), and start their own
fault proxy on a free port, so the proxy and dashboard above don't need to be running. Every
scenario has a test, as do both review buttons, crash recovery, and the rule that no
notification is sent before an order is confirmed. The full suite takes about a minute.

## Deploy

The live demo runs at <https://34-73-41-248.sslip.io> on a Google Cloud e2-medium VM
(Ubuntu 24.04, x86_64, 4 GB RAM). These are the exact steps used.

`docker-compose.prod.yml` runs five containers. Only Caddy is reachable from outside:

| Service | What it does |
| --- | --- |
| `caddy` | Ports 80 and 443. HTTPS with an automatic Let's Encrypt certificate for `ORDERLY_DOMAIN`, then the dashboard |
| `dashboard` | The web app; `orderly.db` lives on the `orderly-data` volume |
| `proxy` | The fault proxy, internal only |
| `hapi` | HAPI FHIR, internal only, capped at `HAPI_MEM_LIMIT` (1.5 GB); the JVM uses 70% of that for its heap |
| `seed` | Runs once on every start: waits for HAPI, then creates the synthetic patients |

The demo is public, so there is no login. Instead:

- **One run at a time.** A run, Run all, reset or review decision holds a lock; other visitors
  see "A run is in progress" and the buttons come back when it ends.
- **Rate limit.** Each visitor address gets at most 10 runs, resets or review decisions a minute
  (`ORDERLY_RATE_LIMIT`). Caddy passes on the visitor's real address and discards any
  `X-Forwarded-For` a visitor sends, so it can't be dodged.
- **Synthetic data only**, as the footer says.

### 1. Prepare the server

Ports 80 and 443 must be open in the cloud firewall. On Google Cloud's Ubuntu image nothing
else blocks them; on Oracle Cloud, open them in the server's iptables too.

Add a 2 GB swap file, so a memory spike doesn't kill HAPI:

```sh
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo "/swapfile none swap sw 0 0" | sudo tee -a /etc/fstab
```

Install Docker Engine and the compose plugin from Docker's apt repository, plus git:

```sh
sudo apt-get update && sudo apt-get install -y ca-certificates curl git
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list
sudo apt-get update && sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker ubuntu   # then log out and back in
```

### 2. Clone with a read-only deploy key

The repository is private. Create a key on the server, which never leaves it:

```sh
ssh-keygen -t ed25519 -N "" -C "orderly-gcp deploy key (read-only)" -f ~/.ssh/orderly_deploy
ssh-keyscan -t ed25519 github.com >> ~/.ssh/known_hosts
ssh-keygen -lf ~/.ssh/known_hosts   # must show GitHub's published SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU
printf "Host github.com\n  IdentityFile ~/.ssh/orderly_deploy\n  IdentitiesOnly yes\n" >> ~/.ssh/config
```

Add the public key `~/.ssh/orderly_deploy.pub` to the repository as a deploy key without write
access. From a machine with the GitHub CLI:

```sh
gh repo deploy-key add orderly_deploy.pub --repo yogarajalakshmi-s/orderly --title "orderly-gcp server (read-only)"
```

Then clone on the server:

```sh
git clone git@github.com:yogarajalakshmi-s/orderly.git ~/orderly
```

### 3. Configure and start

Create `~/orderly/.env`; `.env.example` lists every setting. `.env` is not committed:

```sh
cd ~/orderly
printf '%s\n' ORDERLY_DOMAIN=34-73-41-248.sslip.io HAPI_MEM_LIMIT=1536m DOCKER_PLATFORM=linux/amd64 ORDERLY_RATE_LIMIT=10 > .env
chmod 600 .env
docker compose -f docker-compose.prod.yml up -d --build
```

The first build takes about 2.5 minutes on an e2-medium. HAPI is ready about a minute later. The
dashboard starts only after the seed job has finished successfully, and Caddy obtains the
certificate on its own. On an ARM server, set `DOCKER_PLATFORM=linux/arm64`.

### 4. Check it

```sh
docker compose -f docker-compose.prod.yml ps -a        # seed "Exited (0)", the rest running
docker compose -f docker-compose.prod.yml logs seed    # Patient/1000 SYN-0001 Sarah Miller ...
curl -sI https://34-73-41-248.sslip.io/                # 200, with a valid certificate
curl -s -m 5 http://34.73.41.248:8080/ || echo "HAPI not reachable from outside: good"
```

Then open the site, click **Run all scenarios** on Run demo, and compare with a local run. The
naive agent places 2/2/1/2/2 orders, Orderly places 1 everywhere, and the look-alike is sent to a
person.

### Update to the latest code

```sh
cd ~/orderly && git pull && docker compose -f docker-compose.prod.yml up -d --build
```

Run results and the ledger survive an update, because `orderly.db` is on a volume. HAPI's data
does not; the seed job recreates the patients on every start, and each run resets Sarah
Miller's record anyway.

## Architecture

```
scripted agent ──▶ Orderly engine ──▶ fault proxy :8081 ──▶ HAPI FHIR R4 :8080/fhir
(order the MRI,         │             pass                  the "EMR", in Docker
 then notify)           │             drop_after_commit
                        │             slow_commit
                        │             fail_before_commit
                        │
                        ├── action ledger (SQLite)
                        │     every step is written before the call it leads to
                        │
                        ├── reconciliation
                        │     when an answer is unclear, look in the EMR:
                        │     correlation ID first, then matching details, with backoff
                        │
                        └── human review queue
                              too close to call, so a person decides

dashboard :8000 (FastAPI, Jinja, plain JS): reads the ledger, starts runs, resolves reviews
```

| Piece | Where | What it does |
| --- | --- | --- |
| FHIR client | `orderly/fhir_client.py` | Creates and searches `ServiceRequest` (the order) and `Communication` (the notification) |
| Fault proxy | `orderly/fault_proxy.py` | Forwards to HAPI, or breaks writes in one of four ways |
| Ledger | `orderly/ledger.py` | One row per action, plus every state change, every check, and every person's decision |
| Reconciliation | `orderly/reconcile.py` | Looks for the order in the EMR: by correlation ID, then by matching details |
| Engine | `orderly/engine.py` | Runs the workflow step by step through the ledger; resumes unfinished work on start |
| Review | `orderly/review.py` | Turns stuck actions into plain-English cards and applies a person's decision |
| Naive agent | `orderly/naive_agent.py` | The same workflow with "on any error, retry", for comparison |
| Dashboard | `orderly/web/` | Overview, Run demo, Actions, Review |

Every order Orderly places carries a correlation identifier,
`identifier: [{system: "urn:orderly:action-id", value: <action id>}]`, which is the order's
FHIR `ServiceRequest` (CPT 73721, SNOMED CT left knee, status `active`, intent `order`).

Each action moves through these states, and each state is written before the call it leads to,
so a crash at any point can be picked up where it stopped:

```
PLANNED ─▶ DISPATCHED ─▶ SUCCEEDED
                     ├─▶ FAILED              (400 or 422: the EMR refused it, nothing to check)
                     └─▶ OUTCOME_UNKNOWN ─▶ VERIFIED_PRESENT   found it: treat as done, don't retry
                                        ├─▶ VERIFIED_ABSENT    not there after every check: safe to retry
                                        └─▶ NEEDS_HUMAN        too close to call: a person decides
```

## Design trade-offs

### Correlation ID vs matching on details

Orderly stamps every order with its own ID (`urn:orderly:action-id|<id>`), and searches for that
ID first. If exactly one order carries it, the answer is certain: that order is ours. It doesn't
matter how many similar orders the patient has, or when they were placed.

But some EMRs drop identifiers they don't recognise. So when the ID search finds nothing, Orderly
falls back to matching on details: same patient, same procedure code, same body site, and an
order date (`authoredOn`) inside the action's time window, from 5 minutes before the action was
planned to 1 minute after now. It never uses `meta.lastUpdated`, because any later edit to an old
order would make it look new.

Matching on details is much weaker than an ID. "Same patient, same MRI, same knee" is exactly
what a legitimate second order looks like. So Orderly only accepts a details match when there is
exactly one candidate and its order date is exactly the one Orderly sent. Anything else (two
candidates, or one with a different time) goes to a person. Orders that carry a *different*
Orderly ID are ruled out, and the 7-day-old order falls outside the window.

### Why check before retrying

A lost answer doesn't mean a lost order. In the main scenario the EMR saved the order and only
the reply was lost; a retry would create a second MRI order. For a medical order a duplicate is
not harmless: it can mean a second scan, a second bill, or a confused care team.

Checking first costs a few seconds. Retrying blindly can cost a duplicate order. Orderly always
pays the seconds. It retries only after every check comes back empty (`VERIFIED_ABSENT`), and
never more than 3 attempts in all.

### Why a 4xx other than 400 or 422 counts as "unknown"

A 400 or 422 means the EMR read the request and refused it: the payload was bad, so nothing was
saved and retrying the same payload won't help. Orderly records those as `FAILED` and stops.

Any other answer leaves the question open. A 5xx can come after the write is committed. A 408,
429 or 499 often comes from a gateway, load balancer or proxy in front of the EMR, which never
knew whether the EMR saved the order. A 409 can even mean "this already exists". A 401, 403 or
404 can come from an expired session or a misrouted request at that same front door, and says
nothing about the order itself. Treating any of these as "nothing was saved" is the dangerous mistake, because it leads
to a duplicate; treating it as "unknown" only costs a check. So only the two codes that clearly
mean "refused" are trusted; everything else, along with timeouts and dropped connections, is
checked in the EMR.

### Check count vs speed

A late save is the hard case: the EMR saves the order *after* the caller has given up. If
Orderly checks too few times, or too soon, it decides "not saved", retries, and the late order
lands on top of the retry: a duplicate.

The default is 4 checks waiting 0.5, 1, 2 and 4 seconds: 7.5 seconds in all, comfortably longer
than the demo's 3-second late save. That makes the worst case slower. To see the trade-off, run
"Saved late" with 1 check: Orderly produces 2 orders, and a test proves it. Backoff (doubling the
wait) keeps the early checks fast for the common case, where the order is already there, while
still covering a slow EMR. The right numbers depend on the EMR (see below), so they are settings,
not constants.

### When to hand off to a person

Orderly stops and asks a person when the evidence could honestly go either way:

- more than one order matches the details, or
- one order matches but its time differs from the one Orderly sent, so it could be an older,
  legitimate order.

It does not hand off when it can be sure: an ID match, or nothing found after every check.
Handing off has a cost: a person's time, and a patient who waits longer for their notification.
So the bar is "a careful person could not tell from the record either", not "anything unusual".

While a case waits, nothing is sent to the patient, and restarting the engine doesn't push past
the person. The review card shows what Orderly tried, why it stopped, and each candidate side by
side (date placed, identifiers, procedure, body side, source).

- **This is ours** marks the chosen order as confirmed and sends the notification about that
  order.
- **Not ours** places the order once more with a fresh correlation ID, reads it back by that ID
  to confirm it, then notifies.

The ledger records who decided and when, and the Actions tab shows it. "Uncertain outcomes
resolved" on the Overview counts only cases Orderly settled by checking the EMR; a person's
decisions are not included.

### What I'd do next for a real EMR

- **A browser adapter.** Many EMR workflows have no write API, only a web UI. The engine already
  talks to the EMR through a small client (create order, search orders, notify). A browser adapter
  would implement the same calls by driving the UI. The same "lost answer" problem shows up there
  as a frozen page or a spinner that never ends, and reconciliation would read the order list on
  screen.
- **A vendor sandbox** such as athenahealth's (or Epic's or Oracle Health's). Run the same five
  scenarios against a real vendor API to learn which identifiers it keeps, how its searches behave,
  and which errors it actually returns. Orderly's fallbacks exist precisely because those answers
  differ from vendor to vendor.
- **Timing per EMR.** Measure how long each EMR takes to make a saved order visible in search, and
  how its errors behave under load. Then set the check count and waits per EMR (and per action
  type) from those measurements, instead of one default for all.

Concurrent edits, LLM planning, and real vendor connections are out of scope for this project.

## Project layout

```
orderly/            the package: fhir_client, fault_proxy, ledger, reconcile, engine, review,
                    naive_agent, orderly_runner, scenarios, web/
scripts/            seed.py, orders.py (create and search by hand), demo.py
tests/              one test file per area; they run against HAPI in Docker
docs/overview.png   the screenshot above
```
