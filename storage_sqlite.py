"""
Capa de persistencia atómica en SQLite (WAL) para InstaLeads.
Reemplaza las escrituras directas sobre leads.json y campaigns.json,
auto-migrando los JSON existentes en el primer arranque.
"""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_FILE = DATA_DIR / "instaleads.db"
LEGACY_LEADS_FILE = DATA_DIR / "leads.json"
LEGACY_CAMPAIGNS_FILE = DATA_DIR / "campaigns.json"

_db_lock = threading.RLock()
_initialized = False


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_FILE), timeout=15.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db() -> None:
    global _initialized
    with _db_lock:
        if _initialized:
            return
        with _connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leads (
                    osm_id TEXT PRIMARY KEY,
                    nombre_norm TEXT,
                    ciudad_norm TEXT,
                    data_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS campaigns (
                    id TEXT PRIMARY KEY,
                    created_at TEXT,
                    data_json TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_ciudad_norm ON leads(ciudad_norm)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_nombre_norm ON leads(nombre_norm)")

            # Auto-migración desde JSON legacy si la tabla está vacía
            lead_count = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
            if lead_count == 0 and LEGACY_LEADS_FILE.exists():
                try:
                    legacy_leads = json.loads(LEGACY_LEADS_FILE.read_text(encoding="utf-8"))
                    if isinstance(legacy_leads, list) and legacy_leads:
                        now_iso = datetime.now(timezone.utc).isoformat()
                        rows = []
                        for idx, l in enumerate(legacy_leads):
                            if not isinstance(l, dict):
                                continue
                            oid = str(l.get("osm_id") or f"legacy_{idx}")
                            rows.append((
                                oid,
                                str(l.get("nombre") or "").lower().strip(),
                                str(l.get("ciudad") or "").lower().strip(),
                                json.dumps(l, ensure_ascii=False),
                                now_iso,
                            ))
                        conn.executemany(
                            "INSERT OR REPLACE INTO leads (osm_id, nombre_norm, ciudad_norm, data_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                            rows,
                        )
                        print(f"[SQLite] ✓ Migrados {len(rows)} leads desde data/leads.json a data/instaleads.db")
                except Exception as e:
                    print(f"[SQLite Migration Warning - leads] {e}")

            camp_count = conn.execute("SELECT COUNT(*) FROM campaigns").fetchone()[0]
            if camp_count == 0 and LEGACY_CAMPAIGNS_FILE.exists():
                try:
                    legacy_camps = json.loads(LEGACY_CAMPAIGNS_FILE.read_text(encoding="utf-8"))
                    if isinstance(legacy_camps, list) and legacy_camps:
                        rows = []
                        for idx, c in enumerate(legacy_camps):
                            if not isinstance(c, dict):
                                continue
                            cid = str(c.get("id") or f"camp_legacy_{idx}")
                            rows.append((
                                cid,
                                str(c.get("created_at") or ""),
                                json.dumps(c, ensure_ascii=False),
                            ))
                        conn.executemany(
                            "INSERT OR REPLACE INTO campaigns (id, created_at, data_json) VALUES (?, ?, ?)",
                            rows,
                        )
                        print(f"[SQLite] ✓ Migradas {len(rows)} campañas desde data/campaigns.json a data/instaleads.db")
                except Exception as e:
                    print(f"[SQLite Migration Warning - campaigns] {e}")

        _initialized = True


def leer_leads_db() -> List[Dict[str, Any]]:
    init_db()
    with _db_lock:
        try:
            with _connect() as conn:
                rows = conn.execute("SELECT data_json FROM leads").fetchall()
                return [json.loads(r[0]) for r in rows]
        except Exception as e:
            print(f"[SQLite Read Error - leads] {e}")
            return []


def obtener_lead_db(osm_id: str) -> Optional[Dict[str, Any]]:
    """Obtiene un único lead por osm_id sin cargar toda la tabla."""
    init_db()
    with _db_lock:
        try:
            with _connect() as conn:
                row = conn.execute(
                    "SELECT data_json FROM leads WHERE osm_id = ?",
                    (str(osm_id),),
                ).fetchone()
                return json.loads(row[0]) if row else None
        except Exception as e:
            print(f"[SQLite Read Error - lead {osm_id}] {e}")
            return None


def upsert_lead_db(lead: Dict[str, Any]) -> None:
    """Inserta o actualiza un único lead de forma atómica sin reescribir toda la tabla."""
    init_db()
    oid = str(lead.get("osm_id") or "").strip()
    if not oid:
        raise ValueError("El lead debe tener osm_id para hacer upsert.")
    now_iso = datetime.now(timezone.utc).isoformat()
    with _db_lock:
        with _connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO leads (osm_id, nombre_norm, ciudad_norm, data_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                (
                    oid,
                    str(lead.get("nombre") or "").lower().strip(),
                    str(lead.get("ciudad") or "").lower().strip(),
                    json.dumps(lead, ensure_ascii=False),
                    now_iso,
                ),
            )


def guardar_leads_db(leads: List[Dict[str, Any]]) -> None:
    init_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    with _db_lock:
        with _connect() as conn:
            conn.execute("DELETE FROM leads")
            rows = []
            for idx, l in enumerate(leads):
                if not isinstance(l, dict):
                    continue
                oid = str(l.get("osm_id") or f"lead_{idx}")
                rows.append((
                    oid,
                    str(l.get("nombre") or "").lower().strip(),
                    str(l.get("ciudad") or "").lower().strip(),
                    json.dumps(l, ensure_ascii=False),
                    now_iso,
                ))
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO leads (osm_id, nombre_norm, ciudad_norm, data_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )


def leer_campanas_db() -> List[Dict[str, Any]]:
    init_db()
    with _db_lock:
        try:
            with _connect() as conn:
                rows = conn.execute("SELECT data_json FROM campaigns ORDER BY created_at DESC").fetchall()
                return [json.loads(r[0]) for r in rows]
        except Exception as e:
            print(f"[SQLite Read Error - campaigns] {e}")
            return []


def guardar_campanas_db(campanas: List[Dict[str, Any]]) -> None:
    init_db()
    with _db_lock:
        with _connect() as conn:
            conn.execute("DELETE FROM campaigns")
            rows = []
            for idx, c in enumerate(campanas):
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or f"camp_{idx}")
                rows.append((
                    cid,
                    str(c.get("created_at") or ""),
                    json.dumps(c, ensure_ascii=False),
                ))
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO campaigns (id, created_at, data_json) VALUES (?, ?, ?)",
                    rows,
                )
