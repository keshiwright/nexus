"""Conversation projection with no write access to the PM."""
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from threading import Lock, Thread

from .inference import ConversationPool, prompt_for
from .organization import EMPLOYEES, REGISTRY
from .resources import Paused
from .sanitizer import sanitize

NAMES = {e.display_name.lower(): e.employee_id for e in EMPLOYEES}
ROOMS = {"umum", "engineering", "santai", *NAMES.values()}
REACTIONS = ("👍", "❤️", "😂", "🎉", "👀")
PM, TECH, DEV, QA, SEC, DOC = (NAMES[n] for n in ("mira", "theo", "dana", "quinn", "sam", "robin"))


def commentary(event):
    """Only milestones belong in conversation. Full evidence stays in Event Log."""
    kind = event["event"]
    task = event.get("task")
    if kind == "submitted":
        return "umum", PM, "Oke, proyeknya udah masuk. Lu bisa klik Start buat mulai planning."
    if kind == "awaiting-owner":
        return "umum", PM, "Plan udah siap. Cek scope sama kriterianya di Approvals, ya. Gue tunggu keputusan lu."
    if kind == "owner-approved":
        return "umum", PM, "Sip, plan disetujui. Klik Start kalau lu mau lanjut ke implementasi."
    if kind == "settled" and event["action"] == "implement":
        variants = [f"{task} udah gue implementasiin. Lanjut cek hasil tesnya.",
                    f"Oke, revisi {task} beres. Semoga kali ini lolos 😅",
                    f"Fiuh, koreksi kedua buat {task} kelar. Sekarang giliran QA."]
        return "engineering", event["actor"], variants[event["cycle"]]
    if kind == "tested":
        return "engineering", event["actor"], f"{task} · Tes " + ("lulus." if event["passed"] else "gagal.")
    if kind == "reviewed" and not event["approved"]:
        return "engineering", event["actor"], f"Gue tolak revisi {task} ini. Alasan detailnya nggak ada di hasil mock."
    if kind == "correction":
        return "engineering", PM, f"{task} balik ke implementasi. Ini koreksi ke-{event['cycle']}."
    if kind == "accepted":
        return "umum", PM, f"Yes, {task} lolos QA! 🎉"
    if kind == "escalated":
        return "umum", PM, f"Udah dua kali koreksi. Gue stop di sini, {task} perlu keputusan lu."
    if kind == "blocked":
        return "engineering", "scheduler", f"{task} tertahan · {event['reason']}"
    if kind == "uncertain":
        return "umum", PM, "Hasilnya belum pasti. Jangan retry dulu, ledger perlu direkonsiliasi."


GREETINGS = {
    PM: "Hai! Lu mau cek progres atau bahas prioritas dulu?",
    TECH: "Yo. Kalau lu sebut ID task-nya, kita bisa urai dependency-nya bareng.",
    DEV: "Halo juga 😄 Lagi penasaran sama task yang mana, nih?",
    QA: "Hai. Gue siap bahas hasil tes. Sebut ID task-nya aja.",
    SEC: "Halo. Kalau mau bahas akses, jangan kirim credential ke sini, ya.",
    DOC: "Hai! Mau gue bantu rangkum scope? Coba /plan atau sebut ID task-nya.",
}
OBJECTIONS = {
    PM: "Gue denger keberatan lu. Scope yang udah dikirim itu tetap. Kalau mau ubah, bikin proyek baru dulu.",
    TECH: "Gue lebih pilih cek dependency dulu sebelum geser prioritas. Task mana yang lu maksud?",
    DEV: "Waduh, yang bikin lu nggak sreg bagian mana? Gue bisa tunjukin requirement dari ID task-nya.",
    QA: "Kalau kriterianya belum pas, gue juga nggak mau asal bilang aman. Cek lagi di Task Board.",
    SEC: "Gue setuju buat hati-hati. Jangan lewatin approval cuma buat ngejar waktu.",
    DOC: "Oke, kita samain dulu pemahaman scope-nya. Coba /plan, terus tunjuk bagian yang lu keberatan.",
}
JOKES = {
    PM: "Wkwk, boleh santai. Deadline imajiner aja kadang bikin deg-degan.",
    TECH: "Wkwk, dependency paling susah diputus itu kopi pagi.",
    DEV: "Wkwkwk, ‘cuma ganti satu baris’ itu kalimat pembuka film horor gue.",
    QA: "Hehe. ‘Di laptop gue jalan’ masih belum masuk acceptance criteria, ya.",
    SEC: "Wkwk. Password boleh rumit, hubungan sama tim jangan.",
    DOC: "Haha, kalau gue tulis di README, masih jadi inside joke nggak?",
}


