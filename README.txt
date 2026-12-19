# Sehat Saathi AI — Complete Hackathon Prototype

## Features
- Patient registration and caregiver email
- Gemini AI extraction from prescription images, text PDFs, and scanned PDFs
- Structured patient, doctor, facility, prescription, medicine, allergy and follow-up fields
- Urdu summary and patient-facing instructions where supported by source text
- Caregiver review, patient identity check, and per-medicine verification
- Caregiver-entered reminder times (24-hour format); AI never invents clock times
- SQLite medication schedules and dose history
- Local APScheduler reminders and optional SMTP family email alerts
- Taken / Skipped / Unconfirmed dose tracking; unconfirmed doses can later be confirmed
- Urdu voice audio generation for selected saved reminders (requires internet)
- Family/caregiver overview, adherence reports, CSV export
- Responsive Streamlit layout and dashboard styling

## Install on Windows PowerShell
From the folder containing this README:
```powershell
python -m pip install -r requirements.txt
```
Copy `.env.example` to `.env`, add your Gemini API key, and optionally configure SMTP.
Never share your `.env` file or API key.

Run:
```powershell
python -m streamlit run app.py
```
Open `http://localhost:8501`.

## Important database instructions
The database is `database/sehat_saathi.db`. Before replacing code in an existing project,
close Streamlit and make a backup copy of this database. The updated code uses additive
SQLite migrations to add medicine detail columns. Do not delete your existing database.
This ZIP does not contain a database file.

## Scanned PDF support
Text PDFs are extracted with pypdf and sent to Gemini. If a PDF has no selectable text,
PyMuPDF renders up to 10 pages and Gemini Vision analyzes the page images. No separate
Tesseract installation is required. Very large or poor-quality scans may still need manual review.

## Safety and limitations
- AI extraction is not a diagnosis, prescription, or clinical decision.
- AI must not guess missing medicine names, strengths, doses, frequency, duration or timing.
- Caregiver must compare the original document and verify every medicine.
- Patient identity mismatches block saving. If name is not detected, manual identity confirmation is required.
- Reminder times must be entered and confirmed by a caregiver; frequency is never converted automatically into clock times.
- Unconfirmed means no confirmation was recorded; it does not prove a dose was missed or not taken.
- Email and audio are prototype functions. Email needs valid SMTP settings. gTTS needs internet.
- Local reminders only run while the Streamlit server process is running; this is not a clinical-grade notification service.
- Scanned handwriting, low-resolution images and Urdu/English mixed text may be misread. Always review.
