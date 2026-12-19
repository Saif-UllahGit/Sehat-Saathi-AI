
import os

import re
import io
import json
import ssl
import smtplib
import threading

from email.message import EmailMessage
from datetime import datetime, date, timedelta

import streamlit as st
import pandas as pd
from dotenv import load_dotenv

from database.db import initialize_database, get_connection
# Load custom CSS
def load_css():
    try:
        with open("styles.css", "r", encoding="utf-8") as file:
            css = file.read()

        st.markdown(
            f"<style>{css}</style>",
            unsafe_allow_html=True
        )

    except FileNotFoundError:
        st.warning("styles.css file not found!")

load_css()

# =========================================================
# INITIALIZATION
# =========================================================

load_dotenv()
initialize_database()

st.set_page_config(
    page_title="Sehat Saathi AI",
    page_icon="💊",
    layout="wide"
)

st.markdown("""
<style>
.block-container {
    padding-top: 1.5rem;
    padding-bottom: 2rem;
    max-width: 1450px;
}
[data-testid="stMetric"] {
    background: rgba(120,120,120,.07);
    padding: 14px;
    border-radius: 12px;
}
.stButton>button,
.stDownloadButton>button {
    border-radius: 9px;
    font-weight: 600;
}
[data-testid="stTabs"] button {
    font-weight: 600;
}
div[data-testid="stVerticalBlockBorderWrapper"] {
    border-radius: 12px;
}
</style>
""", unsafe_allow_html=True)


# =========================================================
# CONFIGURATION
# =========================================================

GRACE_MINUTES = max(
    0,
    int(os.getenv("GRACE_MINUTES", "1"))
)

TIME_PATTERN = re.compile(
    r"^(?:[01]\d|2[0-3]):[0-5]\d$"
)

# Prevent scheduler and Streamlit reruns from processing
# reminders simultaneously inside this Python process.
REMINDER_LOCK = threading.Lock()


# =========================================================
# GENERAL HELPERS
# =========================================================

def normalize_text(value):
    return " ".join(
        str(value or "").casefold().split()
    )


def normalize_phone(value):
    return re.sub(
        r"\D",
        "",
        str(value or "")
    )


def safe_times(raw):
    values = [
        item.strip()
        for item in raw.split(",")
        if item.strip()
    ]

    if any(
        not TIME_PATTERN.fullmatch(item)
        for item in values
    ):
        raise ValueError(
            "Use 24-hour times such as 08:00, 20:00."
        )

    if len(values) != len(set(values)):
        raise ValueError(
            "Duplicate reminder times are not allowed."
        )

    return values


# =========================================================
def send_email(to_email, subject, body):
    try:
        host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
        port = int(os.getenv("SMTP_PORT", "465"))
        username = os.getenv("SMTP_USERNAME", "").strip()
        password = os.getenv("SMTP_PASSWORD", "").replace(" ", "").strip()
        sender = os.getenv("SMTP_FROM", username).strip()

        if not username or not password or not sender:
            return False, "SMTP settings are missing in .env"

        if port != 465:
            return False, "This function uses SSL. Set SMTP_PORT=465 in .env"

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = to_email
        msg.set_content(body)

        context = ssl.create_default_context()

        with smtplib.SMTP_SSL(
            host,
            port,
            timeout=30,
            context=context
        ) as server:
            server.login(username, password)
            server.send_message(msg)

        return True, "Email sent successfully."

    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)}"

# =========================================================
# REMINDER PROCESSING
# =========================================================

