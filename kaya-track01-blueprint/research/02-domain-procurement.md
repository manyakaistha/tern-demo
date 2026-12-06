# 02 - Domain Research: Procurement of 480V LV Main Switchgear (Data Center)

Date: 2026-11-24. Method: web search/fetch only, plus the author's general industry knowledge where marked **[Inferred]**. Source IDs [S#] are in the Sources table at the end. Anything not cited and not marked [Inferred] was not found. Vendor blogs and market-research pages are marketing-grade and are flagged as such.

**Research limits (read first):**
- No public source gave a clean, dated, independent lead time for **LV** switchgear specifically. Most hard numbers are MV switchgear, transformers, or generators.
- No public price list for 4000A/5000A 480V lineups was found. The only figure is from one generic guide (see 2.4).
- Not verified at all: Viewpoint Vista / CMiC / MS Project APIs, BABA applicability text, NEC 240.87 / IEEE C37.20.7 text, FWT contract terms. These are marked [Inferred] or "not verified".

---

## 1. End-to-end procurement workflow (long-lead electrical equipment)

Public sources describe the *pieces* (submittal review periods, procurement practice); the full sequence below is a synthesis. **[Inferred]** unless a source is tagged.

| # | Stage | What happens | Key artifacts | Who owns / signs |
|---|---|---|---|---|
| 0 | Procurement (long-lead) log | GC/CM keeps a log of every long-lead item: spec section, tag(s), required-on-site (ROS/RAS) date, submittal due, release-for-manufacture date, vendor, PO status, ship date. Source: [S17] recommends reserving factory slots, commissioning labor, and long-lead equipment early; [S18] says to lock technical decisions in split releases and write PO exhibits enforcing slot/submittal turnaround/FAT. | Procurement log (Excel/Procore/P6-linked) | GC/CM procurement manager |
| 1 | Prequalified vendor list (PVL) | Spec names acceptable manufacturers (e.g., Eaton, Siemens, Schneider/Square D, ABB, Vertiv in the sources). Owner/hyperscaler often has a standard-vendor list and framework agreements. | Spec 2.1 "Manufacturers"; owner approved-vendor list | Owner / owner rep; EOR |
| 2 | RFQ/RFP package | Spec section(s), one-line diagram, switchgear elevation/plan, equipment schedule, short-circuit/coordination study basis, delivery/ROS date, FOB basis, bid form with alternates, submittal and FWT requirements, warranty, spare parts, T&Cs/PO terms. Public RFP examples ask for freight as a separate line and for validity/payment-terms fields [S12, S13]. | RFQ letter, bid form, spec, drawings | Electrical sub or GC procurement; EOR supplies technical |
| 3 | Bid period + pre-bid RFIs + addenda | Vendors ask clarifications; answers issued as addenda to all bidders. Vendors usually bid through local rep/distributor. | RFI log, addenda | GC/ESub; EOR answers technical RFIs |
| 4 | Bid leveling | Normalize quotes: scope, freight, rigging, startup, FWT, warranty, spares, exclusions, lead time basis, validity, escalation (see sec. 4). | Leveling spreadsheet, scope sheet | Procurement manager + electrical estimator/PM; EOR/owner rep review technical equivalence |
| 5 | Award recommendation | Written recommendation with low-compliant bid, risk notes, lead time. Owner rep approval for owner-directed vendors. | Award memo | GC/CM -> owner rep sign-off |
| 6 | PO / subcontract | PO (supply-only) or subcontract (supply+install) issued; incorporates quote clarifications, spec, payment schedule, milestones, LDs if negotiated. Deposit/slot reservation if needed. | PO / subcontract, SOV | Signed by GC/ESub authorized signatory and vendor. **[Inferred]** |
| 7 | Submittals | Vendor produces shop drawings (one-lines, elevations, section views, bus detail, wiring diagrams), product data, breaker/trip data, seismic certification, test plan. VA spec: shop drawings submitted with or after the coordination study; approval required **prior to fabrication** of ratings, breaker sizes, interrupting ratings, one-line with bus material etc. [S3]. | Submittal packages (Procore/ACC) | Vendor -> ESub/GC -> EOR (and owner rep) |
| 8 | Review cycle | Action codes seen in specs: "AN - approved as noted", "RR - disapproved, revise and resubmit" [S6 search result for UFGS-style spec]. Review periods vary by contract: 10 working days shop drawings at LANL, 10 business days initial + 10 per resubmittal at UNT system, 15 days resubmittals at DASNY, 21 days where sequential consultant review applies at Northwestern [S14]. Practitioner article warns planning 14 days is a "scheduling fiction" and RR can arrive late [S14]. | Stamped submittals | EOR (and consultants); owner rep |
| 9 | Release for manufacturing | After "approved" / "approved as noted" (often some owners require "no exceptions" or a release letter), vendor enters production slot. **Lead time clocks typically start here** ("ARO approved submittals") **[Inferred]**. | Release letter / PO release | GC/ESub (commercial); EOR approval is the gate |
| 10 | Factory witness test (FWT/FAT) | Owner/EOR/commissioning agent witness production/design tests per spec. VA spec: factory tests required, per IEEE C37.20.1 and NEMA C37.51, include design, production and conformance tests, breaker sizes verified against drawings and coordination study, phasing checks for double-ended gear [S3]. UFGS: Government reserves right to witness tests [S4]. | FWT procedure, test report, punch list | Vendor runs; owner rep/CxA/EOR witness and sign test report |
| 11 | Ship / rig / set | Shipped in shipping splits (sections); delivered per FOB term; rigging/offload by ESub or rigger; set on housekeeping pad; anchor per seismic. | BOL, delivery tickets, rigging plan | ESub / rigger; GC site super |
| 12 | Startup / commissioning | Vendor field service (torque, megger, breaker testing, trip-unit settings per coordination study), then Cx Levels 3-5 (IST). | Startup reports, NETA acceptance test reports | Vendor field service / NETA tester; CxA; owner rep sign-off |

