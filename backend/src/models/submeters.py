from psycopg.types.json import Jsonb


STREAM_SUMMARY = "id, name, run_id, window_start, window_end, created_at"
READING_SUMMARY = "id, reading_id, start_slot, end_slot, total_kwh, updated_at"
SHEET_SUMMARY = (
    "id, stream_id, window_start, window_end, state, locked_windows, carry, "
    "settlement_kwh, created_at, closed_at"
)


def stream_by_name(conn, name):
    return conn.execute(
        f"SELECT {STREAM_SUMMARY} FROM submeter_streams WHERE name=%s", (name,)
    ).fetchone()


def insert_stream(conn, name, run_id, window_start, window_end, actor_id):
    """Create a stream, or return the existing one with the same name."""
    created = conn.execute(
        f"""INSERT INTO submeter_streams(id,name,run_id,window_start,window_end,created_by)
        VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(name) DO NOTHING RETURNING {STREAM_SUMMARY}""",
        (uuid4(), name, run_id, window_start, window_end, actor_id),
    ).fetchone()
    if created:
        return created, True
    return conn.execute(f"SELECT {STREAM_SUMMARY} FROM submeter_streams WHERE name=%s", (name,)).fetchone(), False


def stream(conn, stream_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(f"SELECT {STREAM_SUMMARY} FROM submeter_streams WHERE id=%s{suffix}", (stream_id,)).fetchone()


def streams(conn, limit, offset):
    return conn.execute(
        f"SELECT {STREAM_SUMMARY} FROM submeter_streams ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def readings(conn, stream_id):
    return conn.execute(
        f"SELECT {READING_SUMMARY} FROM submeter_readings WHERE stream_id=%s "
        f"ORDER BY start_slot, end_slot, reading_id",
        (stream_id,),
    ).fetchall()


def delete_reading(conn, stream_id, reading_id):
    return conn.execute(
        "DELETE FROM submeter_readings WHERE stream_id=%s AND reading_id=%s RETURNING reading_id",
        (stream_id, reading_id),
    ).fetchone()


def reading(conn, stream_id, reading_id):
    return conn.execute(
        f"SELECT {READING_SUMMARY} FROM submeter_readings WHERE stream_id=%s AND reading_id=%s",
        (stream_id, reading_id),
    ).fetchone()


def upsert_reading(conn, stream_id, data, actor_id):
    return conn.execute(
        f"""INSERT INTO submeter_readings(id,stream_id,reading_id,start_slot,end_slot,total_kwh,created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (stream_id, reading_id) DO UPDATE
        SET start_slot=EXCLUDED.start_slot, end_slot=EXCLUDED.end_slot,
            total_kwh=EXCLUDED.total_kwh, updated_at=now()
        RETURNING {READING_SUMMARY}""",
        (uuid4(), stream_id, data.reading_id, data.start_slot, data.end_slot, data.total_kwh, actor_id),
    ).fetchone()


def sheets(conn, stream_id):
    return conn.execute(
        f"SELECT {SHEET_SUMMARY} FROM shift_sheets WHERE stream_id=%s "
        f"ORDER BY window_start, created_at, id",
        (stream_id,),
    ).fetchall()


def sheet(conn, sheet_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(f"SELECT {SHEET_SUMMARY} FROM shift_sheets WHERE id=%s{suffix}", (sheet_id,)).fetchone()


def open_sheet(conn, stream_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SHEET_SUMMARY} FROM shift_sheets WHERE stream_id=%s AND state='open' "
        f"ORDER BY window_start, created_at LIMIT 1{suffix}",
        (stream_id,),
    ).fetchone()


def insert_sheet(conn, stream_id, window_start, window_end, carry, actor_id):
    return conn.execute(
        f"""INSERT INTO shift_sheets(id,stream_id,window_start,window_end,carry,created_by)
        VALUES (%s,%s,%s,%s,%s,%s) RETURNING {SHEET_SUMMARY}""",
        (uuid4(), stream_id, window_start, window_end, Jsonb(carry), actor_id),
    ).fetchone()


def close_sheet(conn, sheet_id, locked_windows, settlement, carry, actor_id):
    """Freeze the sheet together with the carry its settlement includes."""
    return conn.execute(
        """UPDATE shift_sheets SET state='closed', locked_windows=%s, carry=%s,
        settlement_kwh=%s, closed_by=%s, closed_at=now(), updated_at=now()
        WHERE id=%s AND state='open' RETURNING id""",
        (Jsonb(locked_windows), Jsonb(carry), float(settlement), actor_id, sheet_id),
    ).fetchone()


def save_carry(conn, sheet_id, carry):
    return conn.execute(
        "UPDATE shift_sheets SET carry=%s, updated_at=now() WHERE id=%s AND state='open' RETURNING id",
        (Jsonb(carry), sheet_id),
    ).fetchone()