def respond(actor, text, context, previous, turn=0):
    """Pure text-in, text-out boundary for a single simulated reply."""
    s = context["state"]
    q = re.sub(r"@\w+", "", text.lower()).strip()
    task_request = q.startswith("/task ")
    # Explicit IDs can themselves be words like 'budget', 'start' or 'halo'.
    intent = "" if task_request else q
    help_text = "Coba /status, /plan, /budget atau /task ID. Lu juga bisa mention @Dana atau DM anggota tim."
    if q == "/help":
        return help_text
    if re.search(r"\b(approve|setujui|setujuin|acc|assign|pause|start|deploy|push|jalankan|eksekusi|stop|resume|tolak plan|mulai|jalanin|gas|tugasin)\b", intent):
        return "Chat nggak bisa ngasih izin atau jalanin kerjaan. Pakai Approvals, New project atau kontrol workflow. Deploy dan push nggak tersedia."
    if q.startswith("/") and q not in ("/budget", "/status", "/plan") and not q.startswith("/task "):
        return "Command itu belum didukung. " + help_text
    if re.search(r"nego|gimana kalau|bisa lebih cepat|naikin budget|turunin budget|ubah prioritas|duluan", intent):
        if s and "budget" in q:
            return "Gue nggak bisa ubah limit di sini. Cek /budget dulu, terus lu bisa bikin proyek baru dengan batas yang lebih pas."
        if s and actor in (PM, TECH):
            first = max(s["plan"]["tasks"], key=lambda t: t["priority"])
            return (f"Kalau soal urutan, {first['id']} punya prioritas tertinggi ({first['priority']}). "
                    "Dependency tetap berlaku. Mau tukar urutan? Lu perlu kirim plan baru.")
        return OBJECTIONS[actor]
    if re.search(r"nggak setuju|gak setuju|ga setuju|keberatan|tolak|kurang setuju|jangan dulu|disagree", intent):
        return OBJECTIONS[actor]
    if re.search(r"\b(wk\w*|haha\w*|hehe\w*|bercanda|joke|lawak|lucu|ledek|receh)\b|😂", intent):
        if turn % 2 and not re.search(r"joke|lawak|ledek", q):
            return {DEV: "Wkwk lu juga 😂", QA: "Gue kasih pass buat jokes-nya aja, ya.",
                    PM: "Haha, oke, lu menang 😄", TECH: "Haha, fair point.",
                    SEC: "Haha, yang ini risikonya rendah.", DOC: "Wkwk, boleh gue kutip?"}[actor]
        return JOKES[actor]
    if re.search(r"makasih|terima kasih|thanks|mantap|keren|yeay|🥳|🎉", intent):
        return ("Asik, semua task udah diterima! 🎉" if s and s["status"] == "accepted"
                else {PM: "Sip, sama-sama! 🙌", DEV: "Yoi, sama-sama 😄", TECH: "Sip, semoga lebih jelas.",
                      QA: "Sip. Bukti tetap nomor satu.", SEC: "Sama-sama. Tetap hati-hati, ya.",
                      DOC: "Senang bisa bantu! Kalau masih rancu, tanya lagi aja."}[actor])
    if not q or re.fullmatch(r"(halo|hai|hi|hey|pagi|siang|malam|yo|hei)\b[\W]*(tim|semua|bro|guys)?[\W]*", intent):
        return GREETINGS[actor]
    if re.search(r"capek|kesel|frustrasi|duh|ribet", intent):
        return "Duh, paham. Kita urut satu-satu aja. " + (help_text if not s else f"Status sekarang {s['status']}.")
    if actor == SEC and re.search(r"aman|security|risiko|akses", intent):
        return "Gue nggak bisa bilang aman tanpa audit. Ini simulasi lokal, siapa pun yang punya akses ke server bisa bertindak sebagai owner."
    if not s:
        return "Di lobi belum ada konteks proyek. Pilih proyek dulu. Jawaban bebas perlu AI live yang masih nonaktif."
    plan = s["plan"]
    if re.search(r"budget|anggaran|sisa|biaya|usage|unit", intent):
        ledger = context["ledger"]
        limit = next(b["amount"] for b in ledger["budgets"] if not b["task"])
        charge = sum(a["charge"] for a in ledger["attempts"])
        held = sum(a["qa_hold"] for a in ledger["attempts"])
        return f"Sisa {limit-charge-held} dari {limit} unit simulasi. {charge} udah dibebankan, {held} ditahan buat QA."
    if re.search(r"/plan|tujuan|scope|rencana|daftar task", intent):
        return f"Target kita: {plan['objective']}\nTask: " + ", ".join(t["id"] for t in plan["tasks"])
    if q.startswith("/task "):
        query = re.sub(r"@\w+", "", text).strip()[6:].strip()
        task = next((t for t in plan["tasks"] if t["id"] == query), None)
        if not task:
            return "ID itu nggak ada di plan. Cek /plan dulu."
    else:
        def find(line):
            return next((t for t in plan["tasks"] if re.search(
                r"(?<![\w-])" + re.escape(t["id"]) + r"(?![\w-])", line, re.I)), None)
        task = find(q)
        if not task and re.search(r"itu|tadi|terus|kriteria|dependen|tesnya|revisi|gimana", q):
            task = find(previous)
    if task:
        info = s["tasks"][task["id"]]
        prefix = f"{task['id']} · {info['stage']}. "
        criteria = " / ".join(task["criteria"])
        deps = ", ".join(task["dependencies"]) or "nggak ada"
        if "kriteria" in intent:
            return prefix + "Kriterianya: " + criteria
        if "dependen" in intent or (actor == TECH and "tes" not in intent):
            return prefix + f"Dependency: {deps}. Prioritasnya {task['priority']}."
        if actor == QA or "tes" in intent:
            test = info.get("test")
            verdict = ("lulus" if test["passed"] else "gagal") if test else "belum ada hasil di tahap ini"
            return prefix + f"Tes: {verdict}. Kriterianya: {criteria}"
        if actor == SEC:
            return prefix + ("Plan udah di-approve." if s.get("owner_digest") else "Belum ada approval plan.") + " Itu bukan audit keamanan."
        if actor == DEV:
            return prefix + f"Gue lihat siklusnya {info['cycle']}. Requirement: " + " / ".join(task["requirements"])
        return prefix + " / ".join(task["requirements"]) + "\nTargetnya: " + criteria
    if re.search(r"status|progres|kabar|sampai mana|gimana|lanjut|kenapa|block|macet|hasil", q):
        stage = s["status"]
        hint = {"awaiting-owner": "Tinggal lu cek di Approvals.", "accepted": "Semua task lolos QA!",
                "paused": s["events"][-1].get("reason", "Cek Resources."),
                "uncertain": "Perlu rekonsiliasi manual.", "escalated": "Batas koreksi tercapai."}
        return f"{plan['project']} lagi di tahap {stage}. " + hint.get(
            stage, "Scheduler lagi jalan." if context["running"] else "Klik Start buat lanjut.")
    return "Gue belum bisa jawab itu di mode simulasi. Analisis bebas butuh AI live yang masih nonaktif. " + help_text