**Actors:** GC/CM procurement manager; MEP Engineer of Record (EOR) approves submittals, answers RFIs, writes spec; owner rep (and commissioning agent) approves vendor/FWT; electrical subcontractor (ESub) often buys and installs; OEM sells through local rep/distributor channel (distributor vs OEM direct matters for lead time, warranty, and who holds the production slot) **[Inferred]**.

**Who signs what [Inferred]:** EOR stamps submittals; owner rep signs award/PO approvals and FWT acceptance; GC signs PO/subcontract; vendor signs quote/clarifications; CxA/owner sign Cx completion.

---

## 2. Lead times and pricing, 2024-2026

### 2.1 Lead-time table (with source quality)

| Equipment | Reported lead time | Source / quality | Notes |
|---|---|---|---|
| LV switchgear (generic) | **No independent weeks figure found.** GEP (Jan 2025) says LV lead times "increased significantly" but gives no number [S9]. | GEP blog (procurement consultancy) | Gap. Do not invent. |
| MV/LV switchgear, transformers (combined average) | "average over 60 weeks" | ECM whitepaper (sponsored) [S7] | Combines categories; low quality |
| Switchgear (generic, "standard") | roughly 20-44 weeks (2026 guide); one survey avg 44 weeks; data-center class 52-84+ weeks "per contractor quotes" | Secondary aggregator summary of ecommercefastlane & others [S8]; underlying data not verified | Low-moderate quality |
| LV via Schneider FlexSeT (switchboard, <=2000A class) | Vendor-marketed 12-16 weeks vs 52 weeks standard quoted for some Schneider gear | Schneider blog [S10], Border States page [S11]; marketing | Clock start (approved submittals vs PO) not stated. Note FlexSeT is a UL 891 switchboard, not 1558 switchgear |
| MV switchgear 15kV | 52-80 weeks (2026, baseline ~24 pre-pandemic) | IndustrialSage citing Terrapin Construction Group procurement data, June 2026 [S5] | Best-attributed MV figure |
| MV switchgear 38kV | 78-104 weeks | Same [S5] | |
| MV switchgear (other) | up to ~80 weeks (N. America); transformers ~50 weeks | McKinsey [S16] | |
| MV switchgear (earlier) | 26-32 weeks (vs 12-16 pre-COVID) | GEP, Jan 2025 [S9] | Older, shows trend |
| Switchgear (data-center class) | 45-80 weeks | SCMR [S17] | |
| Distribution transformers | ~30 weeks in Q2 2025 (vs 100+ week peak 2023) | Wood Mackenzie via secondary report [S2] | |
| Pad-mount transformers 0-5 MVA | 40-65 weeks (2026) | IndustrialSage table, table source not named [S5] | |
| Substation transformers 5-50 MVA | 75-110 weeks (2026) | Same [S5] | |
| Power transformers | ~128 weeks avg (Q2 2025, down ~10 wks); GSUs ~144 weeks | Wood Mackenzie Q2 2025 [S2] | |
| Transformer supply deficit (2025) | 30% power / 10% distribution; imports ~80% / ~50% of supply | Wood Mackenzie [S2] | |
| Diesel gensets 25-400 kW | 12-26 weeks | Global PWR distributor [S19] | |
| Diesel gensets 1,250-3,250 kW | 52-70 weeks | Global PWR [S19] | |
| Diesel gensets >3,000 kW | 90-110 weeks (baseline ~20) | IndustrialSage [S5] | |
| Diesel gensets (data center) | 72-104 weeks; "50-80 weeks mid-MW" | Market reports via search summary [S19] | Low quality; OEM claims (Generac) differ: open sets <30-35 weeks, packaged <50 weeks (company claim) |
| UPS 500-1,500 kVA | 30-48 weeks | IndustrialSage [S5] | |

