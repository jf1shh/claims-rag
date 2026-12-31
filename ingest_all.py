import os
import sys
import time

# Add parent directory to path so we can import from backend
sys.path.append(os.path.abspath(os.path.dirname(__file__)))

from backend.hold_records import HoldRecordsUnavailable, records_for
from backend.legal_hold import guard_with_own_records
from backend.rag_engine import (
    DocumentParser,
    EmbeddingEngine,
    SQLiteVectorStore,
    STORED_DOCUMENTS_DIR,
)

def ingest_all():
    print("=== Local RAG Batch Ingestion Script ===")

    # Everything that can stop the run is checked before the existing records are cleared.
    for setting in ("LEGAL_HOLDS_FILE", "TENANTS_FILE"):  # a tenant's holds file is named in TENANTS_FILE
        if (os.environ.get(setting) or "").strip():
            sys.exit(f"Refusing to run: this script clears every document, and {setting} is set. "
                     "It is for the demo corpus only.")
    folder_path = os.path.join(os.path.abspath(os.path.dirname(__file__)), "sample_guidelines")
    if not os.path.isdir(folder_path):
        sys.exit(f"Error: Folder '{folder_path}' not found. Nothing was changed.")
    files = [f for f in os.listdir(folder_path) if f.split('.')[-1].lower() in ["pdf", "docx", "xlsx", "xls", "txt"]
             and not os.path.isdir(os.path.join(folder_path, f))]  # a broken link is kept, and stops the run below
    if not files:
        sys.exit(f"Error: No PDF, DOCX, XLSX or TXT file in '{folder_path}'. Nothing was changed.")
    texts, sizes, unreadable = {}, {}, []
    for filename in files:
        file_path = os.path.join(folder_path, filename)
        try:
            texts[filename] = DocumentParser.parse(file_path, filename.split('.')[-1].lower())
            sizes[filename] = os.path.getsize(file_path)
            if not texts[filename].strip():
                raise ValueError("no text in it")
        except Exception as e:
            print(f"   ❌ Error reading '{filename}': {str(e)}")
            unreadable.append(filename)
    if unreadable:  # its indexed copy would be cleared and not come back
        sys.exit(f"Error: {len(unreadable)} file(s) in '{folder_path}' could not be read. Nothing was changed.")

    # 1. Initialize Engines
    print("Initializing engines...")
    vector_store = SQLiteVectorStore()
    # The same model and pinned revision the application is configured with, so the model id
    # recorded with each document matches what the application checks at startup.
    embedding_engine = EmbeddingEngine(
        os.environ.get("EMBEDDING_MODEL", "all-MiniLM-L6-v2"),
        revision=os.environ.get("EMBEDDING_MODEL_REVISION") or None)

    # Clean up DB for fresh start
    print("Clearing existing records for a clean batch index...")
    import sqlite3
    records = records_for(vector_store)
    db = sqlite3.connect(vector_store.db_path, timeout=30, isolation_level=None)
    try:
        records.prepare()
        db.execute("BEGIN IMMEDIATE")
        for table in ("parent_chunks_fts", "child_chunks", "parent_chunks", "documents"):
            db.execute(f"DROP TABLE IF EXISTS {table}")
        with records.locked() as holds:  # no hold can be accepted between this check and the commit
            if records.active(holds):
                sys.exit("Refusing to run: this script clears every document, and there is a legal hold "
                         "(scripts/legal_holds.py list). Nothing was changed.")
            db.execute("COMMIT")
    except HoldRecordsUnavailable as exc:
        sys.exit(f"Refusing to run: the legal hold records cannot be read ({exc}). Nothing was changed.")
    finally:
        db.close()  # rolls back what was not committed

    # Re-initialize vector store tables
    vector_store._init_db()
    # Someone may upload and hold a document while the samples are indexed: it must not be replaced.
    guard_with_own_records(vector_store)
    print("Database cleared and schema initialized.")

    print(f"Found {len(texts)} files to index inside '{folder_path}'.\n")

    total_start = time.time()

    for idx, (filename, text) in enumerate(texts.items()):
        file_path = os.path.join(folder_path, filename)
        file_ext = filename.split('.')[-1].lower()
        file_size = sizes[filename]
        print(f"[{idx+1}/{len(texts)}] Processing {filename} ({file_size / 1024:.1f} KB)...")

        start = time.time()

        try:
            # Save to SQLite Vector Store. file_path must be passed so the real
            # generated binary gets copied into stored_documents/ -- without
            # it, add_document() falls back to writing the extracted text as
            # a "PDF"/"DOCX"/"XLSX", which breaks download/view for every
            # affected document (confirmed: this had silently happened for
            # 42 of the 46 global documents already in rag_store.db).
            doc_id, parent_count = vector_store.add_document(
                filename=filename,
                file_type=file_ext,
                file_size=file_size,
                text=text,
                embedding_engine=embedding_engine,
                file_path=file_path
            )

            elapsed = time.time() - start
            print(f"   Indexed: {parent_count} parent chunks (with child embeddings) in {elapsed:.2f} seconds.")

        except Exception as e:
            print(f"   ❌ Error processing '{filename}': {str(e)}")

    total_elapsed = time.time() - total_start
    print("\n=== Batch Ingestion Complete! ===")
    print(f"Indexed {len(vector_store.get_all_documents())} global documents successfully.")
    print(f"Total processing time: {total_elapsed:.2f} seconds.")

    # Run claim file seeding
    seed_claim_documents(vector_store, embedding_engine)

