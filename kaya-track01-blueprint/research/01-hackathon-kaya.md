# Research: Kaya AI Grand Challenge (Edition 2) and Kaya AI / Amber

Researched 2026-11-24. Devpost pages are the primary source. Short quotes are under 15 words; the rest is paraphrase.

## Sources fetched

| URL | Status | Date |
|---|---|---|
| https://kaya-ai-grand-challenge.devpost.com/ | WebFetch failed (HTTP 403). curl with a browser User-Agent worked (200) | 2026-11-24 |
| https://kaya-ai-grand-challenge.devpost.com/rules | WebFetch 403. curl ok | 2026-11-24 |
| https://kaya-ai-grand-challenge.devpost.com/details/dates | WebFetch 403. curl ok | 2026-11-24 |
| https://kaya-ai-grand-challenge.devpost.com/resources | WebFetch 403. curl ok | 2026-11-24 |
| https://kaya-ai-grand-challenge.devpost.com/updates | curl ok. No updates posted yet | 2026-11-24 |
| https://kaya-ai-grand-challenge.devpost.com/project-gallery | curl ok. Gallery not published yet | 2026-11-24 |
| https://usekaya.ai/ | ok (WebFetch and curl) | 2026-11-24 |
| https://usekaya.ai/products/amber | ok | 2026-11-24 |
| https://usekaya.ai/products/supply-chain | ok | 2026-11-24 |
| https://usekaya.ai/products/last-mile | ok | 2026-11-24 |
| https://usekaya.ai/products/ofci | ok. It is the "Kaya AI Control Tower" page | 2026-11-24 |
| https://usekaya.ai/industries/datacenter | ok | 2026-11-24 |
| https://usekaya.ai/about-us/members | ok. Names only; bios sit behind "Read now" links that were not followed | 2026-11-24 |
| https://usekaya.ai/news/recent-news | ok. Headlines only | 2026-11-24 |
| https://usekaya.ai/amber, /press, /mcp | failed (404) | 2026-11-24 |
| WebSearch (several queries) | ok. Results are search-summary level | 2026-11-24 |
| https://github.com/madhavzanwar/sitemind (README) | ok. A student entry for Track 01, third-party | 2026-11-24 |
| https://www.enr.com/articles/61022-kaya-brings-ai-to-construction-supply-chains-procurement | Seen only as a search result, not fetched | n/a |
| https://prnewswire.com/news-releases/kaya-ai-launches-with-5-3m-pre-seed-to-transform-data-center-and-mission-critical-project-supply-chains-with-ai-302356728.html | Seen only as a search result, not fetched | n/a |
| https://internshala.com/competitions/the-dawn-of-superintelligence-kaya-ai-grand-challenge-2026/ and hackathonradar.com listing | Seen only as search results, not fetched | n/a |

Not fetched: the usekaya.ai case-study pages, the news article bodies, the founder bios, the Discord, and any LinkedIn or X posts.

## 1. Overview, theme, divisions, tracks

Source for this whole section: https://kaya-ai-grand-challenge.devpost.com/ (overview), plus /rules and /resources.

**Overview**
- Title: "The Dawn of Superintelligence | Kaya AI Grand Challenge". Tagline: "where innovation meets the grounds of construction".
- Edition 2 of Kaya's India hackathon. Public hackathon, Devpost location "Mumbai" (hybrid: online Round 1, live finale in Mumbai).
- 286 participants at fetch time. Devpost tags: Kaya AI, IoT, Machine Learning/AI, Enterprise.
- Kaya describes itself as "the #1 AI-powered Supply Chain Platform in construction", recognised by BuiltWorlds as a Top AI-Driven AEC Solution for 2026.
- Premise: Amber is Kaya's procurement agent. It coordinates work and hands each job to the best-suited agent. Entrants build one of those agents. The brief says "Not a standalone app: an agent Amber can rely on", and that it should be "a product, with a clear job, a clear user".
- The page says "not a feature: a product, with a clear job, a clear user, and an output someone on a job site would act on tomorrow" (paraphrased).
- Build with your own tools and data. Public or self-prepared sample data is allowed, and you must explain how you got it. Kaya mentors hold office hours during Round 1 (schedule shown as the placeholder "[schedule]" on /resources).

**Divisions and eligibility** (/rules and the overview)
- Open to students from IITs and colleges across India, and to working professionals. Devpost also says only specific countries and territories are included.
- Two divisions: Students and Professionals. Same tracks and challenges, same criteria, ranked separately, $1,500 each.
- Division depends on team composition, not on the challenge. A mixed team of students and professionals enters Professionals.
- Teams of 2 to 4. Solo entries are not accepted. Each person can be on only one team. One entry per team, in one challenge.
- Members of Edition 1's top-10 finalist teams cannot enter. They act as Round 1 judges and organizers.
- Participants must be above the legal age of majority in their country of residence.