def process_reminders():
    """
    Create today's due events and send notifications.

    Important:
    1. Database connections are short-lived.
    2. Email is sent outside database transactions.
    3. Successful email delivery updates the notification flag.
    4. Unconfirmed is not treated as proof of a missed dose.
    """

    # Another call is already processing reminders.
    if not REMINDER_LOCK.acquire(blocking=False):
        return

    try:
        now = datetime.now()
        today = now.date().isoformat()

        # ---------------------------------------------
        # STEP 1: Read active verified schedules
        # ---------------------------------------------

        with get_connection() as conn:

            rows = conn.execute("""
                SELECT
                    s.id AS schedule_id,
                    s.reminder_time,

                    m.id AS medicine_id,
                    m.medicine_name,
                    m.dosage,

                    p.id AS patient_id,
                    p.name AS patient_name,
                    p.family_email

                FROM schedules s

                JOIN medicines m
                    ON m.id = s.medicine_id

                JOIN patients p
                    ON p.id = m.patient_id

                WHERE
                    s.active = 1
                    AND m.verified = 1

            """).fetchall()

            schedules = [dict(row) for row in rows]

        # ---------------------------------------------
        # STEP 2: Process each schedule
        # ---------------------------------------------

        for row in schedules:

            try:
                due = datetime.strptime(
                    f"{today} {row['reminder_time']}",
                    "%Y-%m-%d %H:%M"
                )

            except (ValueError, TypeError):
                continue

            # Do not create an event before its scheduled time.
            if now < due:
                continue

            # -----------------------------------------
            # STEP 3: Create/read today's dose event
            # -----------------------------------------

            with get_connection() as conn:

                conn.execute("""
                    INSERT OR IGNORE INTO dose_events
                    (
                        schedule_id,
                        scheduled_date,
                        status
                    )
                    VALUES (?, ?, 'Pending')
                """, (
                    row["schedule_id"],
                    today
                ))

                event = conn.execute("""
                    SELECT *
                    FROM dose_events
                    WHERE
                        schedule_id = ?
                        AND scheduled_date = ?
                """, (
                    row["schedule_id"],
                    today
                )).fetchone()

                if event is None:
                    continue

                event = dict(event)

            # Do not send notifications for completed doses.
            if event["status"] in (
                "Taken",
                "Skipped"
            ):
                continue

            # -----------------------------------------
            # STEP 4: Mark dose as Unconfirmed
            # -----------------------------------------

            grace_finished = (
                now >= due + timedelta(
                    minutes=GRACE_MINUTES
                )
            )

            if grace_finished:

                with get_connection() as conn:

                    conn.execute("""
                        UPDATE dose_events
                        SET
                            status = 'Unconfirmed',
                            updated_at = CURRENT_TIMESTAMP
                        WHERE
                            id = ?
                            AND status IN (
                                'Pending',
                                'Unconfirmed'
                            )
                    """, (
                        event["id"],
                    ))

                event["status"] = "Unconfirmed"

            # -----------------------------------------
            # STEP 5: Send initial reminder email
            # -----------------------------------------

            recipient = (
                row["family_email"] or ""
            ).strip()

            if (
                not event["reminder_sent"]
                and recipient
            ):

                subject = (
                    f"Medicine reminder: "
                    f"{row['medicine_name']}"
                )

                body = (
                    f"Medicine reminder for "
                    f"{row['patient_name']}.\n\n"

                    f"Medicine: "
                    f"{row['medicine_name']}\n"

                    f"Dosage recorded: "
                    f"{row['dosage'] or 'Not recorded'}\n"

                    f"Scheduled time: "
                    f"{row['reminder_time']}\n\n"

                    "Please check with the patient and "
                    "confirm whether the dose was taken.\n\n"

                    "Sehat Saathi AI"
                )

                # Email is sent without an open DB transaction.
                ok, detail = send_email(
                    recipient,
                    subject,
                    body
                )

                if ok:

                    with get_connection() as conn:

                        conn.execute("""
                            UPDATE dose_events
                            SET
                                reminder_sent = 1,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE
                                id = ?
                                AND reminder_sent = 0
                        """, (
                            event["id"],
                        ))

            # -----------------------------------------
            # STEP 6: Send family alert after grace
            # -----------------------------------------

            if (
                grace_finished
                and not event["family_alert_sent"]
                and recipient
            ):

                subject = (
                    f"Unconfirmed medicine dose: "
                    f"{row['patient_name']}"
                )

                body = (
                    f"Hello,\n\n"

                    f"The dose below has not yet been "
                    f"confirmed in Sehat Saathi AI.\n\n"

                    f"Patient: {row['patient_name']}\n"

                    f"Medicine: {row['medicine_name']}\n"

                    f"Scheduled time: "
                    f"{row['reminder_time']}\n\n"

                    "Please check with the patient.\n\n"

                    "Important: An unconfirmed dose is not "
                    "proof that the medicine was missed.\n\n"

                    "Sehat Saathi AI"
                )

                # Send outside the database transaction.
                ok, detail = send_email(
                    recipient,
                    subject,
                    body
                )

                if ok:

                    with get_connection() as conn:

                        conn.execute("""
                            UPDATE dose_events
                            SET
                                family_alert_sent = 1,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE
                                id = ?
                                AND family_alert_sent = 0
                        """, (
                            event["id"],
                        ))

    except Exception as exc:
        # Do not crash the complete Streamlit application
        # because one reminder-processing operation failed.
        print(
            "Reminder processing error:",
            type(exc).__name__,
            str(exc)
        )

    finally:
        REMINDER_LOCK.release()


# =========================================================
# SCHEDULER
# =========================================================

@st.cache_resource
def start_scheduler():
    """
    Start one background scheduler per Streamlit process.
    """

    try:
        from apscheduler.schedulers.background import (
            BackgroundScheduler
        )

        scheduler = BackgroundScheduler(
            daemon=True
        )

        scheduler.add_job(
            process_reminders,
            "interval",
            seconds=30,
            id="sehat_saathi_reminders",
            replace_existing=True,
            max_instances=1,
            coalesce=True
        )

        scheduler.start()

        return scheduler

    except ImportError:
        return None

    except Exception as exc:
        print(
            "Scheduler startup error:",
            str(exc)
        )
        return None


scheduler = start_scheduler()

if scheduler is None:

    st.warning(
        "Automatic reminder scheduler is unavailable. "
        "Install APScheduler and restart the application."
    )


# =========================================================
# DATABASE HELPERS
# =========================================================

def get_patients():

    with get_connection() as conn:

        rows = conn.execute("""
            SELECT
                id,
                name,
                age,
                phone,
                family_email
            FROM patients
            ORDER BY name
        """).fetchall()

        return rows


