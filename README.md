# Tern demo

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/manyakaistha/tern-demo?quickstart=1)
[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/manyakaistha/tern-demo)

Tern is a durable MCP harness for weeks-long construction procurement jobs. This repo is the **stage demo only**: one
container, one button, no API keys. The full project (tests, evals, docs, voice, live models) is
[manyakaistha/amber-computer](https://github.com/manyakaistha/amber-computer).

**All data here is fictional** (vendors such as Tarnhollow Power Systems are made up; the app shows a "Fictional demo
data" chip). Chat replies come from a scripted, deterministic provider: no model calls, $0.00 on **Usage & spend**.

## Run it

- **Codespaces:** click the badge. The demo starts by itself on port 7860 and opens in a browser tab (first build takes
  a few minutes). To share it, make port 7860 public in the Ports tab.
- **Render (free):** click *Deploy to Render* (uses `render.yaml`). Free instances have 0.1 CPU: the first page load
  after a sleep takes about 2 to 3 minutes, and each Amber step is slow. See `docs/hosting.md`.
- **Any Docker host:** `docker build -t tern-demo . && docker run --rm -p 7860:7860 tern-demo`, then open
  http://localhost:7860.

## What to click

You play **Amber**, the assistant a project manager talks to. Open **Demo mode** (bottom-right) and send Amber's
requests to Tern one at a time:

1. Buy the 480V main switchgear package.
2. Forward five supplier replies (PDF, Excel, scanned PDF, a no-bid, an unsolicited email).
3. Forward V-B's Revision B, which flips the recommendation.
4. Chase late submittals.
5. Check the job state at any time.

Approvals stay with you: open **Decisions**, or ask Tern in chat ("Stage the award approval", then type `confirm`).
**Simulate crash** is a real `kill -9` of the Tern server; it comes back by itself on the same database and nothing is
sent twice. **Reset demo** wipes the shared sandbox. Also see **Settings → Usage & spend** and **Settings → Model
connections**.

Not connected to or endorsed by Kaya's Amber product. Independent implementation that speaks standard MCP.