**How the three tracks fit together** (overview)
- Track 01, AGI (breadth): one general agent that can take any job and carry it through to the end.
- Track 02, Contextual Intelligence (awareness): knowing what is happening on the physical site.
- Track 03, Vertical Agents (depth): specialists that Amber calls on.

### Track 01: Amber General Intelligence (AGI), full brief

Quoted from the Devpost overview, in condensed form with wording kept close.

Framing: work on a construction or data center project is a long chain of tasks over weeks or months, across many people, documents and systems, with constant change. "Amber General Intelligence runs this long-horizon work." It keeps the whole job in view and calls on vertical agents, specialists that are world class at one job, only when a step needs them.

**Your challenge:** build **Amber Computer**, "a general-purpose agent for construction. Think Devin, but for construction."
- You give it a job in plain English, as you would hand it to a colleague.
- It plans the steps, pulls context from any source, uses whatever tools the job needs, and carries the work to the end, over many steps and many days.
- It is not built for one task. The same agent should take on jobs it was never built for.
- You can build your own vertical agents, use mock ones, or model them on the Track 03 specialists.

**Directions to explore** (each is a question in the brief)
1. Handling the unexpected job: taking on a kind of job it was never built for.
2. Finding the right context: gathering what matters from scattered, messy sources, and noticing what is missing.
3. Planning and adapting: planning work that takes weeks, and adjusting as things change.
4. Working with specialists: knowing which expertise a step needs, and what to do when specialists are wrong or disagree.
5. Staying with the job: tracking over days, recovering from failures, and picking up after a restart without repeating itself.
6. Knowing when to ask: deciding what to do alone and what needs a person's sign-off.

**What they are looking for:** an agent that handles more than one kind of job, is grounded in real construction work, has good judgment, and leaves a clear trail a project manager can follow.

**Extra rules for Track 01** (the agent takes actions, not just answers)
- Asks a human before anything that cannot be undone.
- Logs every action it takes and every specialist it calls.
- Keeps its own record of where each job stands, so it can pick up again after a restart.

**Challenge 1.1: Amber Computer, any job, end to end**
- Context: most project work is a chain of small actions across email, documents, spreadsheets and project software.
- Input: a plain-English job, plus access to the project's mailbox, files, schedule and tools. Example job: "Chase every submittal more than a week late, update the log as vendors reply, and tell me which ones put the schedule at risk".
- Output: the job done, meaning emails sent (with approval where needed), records updated, and a short report back, plus a log of every step.
- Good looks like: you can hand it a new kind of job without rebuilding it. It works out the steps itself, asks before anything irreversible, and shows where every decision came from.

**Challenge 1.2: The conductor, orchestrating specialist agents**
- Context: some jobs are too big for one agent. The example is a switchgear package, which needs four kinds of expertise: finding vendors, comparing bids, checking the submittal against the spec, and watching the delivery. Amber breaks the work down, hands each piece to a specialist, checks what comes back, and combines it.
- Input: a big goal, e.g. "Get the 480 V switchgear package for Project Alpha ordered by 2027-03-15 within budget X", plus a set of specialist agents it can call (your own, mock, or Track 03 style), each described by what it takes in and returns.
- Output: the plan, which specialist handled each step, how outputs were checked and combined, and the final result.
- Good looks like: the right work goes to the right specialist, disagreements between specialists are caught rather than passed on, and a person can follow how the result was reached.

**Challenge 1.3: Work that takes days, not minutes**
- Context: real jobs do not finish in one sitting. A vendor replies days later, an approver is on leave, a price changes after the quote, a tool fails halfway. Amber has to hold a job open for weeks, wait, notice changes, and resume.
- Input: a multi-step job and a stream of events over simulated days: late replies, slipping dates, missing documents, failing tool calls, and the agent being stopped and restarted.
- Output: the updated plan and the actions taken at each point, plus the agent's saved state.
- Good looks like: it recovers from setbacks where it can, never repeats an action (two emails to the same vendor, two orders), resumes correctly after a restart, and leaves a trail a PM can follow.

Closing line of the track: "What would it look like if Amber could take any job a project engineer does, and just do it?"

**Required MCP contract for Track 01**
- Not publicly listed as a formal schema or spec. The only MCP wording is in the cross-track rule below ("run as an MCP server, so Amber can connect to it directly"), and a separate line in Track 03 ("for example as an MCP server or an API").
- Track 01 does not state its own tool names, JSON schemas, or confidence/handoff formats. [Not publicly listed]

