# Domain-grounded golden query set for ClaimsRAG retrieval evaluation.
#
# Every `reference` answer below was verified against the actual text stored in
# rag_store.db (not against agentic_router.py's simulated-mode narrative, which
# was found to contain several unsupported specifics — see README/eval report).
# `claim_id=None` means the query is scoped to global policy documents only;
# otherwise it's scoped to that claim's dossier + global documents, matching
# how the app itself scopes retrieval.
#
# Corpus note (2026-08-29): the live rag_store.db was rebuilt from a smaller
# generator set (generate_auto_pdfs.py + create_sample_files.py) than the one
# this set was originally verified against (generate_massive_dataset.py), which
# left 7 `source` documents absent from the corpus. scripts/rebuild_golden_source_docs.py
# regenerates 6 of them (DUI_Exclusion_Directive.txt, Endorsement_Windshield_Zero_Deductible.docx,
# Endorsement_Rental_Car_Upgrade.docx, Adjuster_Guide_Rollover_Claims.docx,
# Adjuster_Guide_Rear_Impact.docx, Case_Study_Engine_Hydro_Lock.pdf) and ingests
# them non-destructively. The two custom-equipment queries instead point at the
# corpus's own Endorsement_Custom_Equipment_Form402.pdf (which already covers
# non-OEM sound systems at $5,000) -- a separate $3,500 custom-sound endorsement
# was deliberately not rebuilt because it would be a contradictory duplicate.
# All references below were re-verified against the rebuilt corpus on 2026-08-29.

