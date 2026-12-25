# /// script
# requires-python = ">=3.11"
# dependencies = ["pytest"]
# ///
"""Run with: uv run --with pytest pytest -q"""
import datetime as dt
import json
import pathlib
import sqlite3
import zipfile

import pytest

import dbmailbackup as m

SCHEMA = """
CREATE TABLE person (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, photo BLOB,
                     score REAL, shout TEXT GENERATED ALWAYS AS (upper(name)) VIRTUAL);
CREATE TABLE note (person_id INTEGER REFERENCES person(id), body TEXT) ;
CREATE TABLE secret (token TEXT);
CREATE INDEX note_person ON note(person_id);
CREATE INDEX secret_token ON secret(token);
CREATE VIEW loud AS SELECT shout FROM person;
CREATE TABLE audit (what TEXT);
CREATE TRIGGER person_added AFTER INSERT ON person BEGIN INSERT INTO audit VALUES ('added ' || new.name); END;
CREATE VIRTUAL TABLE place USING rtree(id, minx, maxx, miny, maxy);
CREATE TABLE plain (k TEXT PRIMARY KEY, v) WITHOUT ROWID;
CREATE VIRTUAL TABLE words USING fts5(header, body);
"""


def make_db(path: pathlib.Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.execute("INSERT INTO person (name, photo, score) VALUES ('Áine', ?, 1.5)", (bytes(range(256)),))
    con.execute("INSERT INTO person (name, photo, score) VALUES ('Bríd', NULL, ?)", (float("inf"),))
    con.execute("DELETE FROM person WHERE name = 'Bríd'")            # the counter remembers 2
    con.execute("INSERT INTO note VALUES (1, 'line one\nline \"two\"')")
    con.execute("INSERT INTO secret VALUES ('do-not-send')")
    con.execute("INSERT INTO place VALUES (7, 1.5, 2.5, -8.5, -8.25)")
    con.executemany("INSERT INTO plain VALUES (?, ?)", [("a", 1), ("b", 2.25), ("c", None)])
    con.execute("INSERT INTO note (rowid, person_id, body) VALUES (10, 1, 'joined by rowid')")
    con.execute("INSERT INTO words (rowid, header, body) VALUES (42, 'Torts', 'negligence and duty')")
    con.commit()
    con.close()


def settings(tmp: pathlib.Path) -> pathlib.Path:
    (tmp / "data").mkdir()
    make_db(tmp / "data" / "app.sqlite3")
    f = tmp / "backup.json"
    f.write_text(json.dumps({"project": "Test Project", "recipients": ["a@example.com"], "zip-password": "pw 1",
                             "from-email": "x@example.com", "send-at-utc": "04:30",
                             "databases": [{"file": "data/app.sqlite3", "skip-tables": ["secret"]}]}))
    return f


def test_backup_restores_every_row(tmp_path):
    f = settings(tmp_path)
    assert m.send(f, save_to=tmp_path / "out", say=lambda s: None) == 0
    zipped = next((tmp_path / "out").glob("*.zip"))
    text = (tmp_path / "out" / (zipped.name + ".txt")).read_text()
    assert "restore test passed" in text and "secret: not copied" in text and "PROBLEM" not in text
    with zipfile.ZipFile(zipped) as z:                        # the standard library opens it, with the password
        doc = json.loads(z.read(z.namelist()[0], pwd=b"pw 1"))
    assert "do-not-send" not in json.dumps(doc) and "secret" not in doc["tables"]      # its rows are not there
    assert m.restore(zipped, tmp_path / "back", "pw 1") == 0
    con = sqlite3.connect(tmp_path / "back" / "app.sqlite3")
    assert con.execute("SELECT name, photo, score, shout FROM person").fetchall() == [
        ("Áine", bytes(range(256)), 1.5, "ÁINE")]
    assert con.execute("SELECT count(*) FROM secret").fetchone() == (0,)       # left out: the table is there, empty
    assert con.execute("SELECT * FROM audit").fetchall() == [("added Áine",), ("added Bríd",)]   # no trigger re-ran
    assert con.execute("SELECT seq FROM sqlite_sequence WHERE name = 'person'").fetchone() == (2,)
    con.execute("INSERT INTO person (name) VALUES ('Cáit')")                    # numbering carries on
    assert con.execute("SELECT id FROM person WHERE name = 'Cáit'").fetchone() == (3,)
    assert con.execute("SELECT * FROM place").fetchall() == [(7, 1.5, 2.5, -8.5, -8.25)]
    assert con.execute("SELECT * FROM loud").fetchall()
    assert sorted(con.execute("SELECT * FROM plain").fetchall()) == [("a", 1), ("b", 2.25), ("c", None)]
    assert con.execute("SELECT rowid FROM note WHERE body = 'joined by rowid'").fetchone() == (10,)
    assert con.execute("SELECT rowid, header FROM words WHERE words MATCH 'duty'").fetchall() == [(42, "Torts")]


def test_a_table_this_sqlite_cannot_read_is_reported_not_failed(tmp_path):
    """A virtual table whose extension is missing here (sqlite-vec's vec0, say) is
    listed as not copied, and the restore test of everything else still passes."""
    f = settings(tmp_path)
    con = sqlite3.connect(tmp_path / "data" / "app.sqlite3")
    con.execute("PRAGMA writable_schema = ON")
    con.execute("INSERT INTO sqlite_master VALUES ('table', 'vecs', 'vecs', 0,"
                " 'CREATE VIRTUAL TABLE vecs USING nosuchmodule(embedding)')")
    con.commit()
    con.close()
    assert m.send(f, save_to=tmp_path / "out", say=lambda s: None) == 0
    text = next((tmp_path / "out").glob("*.txt")).read_text()
    assert "vecs: not copied (this machine's SQLite cannot read it" in text
    assert "restore test passed" in text and "PROBLEM" not in text


def test_wrong_password_is_refused(tmp_path):
    f = settings(tmp_path)
    m.send(f, save_to=tmp_path / "out", say=lambda s: None)
    zipped = next((tmp_path / "out").glob("*.zip"))
    with zipfile.ZipFile(zipped) as z:
        try:
            z.read(z.namelist()[0], pwd=b"wrong")
            assert False, "opened with the wrong password"
        except RuntimeError:
            pass


def test_too_big_for_email_is_not_attached(tmp_path):
    f = settings(tmp_path)
    s = json.loads(f.read_text())
    s["max-email-mb"] = 0.0001
    f.write_text(json.dumps(s))
    assert m.send(f, save_to=tmp_path / "out", say=lambda s: None) == 1
    text = next((tmp_path / "out").glob("*.txt")).read_text()
    assert "PROBLEM" in text and "Nothing is attached" in text


def test_databases_too_big_for_one_email_go_in_parts(tmp_path, monkeypatch):
    """Real AI Dating, 2026-12-17: past 9 MB the daily email carried nothing at all, for a week."""
    import os
    f = settings(tmp_path)
    for book in ("one", "two", "three"):
        (tmp_path / "data" / "books" / book).mkdir(parents=True)
        con = sqlite3.connect(tmp_path / "data" / "books" / book / "data.sqlite3")
        con.execute("CREATE TABLE fact (raw BLOB)"); con.execute("INSERT INTO fact VALUES (?)", (os.urandom(300_000),))
        con.commit(); con.close()
    s = json.loads(f.read_text())
    s["max-email-mb"] = 0.7
    s["databases"].append({"file": "data/books/*/data.sqlite3"})
    f.write_text(json.dumps(s))
    sent, said = [], []
    monkeypatch.setattr(m, "send_mail", lambda key, st, subject, text, att: sent.append((subject, att.name, att.read_bytes())))
    assert m.send(f, brevo_key="k", say=said.append) == 0
    assert len(sent) == 2 and "part 1 of 2" in sent[0][0] and "PROBLEM" not in sent[0][0]
    for _, name, body in sent:
        assert len(body) <= 700_000
        (tmp_path / name).write_bytes(body)
        assert m.restore(tmp_path / name, tmp_path / "back", "pw 1") == 0
    assert sorted(p.name for p in (tmp_path / "back").glob("*.sqlite3")) == [
        "app.sqlite3", "one-data.sqlite3", "three-data.sqlite3", "two-data.sqlite3"]     # every one, in one part or another
    texts = []
    monkeypatch.setattr(m, "send_mail", lambda key, st, subject, text, att: texts.append((text, att)))
    assert m.send(f, brevo_key="k", say=said.append) == 0
    assert len(texts) == 1 and texts[0][1] is None and "-1.zip, " in texts[0][0]          # no change: both parts named
    # One database too big for any email is named, and the others still go.
    s["max-email-mb"] = 0.2
    f.write_text(json.dumps(s))
    assert m.send(f, save_to=tmp_path / "out", say=said.append) == 1
    text = next((tmp_path / "out").glob("*.txt")).read_text()
    assert "PROBLEM" in text and "NOT in this backup" in text and "Attached: " in text


def test_due_once_a_day_after_the_time(tmp_path):
    f = settings(tmp_path)
    at = lambda h, mi: dt.datetime(2026, 10, 26, h, mi, tzinfo=dt.timezone.utc)
    assert not m.due(f, at(4, 29)) and m.due(f, at(4, 30))
    m._state_file(f).write_text("2026-10-26")
    assert not m.due(f, at(23, 0))
    assert m.due(f, dt.datetime(2026, 10, 27, 5, 0, tzinfo=dt.timezone.utc))


def test_files_go_once_in_parts_that_fit(tmp_path, monkeypatch):
    f = settings(tmp_path)
    photos = tmp_path / "data" / "photos"
    for i in range(5):
        (photos / str(i)).mkdir(parents=True)
        (photos / str(i) / "display.jpg").write_bytes(bytes([i]) * 300_000)
        (photos / str(i) / "original.jpg").write_bytes(b"x" * 5_000_000)
    s = json.loads(f.read_text())
    s.update({"max-email-mb": 1, "folders": [{"path": "data/photos", "include": ["*/display.jpg"]}]})
    f.write_text(json.dumps(s))
    sent = []
    monkeypatch.setattr(m, "send_mail", lambda key, st, subject, text, att: sent.append((subject, att.read_bytes())))
    assert m.send_files(f, brevo_key="k", say=lambda s: None) == 0
    assert len(sent) == 3 and "part 1 of 3" in sent[0][0]           # 750 KB of room each: two photos per email
    assert m.send_files(f, brevo_key="k", say=lambda s: None) == 0 and len(sent) == 3   # nothing new
    (photos / "4" / "display.jpg").write_bytes(b"changed" * 50_000)
    m.send_files(f, brevo_key="k", say=lambda s: None)
    assert len(sent) == 4                                            # only the changed one
    (tmp_path / "last.zip").write_bytes(sent[-1][1])
    m.restore(tmp_path / "last.zip", tmp_path / "back", "pw 1")
    assert (tmp_path / "back" / "photos" / "4" / "display.jpg").read_bytes() == b"changed" * 50_000


def test_daily_sends_once_a_day(tmp_path, monkeypatch):
    f = settings(tmp_path)
    s = json.loads(f.read_text())
    s.update({"send-at-utc": "00:00", "folders": [{"path": "data", "include": ["*.txt"]}]})
    f.write_text(json.dumps(s))
    (tmp_path / "data" / "a.txt").write_text("hello")
    sent = []
    monkeypatch.setattr(m, "send_mail", lambda key, st, subject, text, att: sent.append(subject))
    assert m.daily(f, brevo_key="k", say=lambda s: None) == 0
    assert len(sent) == 2 and "database backup" in sent[0] and "files backup" in sent[1]
    assert m.daily(f, brevo_key="k", say=lambda s: None) == 0 and len(sent) == 2


def test_a_backup_cut_off_by_a_restart_starts_again(tmp_path, monkeypatch):
    """Real AI Dating, 2026-12-24: a deploy restarted the server three minutes into the backup, and the day was already marked as done."""
    f = settings(tmp_path)
    s = json.loads(f.read_text())
    s["send-at-utc"] = "00:00"
    f.write_text(json.dumps(s))

    class Killed(BaseException):
        pass

    def killed(*a, **k):
        raise Killed

    real = m.send
    monkeypatch.setattr(m, "send", killed)
    with pytest.raises(Killed):
        m.daily(f, brevo_key="k", say=lambda s: None)
    assert m.due(f)
    sent = []
    monkeypatch.setattr(m, "send", real)
    monkeypatch.setattr(m, "send_mail", lambda key, st, subject, text, att: sent.append(subject))
    assert m.daily(f, brevo_key="k", say=lambda s: None) == 0 and len(sent) == 1 and not m.due(f)

    m._state_file(f).unlink()                                        # cut off every time: not for ever
    monkeypatch.setattr(m, "send", killed)
    for _ in range(m.STARTS):
        assert m.due(f)
        with pytest.raises(Killed):
            m.daily(f, brevo_key="k", say=lambda s: None)
    assert not m.due(f)


def test_a_backup_that_breaks_is_tried_once(tmp_path, monkeypatch):
    f = settings(tmp_path)
    s = json.loads(f.read_text())
    s["send-at-utc"] = "00:00"
    f.write_text(json.dumps(s))

    def broken(*a, **k):
        raise ValueError("no")

    monkeypatch.setattr(m, "send", broken)
    said = []
    assert m.daily(f, brevo_key="k", say=said.append) == 1
    assert said == ["database backup failed: ValueError: no"] and not m.due(f)


def test_unchanged_databases_send_a_short_note(tmp_path, monkeypatch):
    f = settings(tmp_path)
    sent = []
    monkeypatch.setattr(m, "send_mail", lambda key, st, subject, text, att: sent.append((subject, text, att)))
    assert m.send(f, brevo_key="k", say=lambda s: None) == 0
    assert sent[0][2] is not None and "no change" not in sent[0][0]
    assert m.send(f, brevo_key="k", say=lambda s: None) == 0
    subject, text, att = sent[1]
    assert subject.startswith("database backup - ")
    assert att is None and subject.endswith(": no change") and "No change since the backup sent " in text
    assert "is still the latest" in text and sent[0][2] is not None
    con = sqlite3.connect(tmp_path / "data" / "app.sqlite3")
    con.execute("INSERT INTO note VALUES (1, 'new')"); con.commit(); con.close()
    m.send(f, brevo_key="k", say=lambda s: None)
    assert sent[2][2] is not None and "no change" not in sent[2][0]


def test_a_pattern_backs_up_every_matching_database(tmp_path, monkeypatch):
    f = settings(tmp_path)
    for book in ("one", "two"):
        (tmp_path / "data" / "books" / book).mkdir(parents=True)
        con = sqlite3.connect(tmp_path / "data" / "books" / book / "data.sqlite3")
        con.execute("CREATE TABLE fact (text TEXT)"); con.execute("INSERT INTO fact VALUES (?)", (book,))
        con.commit(); con.close()
    s = json.loads(f.read_text())
    s["databases"].append({"file": "data/books/*/data.sqlite3"})
    f.write_text(json.dumps(s))
    assert m.send(f, save_to=tmp_path / "out", say=lambda s: None) == 0
    text = next((tmp_path / "out").glob("*.txt")).read_text()
    assert text.count("restore test passed") == 3
    with zipfile.ZipFile(next((tmp_path / "out").glob("*.zip"))) as z:
        names = sorted(n.rsplit("-", 3)[0] for n in z.namelist())
    assert names == ["app", "one-data", "two-data"]           # each tells which one it is


def test_recipients_from_a_database(tmp_path, monkeypatch):
    f = settings(tmp_path)
    con = sqlite3.connect(tmp_path / "data" / "app.sqlite3")
    con.execute("CREATE TABLE backup_recipient (email TEXT)")
    con.executemany("INSERT INTO backup_recipient VALUES (?)", [("b@example.com",), ("A@example.com",)])
    con.commit()
    con.close()
    s = json.loads(f.read_text())
    s["recipients-query"] = {"database": "data/app.sqlite3", "sql": "SELECT email FROM backup_recipient"}
    f.write_text(json.dumps(s))
    sent = []
    monkeypatch.setattr(m, "send_mail", lambda key, st, subject, text, att: sent.append(st["recipients"]))
    assert m.send(f, brevo_key="k", say=lambda s: None) == 0
    assert sent == [["a@example.com", "b@example.com"]]              # the same address once
    s["recipients"] = []
    s["recipients-query"]["sql"] = "SELECT email FROM backup_recipient WHERE 0"
    f.write_text(json.dumps(s))
    try:
        m.send(f, brevo_key="k", say=lambda s: None)
        assert False, "sent with no one to send to"
    except SystemExit as e:
        assert "recipients list is empty" in str(e)


def test_a_folder_not_made_yet_is_not_a_fault(tmp_path):
    f = settings(tmp_path)
    s = json.loads(f.read_text())
    s["folders"] = [{"path": "data/photos"}]
    f.write_text(json.dumps(s))
    said = []
    assert m.send_files(f, save_to=tmp_path / "out", say=said.append) == 0
    assert said == ["data/photos: no such folder yet, so no files from it"]


def test_the_zip_password_can_come_from_the_credential_store(monkeypatch):
    asked = []
    monkeypatch.setattr(m, "creds_get", lambda path: asked.append(path) or "from the store")
    assert m.zip_password({"zip-password": "in the file"}) == "in the file" and not asked
    assert m.zip_password({"zip-password-key": "passwords/x/zip"}) == "from the store" and asked == ["passwords/x/zip"]


def test_brevo_down_for_a_moment_is_tried_again(monkeypatch):
    import io
    import urllib.error

    tries, waits = [], []
    monkeypatch.setattr(m.time, "sleep", waits.append)

    def answer(codes):
        def urlopen(req, timeout):
            code = codes[len(tries)]
            tries.append(code)
            if code == 200:
                return io.BytesIO(b"{}")
            raise urllib.error.HTTPError(req.full_url, code, "no", {}, io.BytesIO(b"no"))
        return urlopen

    settings = {"from-email": "a@example.com", "recipients": ["b@example.com"]}
    monkeypatch.setattr(m.urllib.request, "urlopen", answer([522, 200]))
    m.send_mail("k", settings, "s", "t", None)
    assert tries == [522, 200] and waits == [60]

    tries.clear()
    monkeypatch.setattr(m.urllib.request, "urlopen", answer([522, 522, 522]))
    with pytest.raises(SystemExit, match="522"):
        m.send_mail("k", settings, "s", "t", None)
    assert len(tries) == 3

    tries.clear()
    monkeypatch.setattr(m.urllib.request, "urlopen", answer([400]))
    with pytest.raises(SystemExit, match="400"):
        m.send_mail("k", settings, "s", "t", None)
    assert len(tries) == 1