### Track 02: Contextual Intelligence (summary only)
- Open problem statement, with no fixed problem. The team finds a job-site moment where people make calls without context and solves it. Hardware plus software: join what the site shows with what the systems know. It is the successor to Edition 1's Physical AI track.
- A phone camera is enough. Teams build sample project data themselves.
- Extra rules: no tracking or recording of real people; show where every answer came from; flag unmatched items rather than guessing.

### Track 03: Vertical Agents, Amber sub-agents (summary only)
- Build a suite of specialist agents. Open to everyone.
- Suggested specialists: bid leveling, schedule and delivery risk, spec and submittal compliance, product discovery, lead time prediction, vendor and subcontractor discovery, vendor pre-qualification, and a "private deployment" option. The last means running offline with local open-weight models, one-command deploy, and no hardware or credits from Kaya.
- Every specialist must be callable by another agent (for example as an MCP server or API) and work standalone. It must take structured input and return structured output, show sources, give a confidence score, and hand off to a human when unsure. It must never invent vendors, products or model numbers, contain no built-in answers, and ship a README with setup. It must also state models, rough cost and response time per run, and use shared data formats across the suite.
- Track 01 may use Track 03 style agents or mocks as the specialists it calls.

## 2. Timeline and prizes

Source: https://kaya-ai-grand-challenge.devpost.com/rules and https://kaya-ai-grand-challenge.devpost.com/details/dates

**Note a discrepancy.** /rules lists November 9 as when registration and Round 1 start and the problem statements are released. The Devpost schedule page gives the submission period as Nov 30, 6:00am IST to Dec 6, 11:45pm IST. The overview says "Submissions open soon" and "Nov 30 – Dec 6, 2026". The /resources page says Round 1 is a "Build, 30 days" round. Nov 9 to Dec 6 is about 28 days. [Inferred] Problems are public from Nov 9; Devpost submission opens Nov 30.

| Date | Event | Source |
|---|---|---|
| Nov 9, 2026 | Registrations open, Round 1 starts, problem statements released | /rules |
| Nov 30, 2026, 6:00am IST | Devpost submissions period begins | /details/dates |
| Sun Dec 6, 2026, 11:45pm IST | Submissions end (Round 1 build closes) | /details/dates, /rules |
| Dec 12, 2026 | Top 10 teams announced. Round 2 (Finals) starts | /rules |
| Dec 17, 2026, 9:00am IST | Winners announced on the schedule page. Live finale in Mumbai, top 10 demo live | /details/dates, /rules |
| Dec 18, 2026 | Winners go to The Chainsmokers concert in Mumbai | /rules |

- Judging period begin/end fields on the schedule page were blank in the fetched text. [Not publicly listed]

**Prizes** (overview and /rules)
- $3,000 total in cash.
- Students Division winner: $1,500 cash, plus The Chainsmokers live in Mumbai on Dec 18, 2026.
- Professionals Division winner: $1,500 cash, plus the same concert.
- Finalists (top 10): round-trip travel to Mumbai and hotels covered, an after-party, and the chance to present to Kaya's CEO and leadership.
- Winners and top teams get a chance to interview for internships and full-time roles at Kaya AI (Kaya is "building its product teams in India").
- Only 1 winner per division is listed. No runner-up prizes are listed.
- Round 2 details are shared with the top 10 only. Prizes per track are not listed.
- IP terms: "will be shared before launch". [Not publicly listed] at fetch time.

## 3. Required deliverables

Source: Devpost overview ("What to Submit (end of Round 1, by Sunday, December 6, 2026)") and /rules.

1. Your track and challenge (for Track 02, the problem your team chose), and your division (Student or Professional).
2. Code repository link, with a README explaining setup and how to run the agent.
3. Demo video of up to 5 minutes showing the agent solving a realistic example from start to finish.
4. Pitch deck of 8 to 10 slides.
5. Names and affiliations (college or company) of all team members.

Related requirements (/rules and overview)
- "Round 1 submissions without a working repo and a demo video will be considered ineligible."
- Must name all AI models used and report cost per run, plus rough response time per run.
- All work must be original and created during the hackathon period. Public data must be cited. No confidential client data. Any AI model, framework or language is allowed.
- A fabricated source, vendor, product or model number is "heavily penalized".
- Every entry, every track, must (from the overview "What Every Entry Must Do"):
  - return structured output (e.g. JSON);
  - be callable by another agent and run as an MCP server so Amber can connect to it directly;
  - show sources for every answer (document, page, row, photo, recording or website);
  - give a confidence score with each answer and hand off to a human when unsure;
  - never make things up;
  - be easy to run, with a README and simple setup;
  - name the models used, with rough cost and response time per run.