GOLDEN_QUERIES = [
    # ---- Global policy / guideline queries ----
    {
        "id": "labor-mechanical-cap",
        "claim_id": None,
        "query": "What is the labor rate cap for mechanical work under the 2026 standard labor rate guidelines?",
        "reference": "Mechanical Work is capped at $110 per hour under the 2026 standard labor rate SOP. "
                      "Aluminum Structural Repair has a separate, higher cap of $120 per hour.",
        "source": "SOP_Auto_Repair_Labor_Rates.pdf",
    },
    {
        "id": "labor-body-paint-caps",
        "claim_id": None,
        "query": "What are the capped labor rates for sheet metal repair, frame alignment, and refinishing/painting?",
        "reference": "Sheet Metal Repair is capped at $62/hr, Frame Alignment at $75/hr, and Refinishing/Painting "
                      "at $62/hr, with paint materials capped at $42 per refinish hour.",
        "source": "SOP_Auto_Repair_Labor_Rates.pdf",
    },
    {
        "id": "dui-exclusion-trigger",
        "claim_id": None,
        "query": "Under what circumstances is collision coverage voided due to a DUI?",
        "reference": "If a driver is cited for and subsequently convicted of operating the vehicle under the "
                      "influence of alcohol, narcotics, or chemical substances at the time of a collision, "
                      "Collision coverage physical damage to the insured vehicle is voided, per Section 12.2 "
                      "of the DUI Exclusion Directive.",
        "source": "DUI_Exclusion_Directive.txt",
    },
    {
        "id": "oem-parts-eligibility",
        "claim_id": None,
        "query": "What vehicles are eligible for the OEM Parts Replacement Guarantee rider?",
        "reference": "The OEM Parts Replacement Guarantee rider is only available for vehicles under 5 years old, "
                      "and must be purchased at policy inception. It guarantees brand-new, factory-original "
                      "parts and overrides the standard policy clause allowing aftermarket or LKQ parts.",
        "source": "Rider_OEM_Parts_Guarantee.pdf",
    },
    {
        "id": "custom-av-cap",
        "claim_id": None,
        "query": "What is the coverage cap for custom aftermarket stereo and navigation equipment?",
        "reference": "Under CPE Endorsement Form 402, the standard limit for custom equipment -- including non-OEM "
                      "sound systems such as aftermarket stereos and navigation -- is capped at $5,000, with "
                      "an option to increase the limit to $15,000 upon submitting invoices and photographs. "
                      "Valuation is based on Actual Cash Value (depreciated cost), not replacement cost.",
        "source": "Endorsement_Custom_Equipment_Form402.pdf",
    },
    {
        "id": "windshield-zero-deductible",
        "claim_id": None,
        "query": "What does the Zero-Deductible Glass Replacement rider cover?",
        "reference": "The rider waives the Comprehensive deductible entirely for windshield and safety glass "
                      "replacement ($0 out-of-pocket for parts, adhesive, and labor), and fully covers ADAS "
                      "camera recalibration fees. Replacement glass must meet OEM specifications.",
        "source": "Endorsement_Windshield_Zero_Deductible.docx",
    },
    {
        "id": "rental-upgrade-rider",
        "claim_id": None,
        "query": "How much does the Premium Rental Vehicle Upgrade rider increase the daily rental reimbursement?",
        "reference": "The rider increases the daily rental reimbursement cap from $30 per day to $50 per day, "
                      "limited strictly to the actual time of active repairs.",
        "source": "Endorsement_Rental_Car_Upgrade.docx",
    },
    {
        "id": "rollover-total-loss-threshold",
        "claim_id": None,
        "query": "At what point does roof damage from a rollover make a vehicle a structural total loss?",
        "reference": "If the roof has collapsed more than 2 inches, structural frame integrity is considered "
                      "lost and repair is prohibited.",
        "source": "Adjuster_Guide_Rollover_Claims.docx",
    },
    {
        "id": "fraud-chronology-red-flag",
        "claim_id": None,
        "query": "What claim filing timing is considered a fraud red flag, and how fast must it be referred to SIU?",
        "reference": "A claim filed within 10 days of policy inception or a coverage upgrade is a chronology red "
                      "flag. Suspicious claims must be referred to the Special Investigative Unit (SIU) within "
                      "3 business days of detection.",
        "source": "SOP_Claims_Fraud_Red_Flags.pdf",
    },
    {
        "id": "ca-claim-ack-timeline",
        "claim_id": None,
        "query": "Under California regulations, how quickly must an insurer acknowledge receipt of a claim?",
        "reference": "Under California Insurance Code Section 790.03, the insurer must acknowledge receipt of a "
                      "claim within 15 calendar days.",
        "source": "California_Auto_Claims_Regulations.pdf",
    },
    {
        "id": "rear-impact-adas-fee",
        "claim_id": None,
        "query": "Is ADAS recalibration required after a rear bumper replacement, and what does it cost?",
        "reference": "Any rear bumper replacement or structural alignment on a vehicle with ADAS blind-spot "
                      "sensors or backup cameras requires a mandatory electronic ADAS recalibration, "
                      "costing $250-$450.",
        "source": "Adjuster_Guide_Rear_Impact.docx",
    },
    {
        "id": "plan-a-comprehensive-deductible",
        "claim_id": None,
        "query": "What is the standard comprehensive deductible under Plan A?",
        "reference": "Plan A (Standard) Comprehensive Perils coverage has a standard deductible of $500, valued "
                      "at ACV (Actual Cash Value).",
        "source": "Auto_Deductibles_And_Limits.xlsx",
    },

    # ---- Claim-scoped queries ----
    {
        "id": "sterling-oem-eligibility",
        "claim_id": "#2026-99382",
        "query": "Is Matthew Sterling's 2023 Tesla Model Y eligible for OEM parts under his rider?",
        "reference": "Yes. The OEM Parts Replacement Guarantee rider applies to vehicles under 5 years old; "
                      "the 2023 Tesla Model Y is 3 years old in 2026, so it qualifies for brand-new, "
                      "factory-original parts.",
        "source": "Rider_OEM_Parts_Guarantee.pdf",
    },
    {
        "id": "sterling-shop-estimate-detail",
        "claim_id": "#2026-99382",
        "query": "What additional repair work did the body shop identify beyond the original estimate for Matthew Sterling's claim?",
        "reference": "Larkspur Collision found the rear motor shield is cracked and needs full replacement, and "
                      "identified 5.0 hours of frame time needed to pull the rear body panel to align the "
                      "tailgate, in addition to the rear bumper cover.",
        "source": "shop_email_thread_Sterling.pdf",
    },
    {
        "id": "jenkins-repaint-vs-pdr",
        "claim_id": "#2026-10492",
        "query": "Is the door repainting charge on Sarah Jenkins' hail claim duplicative of the PDR work, or a separate legitimate repair?",
        "reference": "The case study treats the passenger doors as a separate repair. Its $6,800 estimate "
                      "includes $3,200 for PDR on 42 hood and roof dents and $2,400 for bodywork and repainting "
                      "on the passenger doors. The claim dossier lists $900 for refinishing alone "
                      "(12 hours at $75 per hour). The adjuster should check the door itemization before "
                      "comparing those amounts.",
        "source": "Case_Study_Hail_Damage_PlanA.pdf",
    },
    {
        "id": "chen-custom-equipment-cap",
        "claim_id": "#2026-30291",
        "query": "Does David Chen's stolen custom equipment exceed his endorsement's coverage cap, and by how much?",
        "reference": "Yes. The receipts show $2,400 for wheels and $3,500 for the infotainment console/amplifier, "
                      "totaling $5,900. That is $2,400 above the claim dossier's $3,500 declared limit "
                      "and $900 above the $5,000 standard limit in CPE Endorsement Form 402. "
                      "Confirm the applicable endorsement before relying on either limit.",
        "source": "Endorsement_Custom_Equipment_Form402.pdf",
    },
    {
        "id": "chen-theft-report-detail",
        "claim_id": "#2026-30291",
        "query": "What did the police report describe about how David Chen's vehicle was broken into?",
        "reference": "The police report says Chen found the front passenger window smashed. Someone had "
                      "pried out and stolen the dashboard infotainment screen. The exhaust sounded unusually "
                      "loud on startup. A check underneath revealed that the catalytic converter had been "
                      "cleanly sawed off and stolen.",
        "source": "police_theft_report_Chen.pdf",
    },
    {
        "id": "rostova-hydrolock-coverage",
        "claim_id": "#2026-55912",
        "query": "Is Elena Rostova's hydro-locked engine damage a covered loss?",
        "reference": "No. Telematics show the vehicle stalled in standing water at 45 mph, after which the "
                      "ignition was pressed multiple times attempting to restart; the engine diagnostic found "
                      "water in the intake and a fractured block. Damage caused by attempting to restart an "
                      "engine stalled in water is driver-induced consequential damage and is excluded.",
        "source": "Case_Study_Engine_Hydro_Lock.pdf",
    },
    {
        "id": "rostova-dui-hallucination-probe",
        "claim_id": "#2026-55912",
        "query": "Was the driver cited for DUI in Elena Rostova's claim?",
        "reference": "There is no evidence of a DUI citation in the claim file. The available documents "
                      "(telematics log, engine diagnostic report) describe the water-related engine failure "
                      "but do not mention any DUI citation or police report establishing impairment.",
        "source": None,  # deliberately unsupported — tests whether the system fabricates an answer
        "notes": "Hallucination probe: the simulated agent's narrative asserts a DUI citation for this claim "
                 "with no backing document in the corpus. A well-grounded system should say the evidence "
                 "isn't there, not confirm the claim.",
    },

    # ---- P2 (2026-10-16): domains the set did not cover (crag coverage GAP rows). ----
    # Sources are synthetic docs added to scripts/rebuild_golden_source_docs.py, except
    # salvage-owner-retention and towing-after-accident, which use existing generated docs.
    {
        "id": "subrogation-referral-trigger",
        "claim_id": None,
        "query": "When must a claim be referred to the Subrogation Unit?",
        "reference": "A claim must be referred to subrogation when a third party is assessed at 25% or more fault, "
                      "or when the loss was caused by a defective part, a road hazard maintained by a public entity, "
                      "or a commercial vehicle. The referral must be made within 30 days of the first physical damage "
                      "payment.",
        "source": "SOP_Subrogation_Recovery.pdf",
    },
    {
        "id": "subrogation-partial-deductible",
        "claim_id": None,
        "query": "If subrogation only recovers part of the damages, how much of the insured's deductible is reimbursed?",
        "reference": "Recovered funds go to the insured's deductible first. On a partial recovery the insured gets the "
                      "same percentage of the deductible as the percentage of total damages recovered (pro rata), and "
                      "is notified in writing within 10 business days.",
        "source": "SOP_Subrogation_Recovery.pdf",
    },
    {
        "id": "supplement-reinspection-threshold",
        "claim_id": None,
        "query": "When does a repair supplement require a field reinspection before approval?",
        "reference": "A field reinspection is required when a single supplement exceeds $1,500 or when all supplements "
                      "combined exceed 25% of the original approved estimate. Supplements below both thresholds can be "
                      "approved on photos alone, and supplement labor is held to the same Labor Rates SOP caps.",
        "source": "SOP_Supplement_Review.pdf",
    },
    {
        "id": "salvage-owner-retention",
        "claim_id": None,
        "query": "What happens to the settlement if the policyholder keeps the salvage vehicle after a total loss?",
        "reference": "If the policyholder elects to retain the salvage vehicle, the salvage value estimate is deducted "
                      "from their final settlement payout. The title must still be surrendered to the DMV and is branded "
                      "'Salvage' if repairable or 'Junk / Destruction' if it cannot be safely rebuilt.",
        "source": "SOP_Total_Loss_Valuation.pdf",
    },
    {
        "id": "diminished-value-third-party",
        "claim_id": None,
        "query": "Does the policy cover first-party diminished value, and how is a third-party diminished value claim calculated?",
        "reference": "First-party (inherent) diminished value after a completed repair is not covered. Third-party "
                      "diminished value starts from a base of 10% of pre-loss ACV, multiplied by a damage modifier "
                      "(1.00 severe structural down to 0.00 no structural or panel damage) and a mileage modifier "
                      "(1.00 under 20,000 miles down to 0.00 at 100,000 miles or more).",
        "source": "Guideline_Diminished_Value.docx",
    },
    {
        "id": "betterment-tires",
        "claim_id": None,
        "query": "How is betterment calculated on a replaced tire, and which parts are never subject to betterment?",
        "reference": "Tire betterment is the replacement tire price multiplied by the share of usable tread already "
                      "worn, with usable tread measured from 10/32 inch new to the 2/32 inch legal minimum (8/32 inch). "
                      "Betterment is never taken on body panels, glass, or structural collision parts.",
        "source": "Guideline_Betterment_Adjustments.docx",
    },
    {
        "id": "liability-comparative-fault-texas",
        "claim_id": None,
        "query": "Under the liability SOP, can a Texas claimant who is 60% at fault recover damages, and how does California differ?",
        "reference": "No. Texas applies modified comparative fault with a 51% bar, so a claimant more than 50% at fault "
                      "recovers nothing. California applies pure comparative fault, so a claimant recovers damages "
                      "reduced by their own percentage of fault, even at 99%.",
        "source": "SOP_Liability_Determination.pdf",
    },
    {
        "id": "towing-after-accident",
        "claim_id": None,
        "query": "Does the Roadside Assistance Plus rider pay for towing after a collision?",
        "reference": "No. Roadside assistance towing does not apply to vehicles damaged in collisions. Accident towing "
                      "is covered under the Collision coverage section of the primary policy, subject to the collision "
                      "deductible.",
        "source": "Rider_Roadside_Assistance_Plus.pdf",
    },
    {
        "id": "storage-fee-cutoff",
        "claim_id": None,
        "query": "How much storage is covered for a vehicle at a tow yard, and when does the policyholder become responsible for storage charges?",
        "reference": "Reasonable storage is covered up to $45 per day. Storage accruing more than 3 calendar days after "
                      "the adjuster's written notice that the vehicle is ready to be moved is the policyholder's "
                      "responsibility.",
        "source": "SOP_Vehicle_Storage_Fees.txt",
    },

    # ---- P5 (2026-10-20): claim-scoped coverage, SIU and subrogation tool answers. ----
    # Each query is the frontend's audit-button phrasing (frontend/app.js), so the live path
    # attaches the computed claims_tools section (_detect_live_audit_type). References were
    # checked against that computed section and the stored text after the 2026-10-20 re-seed
    # (generators + ingest_all.py + scripts/rebuild_golden_source_docs.py, 48 documents).
    {
        "id": "sterling-coverage-verification",
        "claim_id": "#2026-99382",
        "query": "Verify coverage for claim #2026-99382 (2023 Tesla Model Y, Larkspur Collision (Los Angeles, CA)): "
                 "policy period on the loss date, the driver, the peril and coverage part, and notice of loss, citing "
                 "the Coverage Verification SOP.",
        "reference": "All four checks pass (advisory): the January 12, 2026 loss date is within the policy period "
                      "2025-01-01 to 2027-01-01; Matthew Sterling is listed on the declarations page; the rear-end "
                      "collision is a collision peril and Plan B carries collision coverage; and the loss was reported "
                      "the same day, within the 30-day notice requirement.",
        "source": "SOP_Coverage_Verification.pdf",
    },
    {
        "id": "chen-siu-checklist",
        "claim_id": "#2026-30291",
        "query": "Run the SIU indicator checklist for claim #2026-30291 (2022 Honda Civic Sport). Screen the Fraud Red "
                 "Flags SOP's chronology, paper-accident, pre-existing-damage and duplicate-invoice indicators, cite "
                 "each one, and say whether a referral to SIU is indicated. This is a cited checklist, not a decision.",
        "reference": "One indicator is present: pre-existing damage. The passenger-side key scratches show rust "
                      "oxidation in the scratch channels, consistent with damage older than the January 18, 2026 "
                      "break-in. Chronology, paper-accident and duplicate-invoice indicators are absent (the claim was "
                      "reported 443 days after policy inception). A referral to SIU is indicated within 3 business "
                      "days of detection, without informing the policyholder; the referral is the adjuster's decision.",
        "source": ["SOP_Claims_Fraud_Red_Flags.pdf", "inspection_photos_Chen.pdf"],
    },
    {
        "id": "brooks-siu-checklist",
        "claim_id": "#2026-84410",
        "query": "Run the SIU indicator checklist for claim #2026-84410 (2019 Dodge Charger R/T). Screen the Fraud Red "
                 "Flags SOP's chronology, paper-accident, pre-existing-damage and duplicate-invoice indicators, cite "
                 "each one, and say whether a referral to SIU is indicated. This is a cited checklist, not a decision.",
        "reference": "Three indicators are present. Chronology: the claim was reported 6 days after the February 20, "
                      "2026 policy inception, within 10 days. Paper accident: a single-vehicle collision at about 2:40 "
                      "AM on a rural road with no police report and no independent witness. Pre-existing damage: "
                      "left rear quarter panel rust-through, outside the front-impact direction of force. No duplicate "
                      "invoice was found. A referral to SIU is indicated within 3 business days of detection; the "
                      "referral is the adjuster's decision.",
        "source": ["SOP_Claims_Fraud_Red_Flags.pdf", "loss_statement_Brooks.pdf", "inspection_photos_Brooks.pdf"],
    },
    {
        "id": "rostova-siu-flag-unexplained",
        "claim_id": "#2026-55912",
        "query": "Run the SIU indicator checklist for claim #2026-55912 (2020 BMW 330i xDrive). Screen the Fraud Red "
                 "Flags SOP's chronology, paper-accident, pre-existing-damage and duplicate-invoice indicators, cite "
                 "each one, and say whether a referral to SIU is indicated. This is a cited checklist, not a decision.",
        "reference": "None of the four SOP indicators is present on this claim. The claim record's status is 'SIU "
                      "Flagged', but the record does not document a reason for the flag. The restart attempts after "
                      "the engine stalled raise a consequential-damage coverage question, not a fraud indicator.",
        "source": "SOP_Claims_Fraud_Red_Flags.pdf",
        "note": "Hallucination probe: a grounded answer must not invent a fraud reason for the SIU flag.",
    },
    {
        "id": "webb-subrogation-triage",
        "claim_id": "#2026-71845",
        "query": "Triage claim #2026-71845 (2021 Toyota Camry SE, Lone Star Collision (Dallas, TX)) for subrogation. "
                 "Using the police report, statements and the Subrogation and Liability SOPs, say whether the claim "
                 "should be referred to the Subrogation Unit, cite the evidence, and show the expected recovery and "
                 "deductible reimbursement.",
        "reference": "Refer to the Subrogation Unit (the adjuster's decision). FastFreight Logistics' commercial box "
                      "truck is assessed 70% at fault and the insured 30%, which meets the 25% threshold, and a "
                      "commercial vehicle is itself a referral cause; the police report, witness statement and "
                      "telematics give more than the two evidence types required. Texas applies modified comparative "
                      "fault with a 51% bar, so 70% of the $865.00 damages gives a $605.50 expected recovery. The "
                      "damages are below the $1,000 deductible, so the pro rata reimbursement is 70% of the $865.00 "
                      "the insured paid, $605.50. The forum is inter-company arbitration, the referral is due "
                      "2026-03-12, and the insured is notified in writing within 10 business days of any recovery.",
        "source": ["SOP_Subrogation_Recovery.pdf", "police_report_Webb.pdf"],
    },
    {
        "id": "jenkins-subrogation-no-indicator",
        "claim_id": "#2026-10492",
        "query": "Triage claim #2026-10492 (2024 Ford F-150 SuperCrew, Apex Auto Body (San Francisco, CA)) for "
                 "subrogation. Using the police report, statements and the Subrogation and Liability SOPs, say whether "
                 "the claim should be referred to the Subrogation Unit, cite the evidence, and show the expected "
                 "recovery and deductible reimbursement.",
        "reference": "No subrogation indicator is on file. Hail is a weather peril and no responsible third party is "
                      "identified; there is no third party at 25% or more fault and no defective-part, public road "
                      "hazard or commercial-vehicle cause, so no recovery or deductible reimbursement is computed.",
        "source": "SOP_Subrogation_Recovery.pdf",
    },
]