class Conversations:
    def __init__(self, root):
        self.pool = ConversationPool(root)
        self.lock = Lock()
        self.active = set()
        self.path = root / "chat.sqlite"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS messages(
                    id INTEGER PRIMARY KEY, project TEXT, room TEXT, actor TEXT,
                    body TEXT, sent TEXT, parent INTEGER, event INTEGER,
                    UNIQUE(project,event));
                CREATE TABLE IF NOT EXISTS replies(
                    message INTEGER PRIMARY KEY, usage TEXT, pending INTEGER);
                UPDATE messages SET body='Dijeda - hasil belum pasti'
                    WHERE id IN (SELECT message FROM replies WHERE pending=1);
                UPDATE replies SET pending=0 WHERE pending=1;
                CREATE TABLE IF NOT EXISTS reactions(
                    message INTEGER, emoji TEXT, PRIMARY KEY(message,emoji));
            """)

    def history(self, context, command=None):
        state = context["state"]
        project = state["plan"]["project"] if state else ""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row

            def add(room, actor, body, parent=None, event=None):
                return db.execute("INSERT INTO messages VALUES(NULL,?,?,?,?,?,?,?)",
                                  (project, room, actor, body, datetime.now(UTC).isoformat(),
                                   parent, event)).lastrowid

            if state:
                last = db.execute("SELECT max(event) FROM messages WHERE project=?", (project,)).fetchone()[0]
                for event in state["events"][last or 0:]:
                    line = commentary(event)
                    if line:
                        add(*line, event=event["seq"])
            job = self._command(db, project, context, command, add) if command else None
            if job:
                db.commit()
                Thread(target=self._exchange, args=job, daemon=True).start()
            blocker = self.pool.backend.blocker
            context["conversation"] = dict(mode="mock" if blocker else "live", blocker=blocker)
            if not db.in_transaction:
                db.execute("BEGIN")
            rows = [dict(r, reactions=[]) for r in db.execute(
                "SELECT * FROM messages WHERE project=? ORDER BY id", (project,))]
            by_id = {row["id"]: row for row in rows}
            for mid, usage, pending in db.execute("""SELECT message,usage,pending FROM replies
                    JOIN messages ON messages.id=message WHERE project=?""", (project,)):
                by_id[mid].update(live=True, usage=json.loads(usage) if usage else None,
                                  pending=bool(pending))
            for mid, emoji in db.execute("""SELECT message,emoji FROM reactions
                    JOIN messages ON messages.id=message WHERE project=? ORDER BY emoji""", (project,)):
                by_id[mid]["reactions"].append(emoji)
            return rows

    def _command(self, db, project, context, data, add):
        room = data["room"]
        if room not in ROOMS:
            raise ValueError
        base = {"action", "room", "project"}
        parent = data["parent"]
        target = None
        if parent is not None:
            if type(parent) is not int or not 0 < parent < 2**63:
                raise ValueError
            target = db.execute("SELECT * FROM messages WHERE project=? AND room=? AND id=?",
                                (project, room, parent)).fetchone()
            if not target:
                raise ValueError
        if data["action"] == "react":
            if not target or data.keys() != base | {"parent", "emoji"} or data["emoji"] not in REACTIONS:
                raise ValueError
            args = (parent, data["emoji"])
            if not db.execute("DELETE FROM reactions WHERE message=? AND emoji=?", args).rowcount:
                db.execute("INSERT INTO reactions VALUES(?,?)", args)
            return
        text = data["text"]
        if (data.keys() != base | {"parent", "text"} or type(text) is not str
                or not text.strip() or len(text) > 2000 or "\0" in text):
            raise ValueError
        text = sanitize(text.strip())
        previous = target or db.execute("""SELECT * FROM messages WHERE project=? AND room=?
            AND actor='owner' ORDER BY id DESC LIMIT 1""", (project, room)).fetchone()
        if room in NAMES.values():
            actors = [room]
        else:
            mentions = re.findall(r"(?<!\w)@(\w+)", text.lower())
            actors = list(dict.fromkeys(NAMES[m] for m in mentions if m in NAMES))[:3]
            if not actors and target and target["actor"] in NAMES.values():
                actors = [target["actor"]]
            if not actors:
                actors = [{"umum": PM, "engineering": TECH, "santai": DEV}[room]]
        mid = add(room, "owner", text, parent)
        query = re.sub(r"@\w+", "", text.lower()).strip()
        local = query.startswith("/") or query in {"status", "progres", "budget", "sisa budget"}
        if not self.pool.backend.blocker and not local:
            with self.lock:
                if (project, room) in self.active or len(self.active) >= 2:
                    raise PermissionError("Conversation busy")
                self.active.add((project, room))
            return project, room, mid, actors, context["state"], target["body"][:500] if target else None
        for actor in actors:
            turn = db.execute("""SELECT count(*) FROM messages WHERE project=? AND room=?
                AND actor=? AND event IS NULL""", (project, room, actor)).fetchone()[0]
            answer = respond(actor, text, context, previous["body"] if previous else "", turn)
            add(room, actor, answer, mid)

    def _exchange(self, project, room, mid, actors, state, quoted):
        try:
            with closing(sqlite3.connect(self.path)) as db:
                for actor in actors:
                    recent = db.execute("""SELECT id,actor,body FROM messages
                        WHERE project=? AND room=? AND (id<=? OR parent=?)
                        ORDER BY id DESC LIMIT 10""", (project, room, mid, mid)).fetchall()
                    history = [(getattr(REGISTRY.get(a), "display_name", a),
                                line[:2000 if row_id == mid else 400])
                               for row_id, a, line in recent]
                    prompt = prompt_for(REGISTRY[actor], room, state, history[::-1], quoted)
                    with db:
                        reply = db.execute("INSERT INTO messages VALUES(NULL,?,?,?,?,?,?,NULL)",
                            (project, room, actor, "…", datetime.now(UTC).isoformat(), mid)).lastrowid
                        db.execute("INSERT INTO replies VALUES(?,NULL,1)", (reply,))

                    def update(body):
                        with db:
                            db.execute("UPDATE messages SET body=? WHERE id=?", (body, reply))

                    try:
                        usage = self.pool.reply(project, room, actor, prompt, update)
                    except Paused as exc:
                        update("Dijeda · " + str(exc))
                        usage = None
                    with db:
                        db.execute("UPDATE replies SET pending=0,usage=? WHERE message=?",
                                   (json.dumps(asdict(usage)) if usage else None, reply))
                    if usage is None:
                        break
        finally:
            with self.lock:
                self.active.discard((project, room))