def generate_pdf(filename, title, content):
    import os
    os.makedirs(STORED_DOCUMENTS_DIR, exist_ok=True)
    file_path = os.path.join(STORED_DOCUMENTS_DIR, filename)

    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors

    doc = SimpleDocTemplate(file_path, pagesize=letter, rightMargin=40, leftMargin=40, topMargin=40, bottomMargin=40)
    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        'HeaderStyle',
        parent=styles['Heading1'],
        fontSize=16,
        textColor=colors.HexColor('#002B49'), # Deep navy heading color
        spaceAfter=15
    )
    body_style = ParagraphStyle(
        'BodyStyle',
        parent=styles['Normal'],
        fontSize=10,
        spaceAfter=8,
        leading=14
    )

    story = []
    story.append(Paragraph(title, title_style))
    story.append(Spacer(1, 10))

    for line in content.split('\n'):
        if line.strip():
            story.append(Paragraph(line.strip(), body_style))

    doc.build(story)
    return file_path

def generate_excel(filename, data_rows, columns):
    import os
    import pandas as pd
    os.makedirs(STORED_DOCUMENTS_DIR, exist_ok=True)
    file_path = os.path.join(STORED_DOCUMENTS_DIR, filename)
    df = pd.DataFrame(data_rows, columns=columns)
    df.to_excel(file_path, index=False)
    return file_path

def copy_seeded_images():
    """Copies the generated claim inspection photos into stored_documents/.

    Looks in a repo-relative seed_photos/ directory (override with the
    SEED_PHOTOS_DIR env var). This used to be a hardcoded absolute path into
    a different AI tool's local working directory on one developer's
    machine (C:/Users/.../.gemini/antigravity/brain/<conversation-id>) --
    dead on any other machine, and it silently no-ops via the existing
    "not found" warning below rather than failing loudly, so a fresh clone
    would quietly skip seeding these 4 photos with no indication why.
    """
    import os
    import glob
    import shutil
    artifacts_dir = os.environ.get("SEED_PHOTOS_DIR", os.path.join(os.path.dirname(__file__), "seed_photos"))

    image_mappings = {
        "tesla_rear_collision": "tesla_rear_collision.png",
        "f150_hail_damage": "f150_hail_damage.png",
        "civic_smashed_window": "civic_smashed_window.png",
        "bmw_water_damage": "bmw_water_damage.png"
    }

    os.makedirs(STORED_DOCUMENTS_DIR, exist_ok=True)

    for prefix, target_name in image_mappings.items():
        pattern = os.path.join(artifacts_dir, f"{prefix}_*.png")
        matches = glob.glob(pattern)
        if matches:
            src = matches[0]
            dest = os.path.join(STORED_DOCUMENTS_DIR, target_name)
            shutil.copy2(src, dest)
            print(f"   Copied seed photo {src} -> {dest}")
        else:
            print(f"   ⚠️ Could not find generated seed photo for {prefix} in {artifacts_dir}")