- Slide content requirements beyond "8 to 10 slides": [Not publicly listed].
- Hosting, or test access for judges: not stated as a requirement. The Resources page says the Kaya team and Edition 1 winners "try each agent on realistic examples". [Inferred] Judges will run your repo, so a one-command setup plus sample data matters. [Not publicly listed] for any hosted-endpoint requirement.

## 4. Judging criteria and weights

Source: https://kaya-ai-grand-challenge.devpost.com/resources ("A Note on Judging"). The overview lists the same four criteria without weights.

| Criterion | Weight | What judges look for |
|---|---|---|
| Accuracy | 40% | Does it get the job right on realistic examples? |
| Customer value | 30% | Would a procurement manager or superintendent use it tomorrow, as a product? |
| Trustworthiness | 20% | Sources cited, sensible confidence scores, nothing made up |
| Build quality | 10% | Easy to run, cost and speed per run, code quality |

- Round 1 (Build, 30 days): the Kaya team plus Edition 1's winning teams "try each agent on realistic examples". The top 10 go to Round 2.
- Round 2 (Finals, Dec 17, Mumbai): live demo before Kaya's CEO (Ojonimi Bako) and a panel of judges, to be announced. The same criteria apply, "with extra weight on how much the agent improved during Round 2". The exact extra weight is [Not publicly listed].
- Devpost judges field lists only "Kaya AI Team".

## 5. Everything public about Amber and Kaya