**Phrasing to expect in quotes [Inferred, standard industry phrasing]:** "XX-YY weeks ARO (after receipt of order) / after release for manufacturing / after approved submittals." Always capture *which clock* because it is the most common source of apples-to-oranges comparison. [S10] shows Schneider's own marketing quoting 12-16 weeks vs 52, without stating clock start.

### 2.2 Interpretation for the agent
- LV main switchgear (UL 1558, 4000-5000A) sits between "standard" and "data-center class". A defensible planning prior is **[Inferred]** a wide band (roughly 30-80 weeks) that must be replaced by a written vendor quote; the sources above do not support a tighter number.
- Submittal approval (often 4-10+ weeks cumulative with resubmittals, per review periods in [S14]) is *added* before the manufacturing clock if quotes say "ARO approved submittals".

### 2.3 Tariff and metals context
- Copper added to Section 232 at 50% on copper content of semi-finished and derivative products from Aug 1, 2025 [S20]. An April 2026 modification reportedly set 15% through 2027 for certain metal-intensive industrial/grid equipment, with reversion on Jan 1 2028; switchgear classification not confirmed [S20]. Copper prices hit record highs on stockpiling [S20]. IEC trade group notes switchgear enclosures, transformers contain covered metals and fixed-price bidders face uncertainty between bid and procurement [S20]. Verify against CBP/Federal Register before contract language.

