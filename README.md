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
model key, no paid model calls). Voice input is off in this hosted demo. Visitors share one sandbox, and the Space
sleeps after inactivity, so the first visit after a sleep takes about 30 seconds to start.

Not connected to or endorsed by Kaya's Amber product. Independent implementation that speaks standard MCP.