**Company** (https://usekaya.ai/ and linked pages)
- Positioning (homepage): "Supply Chain and Procurement for Mission Critical Infrastructure". It helps owners, general contractors and suppliers plan, buy and track long-lead equipment for data centers and infrastructure.
- Industries: data center, healthcare, airport, commercial, utilities.
- Products: Amber (AI assistant for construction teams), Atlas (data center build guide), OFCI (owner-furnished workflows), Supply Chain, Last Mile Delivery (early-access signup), Voice Agent (AI calling assistant).
- Recognition: BuiltWorlds AI Top 50, 2026 (homepage banner).
- Customers named: Suffolk Construction and Turner Construction. The data center page (https://usekaya.ai/industries/datacenter) says Suffolk scaled from a pilot to more than 10 active projects. It says Turner cut manual delivery follow-ups by over 50% and flags delivery risks 2-4 weeks earlier. These are vendor claims.
- Team page (https://usekaya.ai/about-us/members): founding team named as Ojonimi Bako, Nick Selz and Mukesh Jain. Claims "2 PHDs, 4 Masters degrees" of AI talent. A global team (NY, SF, Mexico, Tokyo and others).
- Press (search results, unfetched): launched with $5.3M pre-seed (ENR, PR Newswire, Pulse 2.0). Search-summary details: led by 53 Stations, Suffolk Technologies and Soma Capital. Ojonimi Bako is listed as co-founder and CEO. One summary says Mukesh Jain leads Amber development. These come from a search summary and should be checked. Another summary mentions an AI assistant called "Jarvis". [Unverified]
- News headlines on https://usekaya.ai/news/recent-news: Ojonimi Bako on data center procurement; Uptime Now; ENR Midwest construction tech; Columbus Startup to Watch 2026; "supply chains still running like it's 1999"; Silicon Valley talk that unveiled a last-mile delivery app, "live in the App Store".

**What Amber does** (https://usekaya.ai/ and /products/amber, /products/supply-chain, /products/last-mile)
- It is positioned as "the AI layer that executes work across your entire supply chain" (homepage, paraphrased). It is a "thinking partner across every lane of your project".
- Listed capabilities on the Amber page: plain-language conversation; anticipatory coordination (reads signals and resolves issues early); full project context from first submittal to last delivery; "invisible integration" (works where the team already works, with no app switching); continuous learning (learns vendors and preferences); multi-lane intelligence across procurement, supply chain, last mile and delivery.
- Homepage feature list: automated last-mile delivery scheduling, conflicts and follow-ups; timelines that update as submittals, bids and deliveries move; RFP drafting from specs and past awards; automated bid leveling on cost, scope, schedule and risk; smart inbox sorting RFIs and vendor replies by urgency; linking submittals to the P&D log.
- Supply Chain page: Amber "takes action" (flags risks, creates follow-ups), is "always running" (monitors vendors, deliveries and timelines, so people handle exceptions), and handles dependency complexity. The demo shows Amber calling a supplier ("Amber Receptionist") and compares options on cost and lead time. It also shows a delivery card with a drop-off location, time window and site-readiness status.
- Last Mile page: described as an "AI Control Layer" for jobsite execution. Project teams define rules, approvals and exceptions. The product includes an executive voice summary, a project phone number, delivery confirmations, a delivery calendar, and alerts.

**Integrations and architecture** (https://usekaya.ai/products/ofci, the "Control Tower" page)
- Three-layer platform:
  1. Foundation layer: routes across OpenAI, Anthropic, Grok, Cohere and others, with no vendor lock-in.
  2. Embeddings and integrations layer: connects to Procore, Autodesk ACC, Trimble, SAP and PeopleSoft, plus structured and unstructured project data.
  3. Experience layer: mobile, desktop, web app and "AI glasses".
- Control Tower is said to connect six functions: procurement, supplier performance, global logistics, last-mile delivery and others. The page text loaded only partly, so the exact six are not confirmed. OFCI is described as a six-phase lifecycle.
- Email is implied (the smart inbox and email follow-ups), but no email provider is named. ERP names are SAP and PeopleSoft only, as listed above.

**How Amber talks to third-party agents / MCP / API**
- The hackathon says an entry must be "run as an MCP server, so Amber can connect to it directly" (Devpost overview). That is the only public statement that Amber consumes MCP servers.
- No public MCP contract, tool schema, JSON schema, API reference, SDK or docs site was found on usekaya.ai (/mcp and /amber returned 404). [Not publicly listed]
- Amber's internal orchestration protocol, delegation format, confidence thresholds and handoff format: [Not publicly listed].
- Data center procurement specifics (long-lead equipment): the data center page names switchgear, generators, transformers and cooling equipment as tracked. The hackathon examples also use 480 V switchgear, submittals, bid leveling and delivery windows.

## 6. Hints about what judges value

Source: Devpost overview and /resources unless noted.
- Stated directly: "An agent that says 'not sure, check with a human' scores better" than one giving a confident wrong answer (/resources).
- Accuracy carries 40%, so correctness on unseen realistic examples outweighs polish. Judges try the agent on realistic examples they choose, not only your demo. [Inferred] Avoid hard-coded answers.
- Invented vendors, products, model numbers or sources are "heavily penalized". Sources must be cited for every answer.
- "Go Deeper Than an API Call": winning teams will not just wrap a chatbot around a prompt. Valued techniques: long-running plans and memory (recover from failures, resume after restart), real tool use with every step logged, multimodal understanding, document understanding beyond OCR, forecasting as ranges, and linking records across systems. A tip says to read recent research and open-source models.
- For Track 01, the grading emphasis is: acts as a generalist across more than one kind of job, grounded in real construction work, asks before irreversible actions, and leaves a PM-followable trail. It must not repeat actions after a restart, and must catch disagreement between specialists.
- Round 2 gives extra weight to how much the agent improved during Round 2.
- Inspiration questions on /resources include: a job it has never seen and "know exactly when to stop and ask"; splitting a big job across specialists and catching disagreement; keeping a plan on track as dates slip and tool calls fail; and comparing eight bids with different scopes, citing every number.
- Organizer contact and channels: email on Devpost (obfuscated in the HTML), Discord https://discord.gg/q9xtXfKS.
- Third-party example: the public repo https://github.com/madhavzanwar/sitemind is a Students-division Track 01 entry (challenge 1.3, also 1.2). It uses LangGraph with SqliteSaver, an MCP server, and local Ollama. It shows how some entrants interpret the brief. It is not an official reference.

## Open questions / not public

- Any formal MCP contract or tool schema for Track 01 or Amber. Not published; only "run as an MCP server".
- The exact meaning of the "30 days" Round 1 versus a Nov 30 Devpost submission start (Nov 9 problem release vs Nov 30 window).
- The IP terms ("shared before launch"), which were not in the fetched text.
- Round 2 details, finale judges panel, and the exact extra weight on "improvement during Round 2".
- Slide-deck content requirements; hosting/test access for judges; any cost or latency thresholds. Only "report cost and response time per run" is stated.
- Mentor office-hours schedule (shown as a placeholder).
- The sample datasets, mock specialists, or test event streams that judges will use for 1.1-1.3. Not provided publicly.
- Amber's real integrations beyond Procore, Autodesk ACC, Trimble, SAP, PeopleSoft; email provider; whether the "Jarvis" name in a search summary is real.
- Founder bios and the roles of Nick Selz and Mukesh Jain (only the name list was fetched). LinkedIn/X posts and YC coverage were not found or fetched.
- Whether Edition 1 criteria or winners are public (not checked).