SEED_CLAIM_DOCUMENTS = [
        # Matthew Sterling
        {
            "claim_id": "#2026-99382",
            "filename": "police_report_Sterling.pdf",
            "type": "pdf",
            "title": "STATE OF CALIFORNIA - POLICE ACCIDENT REPORT",
            "content": "Case ID: #2026-99382\nDate: January 12, 2026\nLocation: Santa Monica Blvd, Los Angeles, CA\nReporting Officer: Sgt. M. Vance, LAPD\n\nSummary:\nVehicle 1 (2023 Tesla Model Y, driven by Matthew Sterling) was stopped at a red light on Santa Monica Blvd heading westbound. Vehicle 2 failed to stop in time and rear-ended Vehicle 1 at approximately 18 mph.\n\nInjuries:\nDriver of Vehicle 1 reported a sudden jar but declined emergency medical attention at the scene. No other injuries reported.\n\nVehicle Damage:\nVehicle 1 suffered severe rear bumper cover deformation and structural rear bumper reinforcement beam crushing. Vehicle 2 suffered extensive front engine bay crumpling and was towed from the scene.\n\nTelemetry Log Notes:\nVehicle 1 Autopilot system was active at the moment of collision. Telematics indicate 0 mph speed, brake pressure 100%, and vehicle state stationary for 8.4 seconds prior to rear-end impact."
        },
        {
            "claim_id": "#2026-99382",
            "filename": "tesla_rear_collision.png",
            "type": "image",
            "content": "Inspection Photo: Crushed and deformed rear bumper cover of Matthew Sterling's red 2023 Tesla Model Y collision damage. Taken at Larkspur Collision Los Angeles."
        },
        {
            "claim_id": "#2026-99382",
            "filename": "shop_email_thread_Sterling.pdf",
            "type": "pdf",
            "title": "LARKSPUR COLLISION - SERVICE ADVISOR EMAIL THREAD",
            "content": "Claim ID: #2026-99382\nDate: January 15, 2026\nFrom: Service Advisor, Larkspur Collision (Los Angeles)\nTo: Claims Adjuster, Auto Insurance\nSubject: Supplemental Repair Estimate Details for Tesla Model Y\n\nDear Adjuster,\n\nWe have completed our disassembly of Mr. Sterling's Tesla Model Y. In addition to the rear bumper cover, the rear motor shield is cracked and needs full replacement. The aluminum subframe is not bent, but we do need to pull the rear body panel (5.0 hours frame time) to align the tailgate properly.\n\nThe ADAS backup sensors also require standard recalibration. We have requested factory OEM parts for the motor shield and ADAS modules. Let us know if you approve this supplement."
        },

        # Sarah Jenkins
        {
            "claim_id": "#2026-10492",
            "filename": "f150_hail_damage.png",
            "type": "image",
            "content": "Inspection Photo: Hail dent pits on the hood of Sarah Jenkins's metallic grey 2024 Ford F-150 SuperCrew truck."
        },
        {
            "claim_id": "#2026-10492",
            "filename": "dent_photos_description_Jenkins.pdf",
            "type": "pdf",
            "title": "HAIL DAMAGE PHOTO INSPECTION LOG",
            "content": "Claim ID: #2026-10492\nInsured: Sarah Jenkins\nVehicle: 2024 Ford F-150 SuperCrew\nInspector: A. Ramirez, Claims Specialist\n\nPhotos Reviewed:\n- Photo 1: Hood surface displaying multiple hail dents (approximately 18 separate point impacts).\n- Photo 2: Roof panel showing dense cluster of hail pitting (approximately 24 point impacts). No paint fracturing observed.\n- Photo 3: Windshield passenger side displaying severe circular windshield crack (radial lines extending 4 inches). Requires replacement.\n- Photo 4: Tailgate display panel showing minor superficial dent.\n\nAdjuster Notes:\nPaintless Dent Repair (PDR) is fully applicable for hood and roof dents, as paint remains unbroken. Windshield replacement is mandatory under standard safety rules."
        },

        # David Chen
        {
            "claim_id": "#2026-30291",
            "filename": "police_theft_report_Chen.pdf",
            "type": "pdf",
            "title": "METROPOLITAN POLICE DEPARTMENT - THEFT/VANDALISM REPORT",
            "content": "Case ID: #2026-30291\nDate: January 18, 2026\nReporting Party: David Chen\nVehicle: 2022 Honda Civic Sport\nReporting Officer: Deputy J. Reynolds\n\nSummary:\nReporting party states his vehicle was parked in the apartment complex garage overnight. On January 18, 2026 at 07:00, he discovered the vehicle's front passenger window smashed. The dashboard center console infotainment screen had been amateurishly pried out and stolen. Additionally, the exhaust system sounded abnormally loud upon startup. Inspection underneath revealed the catalytic converter had been cleanly sawed off and stolen. No suspect information at this time."
        },
        {
            "claim_id": "#2026-30291",
            "filename": "custom_equipment_receipts_Chen.xlsx",
            "type": "excel",
            "columns": ["Item Category", "Item Description", "Store/Provider", "Purchase Date", "Cost"],
            "rows": [
                ["Wheels & Tires", "4x Enkei Sport Premium Wheels & Tires Package", "Elite Custom Auto Sound & Wheels", "2025-08-14", 2400.0],
                ["Infotainment", "Alpine Touchscreen Infotainment Console & Amp", "Elite Custom Auto Sound & Wheels", "2025-08-14", 3500.0]
            ],
            "content": "Receipt: Elite Custom Auto Sound & Wheels (Las Vegas)\nDate: August 14, 2025\nCustomer: David Chen\nPurchased Items:\n- 4x Enkei Sport Premium Wheels & Tires Package: $2,400.00 (Installed)\n- Alpine Touchscreen Infotainment Console & Amplifier System: $3,500.00 (Installed)\nTotal Invoice: $5,900.00\nPayment Method: Visa ending in 4920\nNotes: All custom equipment carries a 12-month shop warranty."
        },
        {
            "claim_id": "#2026-30291",
            "filename": "civic_smashed_window.png",
            "type": "image",
            "content": "Inspection Photo: Smashed passenger window and vandalized console dash screen in David Chen's 2022 Honda Civic Sport."
        },
        {
            "claim_id": "#2026-30291",
            "filename": "inspection_photos_Chen.pdf",
            "type": "pdf",
            "title": "Inspection Photo Log",
            "content": "Claim ID: #2026-30291\nInsured: David Chen\nVehicle: 2022 Honda Civic Sport\nInspector: A. Ramirez, Claims Specialist\n\nPhotos Reviewed:\n- Photo 1: Passenger-side key scratches show rust oxidation in the scratch channels, consistent with damage older than the January 18, 2026 break-in.\n- Photo 2: The police report lists the smashed window, stolen console and cut catalytic converter, but no key scratches."
        },

        # Elena Rostova
        {
            "claim_id": "#2026-55912",
            "filename": "telematics_log_Rostova.pdf",
            "type": "pdf",
            "title": "BMW CONNECTEDDRIVE - TELEMATICS DIAGNOSTIC LOG",
            "content": "Claim ID: #2026-55912\nVehicle: 2020 BMW 330i xDrive\nDate of Incident: January 20, 2026\n\nTime Series Diagnostic Extract:\n- 14:32:05 - Speed: 45 mph. Throttle: 60%. Road Condition: Standing Water.\n- 14:32:08 - Sudden engine RPM drop from 2,400 to 0. Speed: 15 mph. Brake: 80%.\n- 14:32:10 - Engine State: STALLED (Hydraulic lock flag active).\n- 14:32:15 - Ignition Button Press (Starter Attempt 1). Starter Motor Current: High. RPM: 0. Result: FAIL.\n- 14:32:18 - Ignition Button Press (Starter Attempt 2). Starter Motor Current: High. RPM: 0. Result: FAIL.\n- 14:32:22 - Ignition Button Press (Starter Attempt 3). Starter Motor Current: High. RPM: 0. Result: FAIL.\n\nAdjuster Summary:\nTelematics show the vehicle drove into standing water at 45 mph. After the initial stall, the driver attempted to restart the engine 3 times, causing terminal hydro-lock block fracturing."
        },
        {
            "claim_id": "#2026-55912",
            "filename": "engine_diagnostic_report_Rostova.pdf",
            "type": "pdf",
            "title": "CLASSIC AUTO RESTORATION - MECHANIC FINDINGS",
            "content": "Claim ID: #2026-55912\nVehicle: 2020 BMW 330i xDrive\nTechnician: R. Martinez\n\nFindings:\n- Disassembled intake tract: found standing water inside the airbox and charge pipe.\n- Removed spark plugs: water ejected from cylinders 2 and 3 upon manual crank inspection.\n- Internal Check: Connecting rod in cylinder 2 is bent severely. The engine block has a hairline fracture near the starter mount, caused by attempting to compress water (hydraulic lock).\n\nRecommendation:\nComplete replacement of the engine long block assembly. Used engine cost: $9,500. Labor time: 20.0 hours. Water flushed from oil lines mandatory."
        },
        {
            "claim_id": "#2026-55912",
            "filename": "bmw_water_damage.png",
            "type": "image",
            "content": "Inspection Photo: Disassembled BMW 330i engine intake tract showing standing water and bent piston rod diagnostic inspection."
        },

        # Marcus Webb
        {
            "claim_id": "#2026-71845",
            "filename": "police_report_Webb.pdf",
            "type": "pdf",
            "title": "STATE OF TEXAS - POLICE ACCIDENT REPORT",
            "content": "Case ID: #2026-71845\nDate: February 3, 2026\nLocation: I-35E, Dallas, TX\nReporting Officer: Sgt. T. Alvarez\n\nSummary:\nVehicle 1 (2021 Toyota Camry SE, driven by Marcus Webb) was changing lanes on I-35E when it was rear-ended by Vehicle 2, a FastFreight Logistics commercial box truck. Independent witness Carla Nguyen, driving in the adjacent lane, confirmed Vehicle 2 was following too closely for the posted highway speed.\n\nFault Determination:\nThe reporting officer assigns 30% fault to Vehicle 1 (Webb) for an unsafe lane change and 70% fault to Vehicle 2 (the FastFreight Logistics truck driver) for following too closely."
        },
        {
            "claim_id": "#2026-71845",
            "filename": "witness_statement_Webb.pdf",
            "type": "pdf",
            "title": "INDEPENDENT WITNESS STATEMENT",
            "content": "Claim ID: #2026-71845\nWitness: Carla Nguyen (independent witness, adjacent lane)\nDate: February 3, 2026\n\nStatement:\nI was driving next to the Toyota Camry on I-35E. The Camry driver signaled and moved into the lane ahead of the box truck. The box truck was following too closely for highway speed and could not brake in time, rear-ending the Camry."
        },
        {
            "claim_id": "#2026-71845",
            "filename": "dashcam_summary_Webb.pdf",
            "type": "pdf",
            "title": "FASTFREIGHT LOGISTICS - DASH CAMERA ANALYSIS SUMMARY",
            "content": "Claim ID: #2026-71845\nSource: FastFreight Logistics truck dash camera\nAnalyst: Fleet Safety Review Team\n\nFindings:\nDash camera footage shows the Toyota Camry completing its lane change 1.2 seconds before impact. The box truck's recorded speed at the moment of impact was 41 mph. No evasive braking is visible in the 1.2 seconds between the lane change and impact."
        },

        # Tyler Brooks
        {
            "claim_id": "#2026-84410",
            "filename": "loss_statement_Brooks.pdf",
            "type": "pdf",
            "title": "RECORDED INSURED STATEMENT",
            "content": "Claim ID: #2026-84410\nInsured Statement: Tyler Brooks (recorded)\nDate: February 26, 2026\n\nStatement:\nAt approximately 2:40 AM on February 25, 2026, I was driving alone on a rural county road when a deer ran into the road. I swerved to avoid it and struck a utility pole. No one else was around, and I did not call the police because I did not think anyone was hurt and the pole was still standing."
        },
        {
            "claim_id": "#2026-84410",
            "filename": "inspection_photos_Brooks.pdf",
            "type": "pdf",
            "title": "INSPECTION PHOTO LOG",
            "content": "Claim ID: #2026-84410\nInsured: Tyler Brooks\nVehicle: 2019 Dodge Charger R/T\nInspector: A. Ramirez, Claims Specialist\n\nPhotos Reviewed:\n- Photos 1-3: Front-end impact damage consistent with a pole strike -- crushed front bumper, hood deformation, and a bent radiator support.\n- Photo 4: The left rear quarter panel shows rust-through with flaking paint. This damage is not in the line of the front impact and shows no fresh deformation."
        }
]