### 2.4 Price
- **No public price list found.** One generic LV guide (via search summary) gives large 3000-5000A systems roughly $100k-$250k+ new, 25-40% premium for advanced protection/monitoring, 15-30% for custom configs, used 40-70% of new [S21]. That implies roughly $33-50/A (arithmetic is mine, not the source's) and looks low for data-center lineups with multiple mains, tie breakers, ERMS, and seismic. Treat as unreliable; use vendor quotes or RSMeans.
- A 480V analysis says breakers above 4000A at 480V get expensive/limited availability; standard gear tops out ~5000A, 6000A is custom engineering [S21].
- Transformers: GSU prices up 77% since 2019 per IndustrialSage's earlier reporting (ambiguous scope) [S5].

---

## 3. Spec content: MasterFormat sections and key parameters

### 3.1 Which section number is correct?
- **26 23 00 = Low-Voltage Switchgear** (UL 1558 / ANSI C37.20.1 metal-enclosed LV power circuit breaker switchgear). Confirmed by VA master spec "SECTION 26 23 00 LOW-VOLTAGE SWITCHGEAR" [S3], UFGS-26 23 00 (02/24) "LOW-VOLTAGE SWITCHGEAR" [S4], Metrolinx 26 23 00 [S1].
- **26 24 13 = Switchboards** (UL 891). Confirmed: University of Houston "26 24 13 Low Voltage Switchboards" [S1]; Wisconsin DFD 26 24 13 says not for ANSI-type draw-out switchgear [S1]; Northwestern "NU 26 2413 Switchboards" [S1]; CPS 262413 Switchboards [S1]. VA's title for 26 24 13 is "Distribution Switchboards" [S3].
- VA note: 26 23 00 "is not for general use. Use Section 26 24 13 ... for most applications"; use 26 23 00 for main service entrance equipment where justified [S3]. UFGS cross-references 26 24 13 SWITCHBOARDS for service-entrance equipment [S4].
- Historical/legacy: UFGS notes the combined section was split into 26 23 00 and 26 24 13 [S1/S4]. Naming chaos: University of Houston also hosts a file named "26 2414 low voltage switchgear" (2020) [S1], so some owners use non-standard numbers. Panelboards are 26 24 16 **[Inferred]**; LV distribution in secondary unit substations is 26 11 16 [S3]; busways 26 25 11 [S3]; seismic 26 05 48 [S4].
- **Gotcha:** a data center "main switchgear" line item may legally be spec'd under 26 24 13 (UL 891 switchboard) or 26 23 00 (UL 1558). The agent must read the product requirement (standard + breaker type), not just the section number.

### 3.2 UL 1558 vs UL 891 (what differs)
From [S22] (search summary; sources conflicted in places, treat standards as authority):
- UL 1558 switchgear: short-time ratings (30 cycle, optionally 60), draw-out individually compartmented power circuit breakers (UL 1066 / ANSI C37.13), insulated bus per sources, heavier build.
- UL 891 switchboards: no short-time rating requirement, typically UL 489 MCCB/ICCB feeders (with UL 1066 mains possible), smaller clearances, lower cost, faster lead time (FlexSeT example [S10]).
- Sources disagreed on which standard "requires" draw-out; consensus industry framing is UL 1558 = drawout, compartmentalized.

### 3.3 Key compliance parameters (what to extract from a spec)
Grounded in VA 26 23 00 [S3] and UFGS 26 23 00 [S4] unless noted; items marked [Inferred] are industry-typical.

| Parameter | Typical spec language / values | Notes |
|---|---|---|
| Standard | UL 1558 + ANSI/IEEE C37.20.1; breakers ANSI C37.13 / UL 1066; test per C37.20.1 & NEMA C37.51 [S3] | |
| Short-circuit rating | VA: "not less than 100//150//200 kA" selectable; UFGS example references breakers suitable for 200 kA [S3, S4]. 65 kA vs 100 kA is common at 480V data-center level [Inferred] | Must match study; "fully rated" vs series rated |
| Bus | VA: copper phase, neutral and ground bus [S3]. UFGS: copper with silver-plated contact surfaces **or** aluminum [S4] | Spec will state bus material and plating; tin/silver variants are deviations |
| Bus rating / bracing | Per drawings (4000A, 5000A); bracing to short-time rating | Main breaker frame 4000A at 480V; >4000A is custom [S21] |
| Enclosure | Indoor Type 1 / walk-in outdoor options; Type 1 front-accessible vs Type 2 front/side/rear [S3]; NEMA 1 vs 3R per drawings | |
| Breakers | 3-pole, 600V, 60 Hz, drawout with racking mechanism, solid-state trip, adjustable LT/ST (LSIG per drawings [Inferred]) [S3] | |
| Arc flash | UFGS has "Arc Resistance Enclosure" clause [S4] (IEEE C37.20.7). ERMS/maintenance mode (NEC 240.87) **[Inferred, not verified in this research]** | |
| Metering | Metering compartment per utility/drawings [S3]; networkable meters/communications [S4] | |
| Seismic | Seismic qualified and certified by 3rd-party shake-table testing per ICC-ES AC156 / IBC, importance factor 1.5; OSHPD/HCAI special seismic certification where applicable [S4]; VA: tested to IBC [S3] | |
| Factory tests | Design, production, conformance tests; breakers in connected position; witness right reserved [S3, S4] | |
| Submittals | Ratings, breaker sizes, interrupting ratings, safety features, nameplates, one-line with bus detail, wiring diagrams, dimensioned views; with/after coordination study [S3] | |
| Maintenance/spares | O&M manuals, spare parts list, tools list [S3]; UFGS has Spare Parts and Warranty sections [S4] | |
| Control power | Battery/charger (Ni-Cd in VA) [S3] | |
| Buy American / BABA | Not verified in this research. **[Inferred]** BABA (federal funding) generally does not apply to private hyperscale unless federal funds; check the contract. | Open item |

### 3.4 Deviation classification (critical vs minor) **[Inferred, engineering judgment]**
**Critical (reject or require EOR re-approval):**
1. Standard downgrade (UL 891 offered where UL 1558 specified, or ICCB/MCCB where drawout power breakers specified).
2. Interrupting/short-circuit or short-time withstand below spec or below study.
3. Main bus ampacity/bracing below spec; copper -> aluminum.
4. Missing/incorrect seismic certification (AC156/IBC/HCAI) for site seismic category.
5. Non-LSIG trip units / missing ground fault where required; no ERMS/maintenance mode where required by study.
6. Not arc-resistant/enclosure type different (e.g., Type 1 vs 3R; Type 1 vs Type 2 accessibility) when specified.
7. Different dimensions that break the electrical room layout / clearances.
8. Lead time that misses ROS date, or lead time conditional on unlimited submittal approval.
9. No FWT or witness not allowed.
10. Manufacturer not on approved list.

**Minor (usually accept with clarification):** paint color/finish, nameplate wording, door handle style, metering brand if functionally equal, cable entry location adjustments within same enclosure, spare-parts quantity differences, accessory (lifting device/test cabinet) packaging, documentation format.

**Judgment-call:** silver vs tin plating (usually acceptable if equal rated), extended warranty length, networking protocol (Modbus vs BACnet vs Ethernet/IP) if BMS/EPMS integration depends on it.

---

## 4. Bid-leveling pitfalls and buried exclusions

Evidence base: public bid documents and an Arizona RFP guide [S12]: freight terms (FOB factory, origin, delivered, CIF) are core pricing questions; equipment over ~5,000 lb needs a crane (rigging/offload); one public bill-of-materials excludes "field installation, start-up, testing, training, power study, arc flash study, or seismic calculations" unless separate line items [S12]; public bid forms ask for freight as a separate line and quote validity/payment terms [S12, S13]. Remaining items are **[Inferred]** industry knowledge.

### Top 10 exclusions to check (ranked)
1. **Freight terms**: FOB factory vs FOB jobsite (inside delivery), who carries transit damage/insurance.
2. **Rigging/offloading/setting** in place on pad; shipping-split reassembly and field splice/bus joining.
3. **Startup / field services**: vendor field service, torque/megger, breaker testing, trip-unit programming, number of site visits.
4. **Seismic anchoring and certification** (calcs, anchor hardware, third-party cert, HCAI).
5. **FWT travel and costs** (number of witnesses, travel, test duration).
6. **Lead-time basis** (ARO vs after submittals; "subject to confirmation at order").
7. **Price validity and escalation** (30-day validity; metals/copper surcharge, tariff pass-through).
8. **Payment terms/deposits/cancellation** (down payment, progress milestones, cancellation fees).
9. **Studies**: short-circuit/coordination/arc-flash study, setting of trip units (often excluded or by others).
10. **Warranty and spares**: standard 12-18 months from shipment vs startup; extended warranty and recommended spare parts excluded.

Also: LDs excluded or capped; "per plans and specs" vs listed clarifications that override; alternates priced as base; testing (NETA) by others; training; O&M format; permitting/labeling (UL field evaluation); battery/charger; remote operation; temporary heating/storage; sales tax.

### Best-practice leveling spreadsheet (structure) **[Inferred]**
- Row groups: base equipment; each spec requirement (compliance Y/N/deviation); delivery basis; rigging; startup; FWT; seismic; studies; warranty; spares; freight; tax; escalation; alternates.
- Columns per bidder: price, clarifications, normalized adder (what it would cost to bring to full scope), lead time with clock basis, validity date, payment terms, risk score.
- Output: normalized total + "scope confidence" and a list of open clarifications sent back to bidders.
- Guidance from RFP practice: group BOM by equipment family; avoid 48-hour rush quotes on large packages [S12].

---

## 5. Entity naming chaos
**[Inferred, supported partly by spec samples]**
- **Tags** on one-lines/schedules: SWGR-1A, MSB-1, MDP-A, "LV-SWGR-2B", "SWBD-1", "UNIT SUB 3". The same physical lineup may be "MDP" on the one-line, "Switchgear A" in the spec narrative, and "Item 12" on the equipment schedule.
- **Spec section number** varies by owner/era (26 23 00 vs 26 24 13 vs 26 24 14; see 3.1).
- **Quote line items**: vendor "Item 1 - Main Switchgear Lineup, 4000A, ±" with vendor part numbers/catalog numbers ("Power-Zone 4", "Masterclad" type names); ERP item codes (SAP material number, NetSuite item internal ID) do not match tags.
- **Procurement log** keys on a procurement item / spec section + tag set; the PO line often covers multiple tags (e.g., a double-ended main-tie-main lineup = SWGR-1A + 1B).
- **Agent design implication:** maintain an entity graph linking: tag(s) <-> spec section <-> drawing sheet <-> equipment schedule row <-> quote line <-> PO line <-> submittal number <-> P6 activity ID, with fuzzy matching and human confirmation on ambiguous merges.

---

## 6. Schedule risk and mitigations (long-lead items)
Evidence: Archdesk example: a 4-week delay at the submittal-to-release step pushes energization 4 weeks and costs ~ $600k extended GC general conditions (vendor blog, illustrative) [S18]. SCMR: reserve factory slots, commissioning labor early [S17]. DataCenterFrontier: early delivery moves risk to the warehouse [S18-DCF]. Crowell: lock pricing early to mitigate inflation [S17].

Chain: **award -> submittal prep -> A/E review (10-21 days per cycle, + resubmittals) [S14] -> release -> production slot -> manufacturing -> FWT -> ship/transit -> rigging/set -> startup -> IST**, against ROS/RAS date with float.

Mitigations:
- Early release / release at risk (pre-approved design basis, partial release of components e.g., breakers, bus stock).
- Allocate/reserve production slots (deposits, framework agreements, blanket orders) [S17].
- Alternate vendor (pre-qualify two OEMs; accept UL 891 switchboard in lower amperage sub-distribution) [S10 for FlexSeT example].
- Expedite fees, split shipments (by section), off-site staging/warehouse [DCF].
- Contractually enforce submittal turnaround, ship week, and FAT milestones in PO exhibits [S18].
- Pre-submittal meetings with EOR to cut RR cycles.

Typical float/lead structure: **[Inferred]** the agent should compute required order date = ROS - (transit + FWT + manufacturing lead + submittal approval + submittal prep + buffer) and flag items where order date < today.

---

## 7. Systems and APIs

| System | Public REST API? | Relevant data | Docs |
|---|---|---|---|
| **Procore** | Yes. REST + OAuth 2.0 (authorization code and client credentials) per summary [S23] | Submittals, RFIs, Bids, Meetings, Drawings, commitments/subcontracts, purchase order contracts, change events/orders, vendors [S23] | procore.github.io/documentation (object model: project-level resources, Submittals/RFIs/Bids) [S23]; reference at developers.procore.com/reference [S23, not fetched]; financial tools tutorial: procore.github.io/documentation/tutorial-financial-tools |
| **Autodesk Construction Cloud (ACC)** | Yes, via Autodesk Platform Services (APS) [S24] | Submittals API (create items, read), RFIs, Cost Management (budget export/import, ERP integration tutorial), Data Connector (bulk extract: Admin, Issues, Submittals, Cost, RFIs) [S24] | https://aps.autodesk.com/en/docs/acc/v1 |
| **Oracle Primavera P6 EPPM** | Yes, REST API with import/export endpoints (importP6xer, exportP6xer, jobStatus; async; baselines not supported via XER) [S25] | Schedule activities, XER (multi-project, proprietary text format) / XML | https://docs.oracle.com/cd/E80480_01/English/integration/primavera_rest_api/api-p6-import-export.html (version-specific) |
| **P6 Professional (desktop)** | No REST; XER/XML/XLSX import-export [S25] | | https://docs.oracle.com/cd/F74771_01/English/admin/p6_pro_importing_exporting/import_export_file_formats.htm |
| **MS Project** | Not researched. **[Inferred]** MPP file; Project Online/Dataverse APIs exist, XML (MSPDI) export common | | not verified |
| **SAP S/4HANA** | Yes. OData: V2 `API_PURCHASEORDER_PROCESS_SRV` (deprecated from 2308, no decommission planned), V4 `API_PURCHASEORDER` (supports NB type) [S26] | PO create/read/update | SAP Business Accelerator Hub (api.sap.com) [S26] |
| **NetSuite** | Yes. REST Web Services: `/services/rest/record/v1/purchaseOrder`, REST API Browser for schema; some elements/sublists unavailable [S27] | PO, vendors, items | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/ (Purchase Order pages) |
| **Viewpoint Vista (Trimble), CMiC** | Not verified in this research. **[Inferred]** both have integration APIs/APIs-by-contract; confirm | | not verified |

Integration implications **[Inferred]**: Procore/ACC give submittal status and commitment amounts; P6 gives ROS/need dates and activity float; ERP gives PO status/receipts. The agent's join keys are the weak part (see sec. 5).

---

## Sources

| ID | URL | Used for | Quality |
|---|---|---|---|
| S1 | https://www.uh.edu/facilities-planning-construction/vendor-resources/owners-design-criteria/master-specs/pdf/26-24-13-low-voltage-switchboards.pdf ; https://doa.wi.gov/DFDM_Documents/MasterSpecs/Electrical/262413.docx ; https://assets.metrolinx.com/image/upload/v1761935446/Documents/Engineering/26_23_00_Low_Voltage_Switchgear_02.pdf ; https://www.uh.edu/facilities-planning-construction/vendor-resources/owners-design-criteria/master-specs/div-26-10-5-2020/26-2414-low-voltage-switchgear-08.2020.pdf | Section numbering | Owner master specs (good) |
| S3 | https://www.wbdg.org/FFC/VA/VAASC/VA%2026%2023%2000.pdf (read in full via pdftotext) | VA 26 23 00 text | Primary |
| S4 | https://legacy.wbdg.org/FFC/DOD/UFGS/UFGS%2026%2023%2000.pdf (read via pdftotext) | UFGS 26 23 00 (02/24) | Primary |
| S5 | https://www.industrialsage.com/switchgear-lead-times-2026/ | 2026 lead-time table (cites Terrapin data for MV) | Secondary/marketing |
| S2 | https://www.pv-magazine.com/2025/08/15/us-transformer-supply-may-fall-sharply-in-2025-says-wood-mackenzie/ ; https://www.woodmac.com/press-releases/power-transformers-and-distribution-transformers-will-face-supply-deficits-of-30-and-10-in-2025 | Transformer deficit, lead times | Good (WoodMac) |
| S7 | https://ecmweb.com/whitepapers/whitepaper/55318991/single-source-procurement-saves-time-and-money-for-hyperscale-data-center-projects | ">60 weeks" avg | Sponsored |
| S8 | https://ecommercefastlane.com/electrical-panel-lead-times-contractors-facility-managers/ | 20-44 week range | Low |
| S9 | https://www.gep.com/blog/mind/switchgear-market-price-supply-challenges | LV increase; MV 26-32 wks | Consultancy blog |
| S10 | https://blog.se.com/energy-management-energy-efficiency/2024/08/29/finally-a-way-out-of-the-switchgear-supply-chain-headache-the-flexset-low-voltage-switchboard | FlexSeT 12-16 wk claim | Vendor marketing |
| S11 | https://go.borderstates.com/FlexSeT | Same | Distributor marketing |
| S12 | https://www.techenergyamerica.com/blog/rfp-electrical-materials-arizona-guide ; https://oa.mo.gov/sites/default/files/bid-opportunities/C2415-01%20Final%20specs.pdf | Freight, exclusions, RFP structure | Vendor blog + public bid doc |
| S13 | https://www.lafayettela.gov/media/2ivbwlro/bid-tab-for-major-electrical-equipment.pdf and other public bid forms | Bid-form fields | Public docs |
| S14 | https://engstandards.lanl.gov/specs/01_3300-construction-submittal-review-process.pdf ; https://www.untsystem.edu/offices/strategic-infrastructure/documents/contract-documents/013300-submittalprocedures.pdf ; https://www.dasny.org/sites/default/files/rfp-documents/2023-06/Section%20013300%20-%20Submittal%20Procedures_0.pdf ; https://northwestern.edu/facilities/docs/construction/design_guidelines/01_general_requirements/NU_01%203300%20-%20SUBMITTAL%20PROCEDURES.pdf ; https://azbigmedia.com/real-estate/commercial-real-estate/construction/the-three-week-submittal-review-trap-why-timing-matters-more-than-you-think | Review periods, action codes | Owner specs (good) |
| S16 | https://www.mckinsey.com/industries/industrials/our-insights/the-7-trillion-dollar-data-center-build-out-how-industrials-can-capture-their-share | MV switchgear 80 wks, transformers 50 wks | Good |
| S17 | https://www.scmr.com/article/the-ai-data-center-bill-of-materials-what-procurement-should-lock-first/opinions ; https://www.crowell.com/a/web/gYyR7ZUSY2UXBn9eoL5UCr/data-center-risks-include-schedules-supply-chain-labor.pdf | Slots, switchgear 45-80 wks, price lock | Trade/legal |
| S18 | https://archdesk.com/blog/guide-to-long-lead-data-center-equipment ; https://www.datacenterfrontier.com/sponsored/article/55403452/the-equipment-arrived-early-that-doesnt-mean-the-project-is-ahead | PO exhibits, delay cost, early-arrival risk | Vendor/sponsored |
| S19 | https://globalpwr.com/blog/generator-lead-times-in-2026 ; https://enkiai.com/data-center/backup-generators-hyperscale-market/ ; https://www.datacenterfrontier.com/energy/article/55281190/generac-sharpens-focus-on-data-center-power-with-scalable-diesel-and-natural-gas-generators | Generator lead times | Distributor/vendor/market research |
| S20 | https://www.whitehouse.gov/fact-sheets/2025/07/fact-sheet-president-donald-j-trump-takes-action-to-address-the-threat-to-national-security-from-imports-of-copper/ ; https://www.whitehouse.gov/fact-sheets/2026/04/fact-sheet-president-donald-j-trump-strengthens-tariffs-on-steel-aluminum-and-copper-imports ; https://ieci.org/trump-administration-continues-to-reshape-trade-policy-with-new-tariff-actions/ | Tariffs | Official + trade group (verify switchgear coverage) |
| S21 | https://electricaltrader.com/pages/lv-switchgear ; https://industrialmonitordirect.com/sv/blogs/knowledgebase/5000kva-480v-transformer-sizing-for-unit-substations | Price ranges, 4000-5000A limits | Low; not a cost study |
| S22 | https://www.intertek.com/blog/2026/07-29-ul-891-vs-ul-1558/ ; https://www.csemag.com/articles/comparing-low-voltage-switchgear-and-switchboards/ ; https://www.abb.com/global/en/news/136631/switchgear-vs-switchboards | UL 891 vs 1558 | Moderate (sources partly conflict) |
| S23 | https://procore.github.io/documentation/object-model-project ; https://procore.github.io/documentation/tutorial-financial-tools ; https://apis.io/apis/procore/procore-api/ | Procore API | Official + aggregator (reference URL not fetched; direct fetch of object-model page 404'd from the agent) |
| S24 | https://aps.autodesk.com/en/docs/acc/v1 | ACC APIs | Official |
| S25 | https://docs.oracle.com/cd/E80480_01/English/integration/primavera_rest_api/api-p6-import-export.html ; https://docs.oracle.com/cd/F74771_01/English/admin/p6_pro_importing_exporting/import_export_file_formats.htm | P6 REST/XER | Official |
| S26 | https://userapps.support.sap.com/sap/support/knowledge/en/3360429 ; https://api.sap.com | SAP PO OData | Official KBA |
| S27 | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/article_161165602348.html | NetSuite PO REST | Official |

## Open items for follow-up
- Obtain written LV switchgear lead time and clock-start basis from Eaton, Siemens, Schneider, ABB, Vertiv (no independent public figure found).
- Verify BABA/Buy American applicability, NEC 240.87 / IEEE C37.20.7 text, and MS Project/Viewpoint/CMiC APIs.
- Confirm whether switchgear falls under the 15% grid-equipment tariff tier.
- Confirm Procore endpoint paths at developers.procore.com/reference (not fetched here).