def mark_event(event_id, status):

    if status not in (
        "Taken",
        "Skipped"
    ):
        raise ValueError(
            "Invalid dose status."
        )

    with get_connection() as conn:

        conn.execute("""
            UPDATE dose_events
            SET
                status = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (
            status,
            event_id
        ))


# =========================================================
# PRESCRIPTION ANALYSIS
# =========================================================

def analyze_uploaded_prescription(
    file_bytes,
    mime_type
):

    from agents.prescription_agent import (
        analyze_prescription,
        analyze_prescription_text,
        analyze_prescription_pages
    )

    # ---------------------------------------------
    # TEXT-BASED PDF
    # ---------------------------------------------

    if mime_type == "application/pdf":

        from pypdf import PdfReader

        reader = PdfReader(
            io.BytesIO(file_bytes)
        )

        text = "\n".join(
            page.extract_text() or ""
            for page in reader.pages
        )

        if len(text.strip()) > 80:

            return analyze_prescription_text(
                text[:60000]
            )

        # -----------------------------------------
        # SCANNED PDF FALLBACK
        # -----------------------------------------

        try:

            import fitz

            document = fitz.open(
                stream=file_bytes,
                filetype="pdf"
            )

            if len(document) > 10:

                raise ValueError(
                    "PDF میں 10 سے زیادہ صفحات ہیں۔ "
                    "براہ کرم اسے چھوٹے حصوں میں اپ لوڈ کریں۔"
                )

            page_images = []

            for page in document:

                pix = page.get_pixmap(
                    matrix=fitz.Matrix(1.7, 1.7),
                    alpha=False
                )

                page_images.append(
                    pix.tobytes("png")
                )

            if not page_images:

                raise ValueError(
                    "PDF میں کوئی صفحہ نہیں ملا۔"
                )

            return analyze_prescription_pages(
                page_images
            )

        except ImportError:

            raise ValueError(
                "Scanned PDF کے لیے PyMuPDF درکار ہے۔ "
                "requirements.txt دوبارہ انسٹال کریں۔"
            )

    # ---------------------------------------------
    # IMAGE PRESCRIPTION
    # ---------------------------------------------

    if mime_type.startswith("image/"):

        return analyze_prescription(
            file_bytes,
            mime_type
        )

    raise ValueError(
        "صرف PDF یا تصویر اپ لوڈ کریں۔"
    )


# =========================================================
# HEADER AND DASHBOARD METRICS
# =========================================================

st.title("💊 Sehat Saathi AI")

st.caption(
    "AI-assisted medication management with caregiver verification."
)

st.info(
    "Safety: AI extracts prescription text but does not prescribe "
    "or choose dose times. A caregiver must verify every medicine "
    "and confirm every reminder time."
)

# Process reminders once on the main Streamlit execution.
# The scheduler handles subsequent checks.
process_reminders()

patients = get_patients()

with get_connection() as conn:

    total_medicines = conn.execute("""
        SELECT COUNT(*)
        FROM medicines
        WHERE verified = 1
    """).fetchone()[0]

    total_events = conn.execute("""
        SELECT COUNT(*)
        FROM dose_events
        WHERE scheduled_date = ?
    """, (
        date.today().isoformat(),
    )).fetchone()[0]

    taken_today = conn.execute("""
        SELECT COUNT(*)
        FROM dose_events
        WHERE
            scheduled_date = ?
            AND status = 'Taken'
    """, (
        date.today().isoformat(),
    )).fetchone()[0]

    missed_today = conn.execute("""
        SELECT COUNT(*)
        FROM dose_events
        WHERE
            scheduled_date = ?
            AND status = 'Unconfirmed'
    """, (
        date.today().isoformat(),
    )).fetchone()[0]


c1, c2, c3, c4 = st.columns(4)

c1.metric(
    "Registered Patients",
    len(patients)
)

c2.metric(
    "Verified Medicines",
    total_medicines
)

c3.metric(
    "Today's Scheduled Doses",
    total_events
)

c4.metric(
    "Taken Today",
    taken_today
)


# =========================================================
# APPLICATION TABS
# =========================================================

tabs = st.tabs([
    "Dashboard",
    "Patients",
    "Prescription AI",
    "Medication Schedule",
    "Dose Tracking",
    "Reports"
])


# =========================================================
# TAB 1: DASHBOARD
# =========================================================

with tabs[0]:

    st.subheader("Today's Overview")

    # ---------------------------------------------
    # EMAIL SETTINGS AND TEST
    # ---------------------------------------------

    with st.expander(
        "Family email setup and test",
        expanded=False
    ):

        smtp_ready = all(
            os.getenv(key)
            for key in [
                "SMTP_HOST",
                "SMTP_USERNAME",
                "SMTP_PASSWORD",
                "SMTP_FROM"
            ]
        )

        if smtp_ready:

            st.success(
                "SMTP settings are present in .env. "
                "Send a test email to verify delivery."
            )

        else:

            st.warning(
                "SMTP settings are incomplete. Add "
                "SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD "
                "and SMTP_FROM to .env, then restart the app."
            )

        test_recipient = st.text_input(
            "Test recipient email",
            key="smtp_test_recipient"
        )

        if st.button(
            "Send test family email"
        ):

            if (
                not test_recipient.strip()
                or "@" not in test_recipient
            ):

                st.error(
                    "Enter a valid recipient email address."
                )

            else:

                with st.spinner(
                    "Sending test email..."
                ):

                    ok, detail = send_email(
                        test_recipient.strip(),
                        "Sehat Saathi AI — Email test",
                        (
                            "This is a test email from "
                            "Sehat Saathi AI.\n\n"
                            "Family email notifications "
                            "are configured."
                        )
                    )

                if ok:

                    st.success(
                        "Test email sent successfully. "
                        "Check the recipient inbox and spam folder."
                    )

                else:

                    st.error(
                        f"Test email failed: {detail}"
                    )

    st.metric(
        "Unconfirmed doses",
        missed_today
    )

    if total_events:

        st.progress(
            min(
                taken_today / total_events,
                1.0
            )
        )

        st.caption(
            f"{taken_today} of {total_events} "
            "scheduled doses marked as taken."
        )

    else:

        st.info(
            "No dose events are due yet. "
            "Add verified medicines and schedules."
        )

    # ---------------------------------------------
    # TODAY'S DOSE LIST
    # ---------------------------------------------

    with get_connection() as conn:

        due = conn.execute("""
            SELECT
                e.id,
                p.name AS patient,
                m.medicine_name,
                m.dosage,
                s.reminder_time,
                e.status

            FROM dose_events e

            JOIN schedules s
                ON s.id = e.schedule_id

            JOIN medicines m
                ON m.id = s.medicine_id

            JOIN patients p
                ON p.id = m.patient_id

            WHERE e.scheduled_date = ?

            ORDER BY s.reminder_time

        """, (
            date.today().isoformat(),
        )).fetchall()

    if due:

        st.dataframe(
            [dict(row) for row in due],
            width="stretch",
            hide_index=True
        )

    else:

        st.caption(
            "Today's dose list will appear as scheduled times become due."
        )

    # ---------------------------------------------
    # FAMILY OVERVIEW
    # ---------------------------------------------

    st.markdown(
        "### Family / Caregiver overview"
    )

    with get_connection() as conn:

        family_rows = conn.execute("""
            SELECT
                p.name AS patient,
                p.family_email,

                COUNT(e.id) AS scheduled,

                SUM(
                    CASE
                        WHEN e.status = 'Taken'
                        THEN 1 ELSE 0
                    END
                ) AS taken,

                SUM(
                    CASE
                        WHEN e.status = 'Skipped'
                        THEN 1 ELSE 0
                    END
                ) AS skipped,

                SUM(
                    CASE
                        WHEN e.status = 'Unconfirmed'
                        THEN 1 ELSE 0
                    END
                ) AS unconfirmed

            FROM patients p

            LEFT JOIN medicines m
                ON m.patient_id = p.id
                AND m.verified = 1

            LEFT JOIN schedules s
                ON s.medicine_id = m.id
                AND s.active = 1

            LEFT JOIN dose_events e
                ON e.schedule_id = s.id
                AND e.scheduled_date = ?

            GROUP BY p.id

            ORDER BY p.name

        """, (
            date.today().isoformat(),
        )).fetchall()

    if family_rows:

        st.dataframe(
            [dict(row) for row in family_rows],
            width="stretch",
            hide_index=True
        )

    else:

        st.caption(
            "ابھی کوئی مریض رجسٹر نہیں ہے۔"
        )



# =========================================================
# TAB 2: PATIENT REGISTRATION
# =========================================================

with tabs[1]:

    st.subheader("Register a Patient")

    with st.form("patient_registration", clear_on_submit=True):

        name = st.text_input("Patient full name")

        age = st.number_input(
            "Age",
            min_value=1,
            max_value=120,
            value=26
        )

        phone = st.text_input("Patient phone number")

        family_email = st.text_input(
            "Family/caregiver email (for alerts)"
        )

        submitted = st.form_submit_button("Register Patient")

    if submitted:

        clean_name = name.strip()
        clean_phone = phone.strip()
        clean_email = family_email.strip()

        if not clean_name:
            st.error("Patient name is required.")

        elif not clean_phone or not clean_email:
            st.error(
                "Phone number and family/caregiver email "
                "are required."
            )

        else:
            try:
                with get_connection() as conn:

                    existing = conn.execute(
                        "SELECT * FROM patients"
                    ).fetchall()

                    exact = next(
                        (
                            row for row in existing
                            if normalize_text(row["name"])
                            == normalize_text(clean_name)
                            and normalize_phone(row["phone"])
                            == normalize_phone(clean_phone)
                            and normalize_text(row["family_email"])
                            == normalize_text(clean_email)
                        ),
                        None
                    )

                    email_conflict = next(
                        (
                            row for row in existing
                            if normalize_text(row["family_email"])
                            == normalize_text(clean_email)
                        ),
                        None
                    )

                    phone_conflict = next(
                        (
                            row for row in existing
                            if normalize_phone(row["phone"])
                            == normalize_phone(clean_phone)
                        ),
                        None
                    )

                    if exact:
                        registration_status = (
                            "duplicate",
                            f"Patient is already registered "
                            f"(Patient ID: {exact['id']})."
                        )

                    elif email_conflict or phone_conflict:
                        registration_status = (
                            "conflict",
                            "This phone number or email already "
                            "belongs to another patient. "
                            "Please check the details."
                        )

                    else:
                        conn.execute(
                            """
                            INSERT INTO patients
                            (name, age, phone, family_email)
                            VALUES (?, ?, ?, ?)
                            """,
                            (
                                clean_name,
                                int(age),
                                clean_phone,
                                clean_email
                            )
                        )

                        registration_status = (
                            "success",
                            "Patient registered successfully!"
                        )

                # Connection has now exited its with block.
                status, message = registration_status

                if status == "success":
                    st.success(message)

                elif status == "duplicate":
                    st.error(message)

                else:
                    st.warning(message)

            except Exception as e:
                st.error(
                    f"Registration failed: {type(e).__name__}: {e}"
                )

    # =====================================================
    # PATIENT DIRECTORY - ALWAYS FETCH FRESH DATABASE DATA
    # =====================================================

    st.divider()
    st.subheader("Patient Directory")

    search = st.text_input(
        "Search by patient name or phone",
        key="patient_directory_search"
    )

    try:
        with get_connection() as conn:
            patients_for_directory = conn.execute(
                """
                SELECT id, name, age, phone, family_email, created_at
                FROM patients
                ORDER BY id DESC
                """
            ).fetchall()

        filtered = [
            dict(patient)
            for patient in patients_for_directory
            if (
                search.casefold() in (patient["name"] or "").casefold()
                or search.casefold() in (patient["phone"] or "").casefold()
            )
        ]

        if filtered:
            st.dataframe(
                filtered,
                width="stretch",
                hide_index=True
            )
        else:
            st.info("No matching patients.")

    except Exception as e:
        st.error(
            f"Could not load patient directory: {type(e).__name__}: {e}"
        )


# =========================================================
# TAB 3: PRESCRIPTION AI
# =========================================================

with tabs[2]:

    st.subheader(
        "Upload and Analyze Prescription"
    )

    if not patients:

        st.warning(
            "Register a patient first."
        )

    else:

        patient_map = {
            f"{p['name']} (ID: {p['id']})": p
            for p in patients
        }

        selected_label = st.selectbox(
            "Select the patient this prescription belongs to",
            list(patient_map)
        )

        selected = patient_map[selected_label]

        upload = st.file_uploader(
            "نسخے کی تصویر یا PDF اپ لوڈ کریں "
            "(متن والی اور اسکین شدہ PDF دونوں)",
            type=[
                "png",
                "jpg",
                "jpeg",
                "pdf"
            ],
            key="prescription_upload"
        )

        # -----------------------------------------
        # PRESCRIPTION PREVIEW
        # -----------------------------------------

        if upload:

            with st.expander(
                "اصل نسخہ دیکھیں",
                expanded=True
            ):

                if upload.type.startswith("image/"):

                    st.image(
                        upload.getvalue(),
                        caption="اصل اپ لوڈ شدہ نسخہ",
                        width="stretch"
                    )

                elif upload.type == "application/pdf":

                    try:

                        import fitz

                        preview_doc = fitz.open(
                            stream=upload.getvalue(),
                            filetype="pdf"
                        )

                        for page_index in range(
                            min(5, len(preview_doc))
                        ):

                            page = preview_doc[page_index]

                            st.image(
                                page.get_pixmap(
                                    matrix=fitz.Matrix(
                                        1.1,
                                        1.1
                                    ),
                                    alpha=False
                                ).tobytes("png"),

                                caption=(
                                    f"PDF صفحہ "
                                    f"{page_index + 1}"
                                ),

                                width="stretch"
                            )

                        if len(preview_doc) > 5:

                            st.caption(
                                "پہلے پانچ صفحات دکھائے گئے ہیں؛ "
                                "تجزیے میں زیادہ سے زیادہ دس صفحات شامل ہوں گے۔"
                            )

                    except Exception:

                        st.caption(
                            "PDF preview دستیاب نہیں، "
                            "لیکن آپ تجزیہ جاری رکھ سکتے ہیں۔"
                        )

        # -----------------------------------------
        # ANALYZE PRESCRIPTION
        # -----------------------------------------

        if upload and st.button(
            "Analyze with Gemini AI"
        ):

            try:

                with st.spinner(
                    "Analyzing prescription..."
                ):

                    data = analyze_uploaded_prescription(
                        upload.getvalue(),
                        upload.type
                    )

                st.session_state["rx_data"] = data

                st.session_state["rx_patient_id"] = (
                    selected["id"]
                )

                st.session_state["rx_patient_name"] = (
                    selected["name"]
                )

                st.session_state["rx_patient_age"] = (
                    selected["age"]
                )

                st.session_state.pop(
                    "rx_manual_identity",
                    None
                )

                st.success(
                    "Analysis complete. Review every field below."
                )

                st.rerun()

            except Exception as exc:

                st.error(
                    f"Analysis failed: {exc}"
                )

    # ---------------------------------------------
    # REVIEW EXTRACTED PRESCRIPTION
    # ---------------------------------------------

    if "rx_data" in st.session_state:

        data = st.session_state["rx_data"]

        rx_patient = data.get("patient") or {}

        rx_name = rx_patient.get("name")
        rx_age = rx_patient.get("age")

        db_name = st.session_state[
            "rx_patient_name"
        ]

        db_age = st.session_state[
            "rx_patient_age"
        ]

        st.markdown(
            "#### Patient identity check"
        )

        st.write(
            "Name on prescription:",
            rx_name or "Not detected"
        )

        st.write(
            "Selected patient:",
            db_name
        )

        st.write(
            "Age on prescription:",
            rx_age if rx_age is not None else "Not detected"
        )

        st.write(
            "Age in patient record:",
            db_age if db_age is not None else "Not available"
        )

        normalize = lambda value: (
            " ".join(
                str(value or "").casefold().split()
            )
        )

        name_match = (
            bool(normalize(rx_name))
            and normalize(rx_name) == normalize(db_name)
        )

        try:

            age_match = (
                rx_age is None
                or db_age is None
                or int(str(rx_age).split()[0]) == int(db_age)
            )

        except (ValueError, TypeError):

            age_match = False

        if name_match and age_match:

            identity_ok = True

            st.success(
                "Patient identity matches."
            )

        elif rx_name and not name_match:

            identity_ok = False

            st.error(
                "Patient name mismatch. Select the correct "
                "patient and analyze again."
            )

        elif name_match and not age_match:

            identity_ok = False

            st.error(
                "Patient age mismatch. Check the patient record."
            )

        else:

            st.warning(
                "Patient name was not detected. Compare "
                "the original prescription and patient record."
            )

            identity_ok = st.checkbox(
                "I have manually checked the original "
                "prescription and confirmed the patient.",
                key="rx_manual_identity"
            )

        # -----------------------------------------
        # ADDITIONAL PRESCRIPTION INFORMATION
        # -----------------------------------------

        st.markdown(
            "#### اضافی نسخہ معلومات"
        )

        for section, title in [
            ("doctor", "ڈاکٹر"),
            ("facility", "ہسپتال / کلینک"),
            ("prescription", "نسخے کی معلومات")
        ]:

            values = data.get(section) or {}

            with st.expander(
                title,
                expanded=False
            ):

                if values:

                    st.json(values)

                else:

                    st.caption(
                        "کوئی معلومات نہیں ملیں۔"
                    )

        if data.get("urdu_summary"):

            st.info(
                data["urdu_summary"]
            )

        if data.get("patient_facing_instructions"):

            st.write(
                data["patient_facing_instructions"]
            )

        if data.get("allergies"):

            st.warning(
                f"نسخے میں درج الرجی: {data['allergies']}"
            )

        if data.get("follow_up"):

            st.write(
                "فالو اپ:",
                data["follow_up"]
            )

        if data.get("unclear_information"):

            st.warning(
                "غیر واضح معلومات: "
                + "؛ ".join(
                    map(
                        str,
                        data["unclear_information"]
                    )
                )
            )

        # -----------------------------------------
        # MEDICINE REVIEW
        # -----------------------------------------

        medicines = data.get("medicines") or []

        if not medicines:

            st.warning(
                "No medicines were extracted."
            )

        else:

            st.markdown(
                "#### Review medicine details"
            )

            reviewed = []

            for i, med in enumerate(medicines):

                st.markdown(
                    f"**Medicine {i + 1}**"
                )

                a, b = st.columns(2)

                with a:

                    med_name = st.text_input(
                        "Medicine name",
                        med.get("medicine_name") or "",
                        key=f"rx_name_{i}"
                    )

                    strength = st.text_input(
                        "Strength",
                        med.get("strength") or "",
                        key=f"rx_strength_{i}"
                    )

                    dosage = st.text_input(
                        "Dosage",
                        med.get("dosage") or "",
                        key=f"rx_dosage_{i}"
                    )

                with b:

                    frequency = st.text_input(
                        "Frequency",
                        med.get("frequency") or "",
                        key=f"rx_frequency_{i}"
                    )

                    duration = st.text_input(
                        "Duration",
                        med.get("duration") or "",
                        key=f"rx_duration_{i}"
                    )

                    timing = st.text_input(
                        "Timing written on prescription",
                        med.get("timing") or "",
                        key=f"rx_timing_{i}"
                    )

                    route = st.text_input(
                        "Route (as written)",
                        med.get("route") or "",
                        key=f"rx_route_{i}"
                    )

                    dosage_form = st.text_input(
                        "Dosage form",
                        med.get("dosage_form") or "",
                        key=f"rx_form_{i}"
                    )

                instructions = st.text_area(
                    "Additional instructions (as written)",
                    med.get("instructions") or "",
                    key=f"rx_instructions_{i}"
                )

                reminder_times = st.text_input(
                    "Caregiver-confirmed reminder times "
                    "(24-hour, comma-separated)",

                    placeholder="Example: 08:00, 20:00",

                    key=f"rx_times_{i}"
                )

                checked = st.checkbox(
                    "I checked this medicine against "
                    "the original prescription",

                    key=f"rx_verified_{i}"
                )

                reviewed.append({
                    "medicine_name": med_name.strip(),
                    "strength": strength.strip(),
                    "dosage": dosage.strip(),
                    "frequency": frequency.strip(),
                    "duration": duration.strip(),
                    "timing": timing.strip(),
                    "route": route.strip(),
                    "dosage_form": dosage_form.strip(),
                    "instructions": instructions.strip(),
                    "reminder_times": reminder_times,
                    "verified": checked
                })

            # -------------------------------------
            # SAVE VERIFIED MEDICINES
            # -------------------------------------

            if st.button(
                "Save Verified Medicines and Schedules"
            ):

                if not identity_ok:

                    st.error(
                        "Saving blocked until patient identity is verified."
                    )

                elif not all(
                    medicine["verified"]
                    for medicine in reviewed
                ):

                    st.error(
                        "Please verify every medicine."
                    )

                elif any(
                    not medicine["medicine_name"]
                    for medicine in reviewed
                ):

                    st.error(
                        "Every medicine needs a name."
                    )

                else:

                    try:

                        # Validate all reminder times first.
                        for medicine in reviewed:

                            times = safe_times(
                                medicine["reminder_times"]
                            )

                            if not times:

                                raise ValueError(
                                    "Add at least one caregiver-confirmed "
                                    f"reminder time for "
                                    f"{medicine['medicine_name']}."
                                )

                        patient_id = st.session_state[
                            "rx_patient_id"
                        ]

                        seen_medicines = set()

                        with get_connection() as conn:

                            existing_meds = conn.execute("""
                                SELECT
                                    medicine_name,
                                    strength
                                FROM medicines
                                WHERE patient_id = ?
                            """, (
                                patient_id,
                            )).fetchall()

                            existing_keys = {
                                (
                                    normalize_text(
                                        row["medicine_name"]
                                    ),
                                    normalize_text(
                                        row["strength"]
                                    )
                                )
                                for row in existing_meds
                            }

                            # Check all duplicates before inserting.
                            for medicine in reviewed:

                                med_key = (
                                    normalize_text(
                                        medicine["medicine_name"]
                                    ),
                                    normalize_text(
                                        medicine["strength"]
                                    )
                                )

                                if (
                                    med_key in existing_keys
                                    or med_key in seen_medicines
                                ):

                                    raise ValueError(
                                        f"{medicine['medicine_name']} "
                                        f"({medicine['strength'] or 'strength not recorded'}) "
                                        "is already saved for this patient. "
                                        "Duplicate medicine was not added."
                                    )

                                seen_medicines.add(
                                    med_key
                                )

                            # Insert medicines and their schedules.
                            for medicine in reviewed:

                                cur = conn.execute("""
                                    INSERT INTO medicines
                                    (
                                        patient_id,
                                        medicine_name,
                                        strength,
                                        dosage,
                                        frequency,
                                        duration,
                                        verified,
                                        route,
                                        dosage_form,
                                        instructions,
                                        prescription_timing
                                    )
                                    VALUES (
                                        ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?
                                    )
                                """, (
                                    patient_id,
                                    medicine["medicine_name"],
                                    medicine["strength"],
                                    medicine["dosage"],
                                    medicine["frequency"],
                                    medicine["duration"],
                                    medicine["route"],
                                    medicine["dosage_form"],
                                    medicine["instructions"],
                                    medicine["timing"]
                                ))

                                medicine_id = cur.lastrowid

                                for reminder_time in safe_times(
                                    medicine["reminder_times"]
                                ):

                                    conn.execute("""
                                        INSERT INTO schedules
                                        (
                                            medicine_id,
                                            reminder_time
                                        )
                                        VALUES (?, ?)
                                    """, (
                                        medicine_id,
                                        reminder_time
                                    ))

                        # Clear saved prescription review data.
                        for key in [
                            "rx_data",
                            "rx_patient_id",
                            "rx_patient_name",
                            "rx_patient_age",
                            "rx_manual_identity"
                        ]:

                            st.session_state.pop(
                                key,
                                None
                            )

                        st.success(
                            "Verified medicines and schedules saved."
                        )

                        st.rerun()

                    except Exception as exc:

                        st.error(
                            f"Could not save: {exc}"
                        )


# =========================================================
# TAB 4: MEDICATION SCHEDULE
# =========================================================

with tabs[3]:

    st.subheader(
        "Medication Schedule"
    )

    with get_connection() as conn:

        schedules = conn.execute("""
            SELECT
                s.id,
                p.name AS patient,
                m.medicine_name,
                m.strength,
                m.dosage,
                m.frequency,
                m.route,
                m.dosage_form,
                m.instructions,
                s.reminder_time,
                s.active

            FROM schedules s

            JOIN medicines m
                ON m.id = s.medicine_id

            JOIN patients p
                ON p.id = m.patient_id

            ORDER BY
                p.name,
                s.reminder_time

        """).fetchall()

    if schedules:

        st.dataframe(
            [dict(row) for row in schedules],
            width="stretch",
            hide_index=True
        )

        schedule_ids = {
            (
                f"{row['patient']} — "
                f"{row['medicine_name']} at "
                f"{row['reminder_time']} "
                f"(schedule {row['id']})"
            ): row["id"]

            for row in schedules
        }

        chosen = st.selectbox(
            "Choose a schedule to deactivate",
            ["None"] + list(schedule_ids)
        )

        if (
            chosen != "None"
            and st.button("Deactivate selected schedule")
        ):

            with get_connection() as conn:

                conn.execute("""
                    UPDATE schedules
                    SET active = 0
                    WHERE id = ?
                """, (
                    schedule_ids[chosen],
                ))

            st.success(
                "Schedule deactivated."
            )

            st.rerun()

    else:

        st.info(
            "No schedules have been saved yet."
        )


# =========================================================
# TAB 5: DOSE TRACKING AND URDU VOICE
# =========================================================

with tabs[4]:

    st.subheader(
        "Dose confirmation"
    )

    # Do not call process_reminders() here again.
    # The background scheduler and main app call handle it.

    with get_connection() as conn:

        events = conn.execute("""
            SELECT
                e.id,
                p.name AS patient,
                m.medicine_name,
                m.dosage,
                s.reminder_time,
                e.scheduled_date,
                e.status

            FROM dose_events e

            JOIN schedules s
                ON s.id = e.schedule_id

            JOIN medicines m
                ON m.id = s.medicine_id

            JOIN patients p
                ON p.id = m.patient_id

            WHERE e.scheduled_date = ?

            ORDER BY s.reminder_time

        """, (
            date.today().isoformat(),
        )).fetchall()

    if events:

        for event in events:

            with st.container(border=True):

                st.write(
                    f"**{event['patient']}** — "
                    f"{event['medicine_name']} "
                    f"({event['dosage'] or 'dosage not recorded'})"
                )

                st.caption(
                    f"Scheduled: {event['reminder_time']} "
                    f"| Status: {event['status']}"
                )

                if event["status"] in (
                    "Pending",
                    "Unconfirmed"
                ):

                    left, right = st.columns(2)

                    if left.button(
                        "Mark Taken",
                        key=f"taken_{event['id']}"
                    ):

                        mark_event(
                            event["id"],
                            "Taken"
                        )

                        st.rerun()

                    if right.button(
                        "Mark Skipped",
                        key=f"skipped_{event['id']}"
                    ):

                        mark_event(
                            event["id"],
                            "Skipped"
                        )

                        st.rerun()

    else:

        st.info(
            "No doses are due yet. The scheduler creates "
            "dose records when their scheduled time arrives."
        )

    # ---------------------------------------------
    # URDU VOICE REMINDER
    # ---------------------------------------------

    st.markdown(
        "#### Urdu voice reminder (demo)"
    )

    with get_connection() as conn:

        voice_rows = conn.execute("""
            SELECT
                p.name,
                m.medicine_name,
                m.dosage,
                s.reminder_time

            FROM schedules s

            JOIN medicines m
                ON m.id = s.medicine_id

            JOIN patients p
                ON p.id = m.patient_id

            WHERE
                s.active = 1
                AND m.verified = 1

            ORDER BY
                p.name,
                s.reminder_time

        """).fetchall()

        voice_rows = [
            dict(row)
            for row in voice_rows
        ]

    voice_options = {
        (
            f"{row['name']} — "
            f"{row['medicine_name']} — "
            f"{row['reminder_time']}"
        ): row

        for row in voice_rows
    }

    voice_choice = st.selectbox(
        "Select a saved reminder for Urdu voice",
        ["Sample reminder"] + list(voice_options)
    )

    if st.button(
        "Generate Urdu voice reminder"
    ):

        try:

            from gtts import gTTS

            if voice_choice == "Sample reminder":

                audio_text = (
                    "براہ کرم اپنی دوا لینے کا وقت چیک کریں۔ "
                    "دوا لینے کے بعد ایپ میں تصدیق کریں۔"
                )

            else:

                row = voice_options[
                    voice_choice
                ]

                audio_text = (
                    f"السلام علیکم {row['name']}۔ "
                    f"آپ کی دوا {row['medicine_name']} "
                    f"لینے کا مقررہ وقت "
                    f"{row['reminder_time']} ہے۔ "
                    "براہ کرم اپنے ڈاکٹر کی ہدایت کے مطابق "
                    "دوا لیں اور لینے کے بعد ایپ میں تصدیق کریں۔"
                )

            audio = gTTS(
                text=audio_text,
                lang="ur",
                slow=False
            )

            buffer = io.BytesIO()

            audio.write_to_fp(
                buffer
            )

            audio_bytes = buffer.getvalue()

            st.audio(
                audio_bytes,
                format="audio/mp3"
            )

            st.download_button(
                "Download Urdu reminder audio",
                audio_bytes,
                file_name="sehat_saathi_urdu_reminder.mp3",
                mime="audio/mpeg"
            )

        except Exception as exc:

            st.error(
                f"Voice generation failed: {exc}. "
                "Check internet connection and gTTS installation."
            )


# =========================================================
# TAB 6: REPORTS
# =========================================================

with tabs[5]:

    st.subheader(
        "Medication adherence reports"
    )

    start_date = st.date_input(
        "From date",
        value=date.today() - timedelta(days=7)
    )

    end_date = st.date_input(
        "To date",
        value=date.today()
    )

    if start_date > end_date:

        st.error(
            "Start date must be before end date."
        )

    else:

        with get_connection() as conn:

            report = conn.execute("""
                SELECT
                    p.name AS patient,
                    m.medicine_name,

                    COUNT(*) AS scheduled,

                    SUM(
                        CASE
                            WHEN e.status = 'Taken'
                            THEN 1 ELSE 0
                        END
                    ) AS taken,

                    SUM(
                        CASE
                            WHEN e.status = 'Skipped'
                            THEN 1 ELSE 0
                        END
                    ) AS skipped,

                    SUM(
                        CASE
                            WHEN e.status = 'Unconfirmed'
                            THEN 1 ELSE 0
                        END
                    ) AS unconfirmed,

                    SUM(
                        CASE
                            WHEN e.status = 'Pending'
                            THEN 1 ELSE 0
                        END
                    ) AS pending

                FROM dose_events e

                JOIN schedules s
                    ON s.id = e.schedule_id

                JOIN medicines m
                    ON m.id = s.medicine_id

                JOIN patients p
                    ON p.id = m.patient_id

                WHERE
                    e.scheduled_date BETWEEN ? AND ?

                GROUP BY
                    p.id,
                    m.id

                ORDER BY
                    p.name,
                    m.medicine_name

            """, (
                start_date.isoformat(),
                end_date.isoformat()
            )).fetchall()

        if report:

            rows = [
                dict(row)
                for row in report
            ]

            for row in rows:

                row["adherence_percent"] = round(
                    (
                        row["taken"]
                        / row["scheduled"]
                    ) * 100,
                    1
                ) if row["scheduled"] else 0

            st.dataframe(
                rows,
                width="stretch",
                hide_index=True
            )

            csv_data = (
                pd.DataFrame(rows)
                .to_csv(index=False)
                .encode("utf-8")
            )

            st.download_button(
                "Download report CSV",
                csv_data,
                "sehat_saathi_adherence.csv",
                "text/csv"
            )

        else:

            st.info(
                "No dose history is available for this date range."
            )


# =========================================================
# FOOTER
# =========================================================

st.divider()

st.caption(
    "Hackathon prototype only. Keep this app running for its "
    "local scheduler. A dose left unconfirmed is not proof "
    "that it was missed. This application does not replace "
    "advice from a doctor or pharmacist."
)