def seed_claim_documents(vector_store, embedding_engine, seeds=None):
    print("\nSeeding claim-specific dossier files...")

    # 1. Copy generated PNG images to stored_documents
    copy_seeded_images()

    # 2. Compile and index PDFs, Excels, and Images
    seeds = SEED_CLAIM_DOCUMENTS if seeds is None else seeds

    for s in seeds:
        file_path = None
        if s["type"] == "pdf":
            file_path = generate_pdf(s["filename"], s["title"], s["content"])
        elif s["type"] == "excel":
            file_path = generate_excel(s["filename"], s["rows"], s["columns"])
        elif s["type"] == "image":
            file_path = os.path.join(STORED_DOCUMENTS_DIR, s["filename"])
            if not os.path.isfile(file_path):
                # The public demo has descriptions but no generated photos.
                # Serve an honest text document instead of text mislabeled PNG.
                s = {**s, "filename": s["filename"].rsplit(".", 1)[0] + "_description.txt"}
                file_path = None

        file_size = os.path.getsize(file_path) if file_path and os.path.exists(file_path) else len(s["content"])
        file_ext = s["filename"].split(".")[-1].lower()

        vector_store.add_document(
            filename=s["filename"],
            file_type=file_ext,
            file_size=file_size,
            text=s["content"],
            embedding_engine=embedding_engine,
            claim_id=s["claim_id"],
            file_path=file_path
        )
        print(f"   Indexed & seeded high-fidelity {s['filename']} for claim {s['claim_id']}.")

if __name__ == "__main__":
    ingest_all()
