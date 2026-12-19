
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent / "sehat_saathi.db"


def get_connection():
    conn = sqlite3.connect(
        DB_PATH,
        timeout=30,
        check_same_thread=False
    )

    conn.row_factory = sqlite3.Row

    # Wait up to 30 seconds if another operation locks the database
    conn.execute("PRAGMA busy_timeout = 30000")

    # Enable foreign key protection
    conn.execute("PRAGMA foreign_keys = ON")

    return conn


def initialize_database():
    with get_connection() as conn:

        # Enable WAL mode for better concurrent read/write handling
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")

        conn.executescript("""
        CREATE TABLE IF NOT EXISTS patients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            age INTEGER,
            phone TEXT,
            family_email TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS medicines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id INTEGER NOT NULL,
            medicine_name TEXT NOT NULL,
            strength TEXT,
            dosage TEXT,
            frequency TEXT,
            duration TEXT,
            verified INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            route TEXT,
            dosage_form TEXT,
            instructions TEXT,
            prescription_timing TEXT,
            FOREIGN KEY (patient_id) REFERENCES patients(id)
        );

        CREATE TABLE IF NOT EXISTS schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            medicine_id INTEGER NOT NULL,
            reminder_time TEXT NOT NULL,
            active INTEGER DEFAULT 1,
            FOREIGN KEY (medicine_id) REFERENCES medicines(id)
        );

        CREATE TABLE IF NOT EXISTS dose_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            schedule_id INTEGER NOT NULL,
            scheduled_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Pending',
            reminder_sent INTEGER DEFAULT 0,
            family_alert_sent INTEGER DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(schedule_id, scheduled_date),
            FOREIGN KEY (schedule_id) REFERENCES schedules(id)
        );
        """)

        # Safe additive migrations - existing records are preserved
        migrations = {
            "patients": {
                "family_email": "TEXT"
            },
            "medicines": {
                "created_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
                "route": "TEXT",
                "dosage_form": "TEXT",
                "instructions": "TEXT",
                "prescription_timing": "TEXT"
            },
            "dose_events": {
                "reminder_sent": "INTEGER DEFAULT 0",
                "family_alert_sent": "INTEGER DEFAULT 0",
                "updated_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
            }
        }

        for table, columns in migrations.items():

            existing = {
                row["name"]
                for row in conn.execute(
                    f"PRAGMA table_info({table})"
                )
            }

            for column, definition in columns.items():

                if column not in existing:
                    conn.execute(
                        f"ALTER TABLE {table} "
                        f"ADD COLUMN {column} {definition}"
                    )

        conn.commit()
