---
title: Tern — durable procurement agent demo
emoji: 🐦
colorFrom: green
colorTo: yellow
sdk: docker
app_port: 7860
pinned: false
short_description: Play Amber and send Tern a weeks-long procurement job.
---

# Tern demo

Tern is a durable MCP harness for weeks-long construction procurement jobs. In this demo **you play Amber**, the
assistant a project manager talks to, and send Tern Amber's predecided requests one at a time from **Demo mode**
(bottom-right):

1. Amber asks Tern to buy the 480V main switchgear package.
2. Amber forwards five supplier replies (PDF, Excel, scanned PDF, a no-bid, an unsolicited email).
3. Amber forwards V-B's Revision B, which flips the recommendation.
4. Amber asks Tern to chase late submittals.
5. Amber checks the job state at any time.

Approvals stay with you: open **Decisions**, or ask Tern in chat ("Stage the award approval", then type `confirm`).
A spoken "confirm" never approves spending. **Simulate crash** is a real `kill -9` of the Tern server; it comes back by
itself on the same database and nothing is sent twice. **Reset demo** wipes the shared sandbox.

All data is synthetic. Chat replies come from a scripted, deterministic provider built from the live job state (no
model key, no paid model calls; the cost shown for replay is $0.00). Voice input is off in this hosted demo. Visitors
share one sandbox. The web app labels everything as "Fictional demo data".

Also in this build: **Settings → Usage & spend** (model tokens and cost per chat), **Settings → Model connections**
(choose the model chat uses; the hosted demo stays on the scripted provider unless you connect your own), and voice
with Enter-to-send when a transcription key is configured locally.

**Hosting:** GitHub Codespaces (`.devcontainer/`, free tier) is the supported route; see `docs/hosting.md`. The demo
starts by itself on port 7860 when the codespace starts (first build takes a few minutes); make the port public to
share it. Hugging Face Docker Spaces also work from this Dockerfile but need HF PRO.

Not connected to or endorsed by Kaya's Amber product. Independent implementation that speaks standard MCP.
