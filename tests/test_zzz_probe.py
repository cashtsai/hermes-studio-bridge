import _isolation  # noqa: F401
import os, sqlite3, unittest
import bridge

class Probe(unittest.TestCase):
    def test_dump(self):
        con = sqlite3.connect(bridge.CANON_DB)
        try:
            rows = con.execute(
                "SELECT session, type, external_id FROM event_log "
                "WHERE type='turn' ORDER BY id").fetchall()
        finally:
            con.close()
        print("TURN ROWS:", rows[:20], "count", len(rows))
