
from flask import Flask, render_template, request, redirect, url_for, session, send_file, flash
from pypdf import PdfReader
from collections import Counter
from difflib import SequenceMatcher
from werkzeug.utils import secure_filename
import sqlite3, os, re, csv, io, random, json
from datetime import datetime

APP_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD = os.path.join(APP_DIR, "uploads")
os.makedirs(UPLOAD, exist_ok=True)

DB = os.path.join(APP_DIR, "basma.db")

app = Flask(__name__)
app.secret_key = os.environ.get("BASMA_SECRET", "change-this-local-secret")
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row

    c.execute("""CREATE TABLE IF NOT EXISTS banks(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT,
        filename TEXT,
        created TEXT,
        total INTEGER,
        raw TEXT
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS attempts(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bank_id INTEGER,
        question TEXT,
        chosen TEXT,
        correct TEXT,
        is_correct INTEGER,
        created TEXT
    )""")

    c.commit()
    return c


def extract_pdf(path):
    reader = PdfReader(path)
    return "\n".join((p.extract_text() or "") for p in reader.pages)


def parse_questions(raw):
    # Supports common numbered MCQ layouts.
    # Also supports options written on the same line.

    txt = raw.replace("\r", "\n")

    starts = list(re.finditer(
        r'(?m)^\s*(\d{1,4})\s*[\.\)\-:]\s+',
        txt
    ))

    if not starts:
        starts = list(re.finditer(
            r'(?m)^\s*(?:Q(?:uestion)?\s*)?(\d{1,4})\s*[\.\)\-:]\s+',
            txt,
            re.I
        ))

    out = []

    for i, m in enumerate(starts):

        chunk = txt[
            m.end():
            starts[i + 1].start() if i + 1 < len(starts) else len(txt)
        ].strip()

        # Detect answer key
        ansm = re.search(
            r'(?im)^\s*(?:answer|ans|correct answer|key)\s*[:\-]?\s*[\(\[]?([A-D])[\)\]]?\s*$',
            chunk
        )

        answer = ansm.group(1).upper() if ansm else ""

        if ansm:
            chunk = chunk[:ansm.start()].strip()

        opts = {}

        # UPDATED REGEX:
        # Detects A, B, C, D whether they appear on separate lines
        # or together on the same line.

        matches = list(re.finditer(
            r'(?i)(?<![A-Za-z0-9])[\(\[]?([A-D])[\)\].:\-]\s+',
            chunk
        ))

        if len(matches) >= 2:

            q = chunk[:matches[0].start()].strip()

            for j, om in enumerate(matches):

                val = chunk[
                    om.end():
                    matches[j + 1].start() if j + 1 < len(matches) else len(chunk)
                ].strip()

                opts[om.group(1).upper()] = re.sub(
                    r'\s+', ' ', val
                ).strip()

        else:
            q = chunk

        q = re.sub(r'\s+', ' ', q).strip()

        if q and (len(opts) >= 2 or answer):

            out.append({
                "number": m.group(1),
                "question": q,
                "options": opts,
                "answer": answer
            })

    return out


def similarity_groups(qs, threshold=.86):

    groups = []
    used = set()

    for i, a in enumerate(qs):

        if i in used:
            continue

        group = [i]
        aa = re.sub(r'\W+', ' ', a["question"].lower())

        for j in range(i + 1, len(qs)):

            if j in used:
                continue

            bb = re.sub(r'\W+', ' ', qs[j]["question"].lower())

            if SequenceMatcher(None, aa, bb).ratio() >= threshold:
                group.append(j)
                used.add(j)

        if len(group) > 1:
            used.add(i)
            groups.append(group)

    return groups


def analyze(qs):

    known = [q for q in qs if q["answer"] in "ABCD"]
    dist = Counter(q["answer"] for q in known)

    lens = Counter()

    for q in known:

        opts = q["options"]

        if opts:

            mx = max(map(len, opts.values()))

            longest = [
                k for k, v in opts.items()
                if len(v) == mx
            ]

            if q["answer"] in longest:
                lens["answer_longest"] += 1

            if len(longest) == 1 and q["answer"] == longest[0]:
                lens["uniquely_longest"] += 1

    words = Counter()

    stop = set(
        "what which when where who why how the a an is are was were of in on to for with from and or as by this that these those".split()
    )

    for q in qs:

        for w in re.findall(
            r'[A-Za-z]{4,}',
            q["question"].lower()
        ):

            if w not in stop:
                words[w] += 1

    return {
        "total": len(qs),
        "with_answers": len(known),
        "distribution": dict(dist),
        "longest": lens["answer_longest"],
        "unique_longest": lens["uniquely_longest"],
        "topics": words.most_common(12),
        "duplicates": similarity_groups(qs)
    }


def load_bank(bank_id):

    c = db()

    row = c.execute(
        "SELECT * FROM banks WHERE id=?",
        (bank_id,)
    ).fetchone()

    c.close()

    if not row:
        return None, []

    try:
        qs = json.loads(row["raw"])
    except:
        qs = []

    return row, qs


@app.route("/", methods=["GET", "POST"])
def index():

    c = db()

    if request.method == "POST":

        f = request.files.get("pdf")

        if not f or not f.filename.lower().endswith(".pdf"):

            flash("ارفع ملف PDF صحيح.")
            c.close()

            return redirect(url_for("index"))

        name = secure_filename(f.filename)
        path = os.path.join(UPLOAD, name)

        f.save(path)

        try:

            raw = extract_pdf(path)
            qs = parse_questions(raw)

            if not qs:

                flash(
                    "لم أستطع اكتشاف أسئلة تلقائيًا. تأكد أن PDF يحتوي نصًا قابلًا للتحديد وأن ترقيمه واضح."
                )

                c.close()
                return redirect(url_for("index"))

            cur = c.execute(
                "INSERT INTO banks(name,filename,created,total,raw) VALUES(?,?,?,?,?)",
                (
                    request.form.get("bank_name") or name,
                    name,
                    datetime.now().isoformat(timespec="minutes"),
                    len(qs),
                    json.dumps(qs, ensure_ascii=False)
                )
            )

            c.commit()

            bid = cur.lastrowid
            c.close()

            return redirect(url_for("dashboard", bank_id=bid))

        except Exception as e:

            flash("تعذر قراءة الملف: " + str(e))
            c.close()

            return redirect(url_for("index"))

    banks = c.execute(
        "SELECT id,name,created,total FROM banks ORDER BY id DESC"
    ).fetchall()

    c.close()

    return render_template("index.html", banks=banks)


@app.route("/bank/<int:bank_id>")
def dashboard(bank_id):

    row, qs = load_bank(bank_id)

    if not row:
        return redirect(url_for("index"))

    stats = analyze(qs)

    attempts = db().execute(
        "SELECT COUNT(*) n, SUM(is_correct) ok FROM attempts WHERE bank_id=?",
        (bank_id,)
    ).fetchone()

    return render_template(
        "dashboard.html",
        bank=row,
        qs=qs,
        stats=stats,
        attempts=attempts
    )


@app.route("/quiz/<int:bank_id>", methods=["GET", "POST"])
def quiz(bank_id):

    row, qs = load_bank(bank_id)

    if not row:
        return redirect(url_for("index"))

    if request.method == "POST":

        qidx = int(request.form.get("qidx", "0"))
        chosen = request.form.get("choice", "")

        q = qs[qidx] if 0 <= qidx < len(qs) else None

        if q:

            correct = q["answer"]

            c = db()

            c.execute(
                "INSERT INTO attempts(bank_id,question,chosen,correct,is_correct,created) VALUES(?,?,?,?,?,?)",
                (
                    bank_id,
                    q["question"],
                    chosen,
                    correct,
                    int(bool(correct and chosen == correct)),
                    datetime.now().isoformat(timespec="minutes")
                )
            )

            c.commit()
            c.close()

            flash(
                "إجابة صحيحة ✅"
                if correct and chosen == correct
                else (
                    "إجابة غير صحيحة. راجع الإجابة لو مفتاح الحل موجود."
                    if correct
                    else "تم تسجيل إجابتك؛ لا يوجد مفتاح إجابة لهذا السؤال في الملف."
                )
            )

        return redirect(url_for("quiz", bank_id=bank_id))

    if "quiz_ids" not in session or session.get("quiz_bank") != bank_id:

        ids = list(range(len(qs)))
        random.shuffle(ids)

        session["quiz_ids"] = ids[:min(15, len(ids))]
        session["quiz_bank"] = bank_id

    idx = int(request.args.get("n", 0))
    ids = session["quiz_ids"]

    if idx >= len(ids):
        idx = 0

    qidx = ids[idx] if ids else None

    return render_template(
        "quiz.html",
        bank=row,
        q=qs[qidx] if qidx is not None else None,
        qidx=qidx,
        n=idx,
        total=len(ids)
    )


@app.route("/flashcards/<int:bank_id>")
def flashcards(bank_id):

    row, qs = load_bank(bank_id)

    if not row:
        return redirect(url_for("index"))

    return render_template(
        "flashcards.html",
        bank=row,
        qs=qs
    )


@app.route("/tutor/<int:bank_id>", methods=["GET", "POST"])
def tutor(bank_id):

    row, qs = load_bank(bank_id)

    if not row:
        return redirect(url_for("index"))

    answer = None
    selected = None

    if request.method == "POST":

        selected = int(request.form.get("qidx", 0))
        q = qs[selected]

        if q["answer"]:

            correct = q["options"].get(q["answer"], "")

            answer = (
                f"الإجابة المسجلة هي {q['answer']}: {correct}. "
                "راجع نص السؤال والاختيارات. هذا شرح محلي مبني على مفتاح الإجابة الموجود في الملف، وليس نموذجًا توليديًا."
            )

        else:

            answer = (
                "لا يوجد مفتاح إجابة لهذا السؤال في ملف PDF. "
                "أقدر أوضح صياغة السؤال والاختيارات، لكن لا يمكنني اختلاق إجابة مؤكدة. "
                "أضف Answer Key أو راجع المصدر الدراسي."
            )

    return render_template(
        "tutor.html",
        bank=row,
        qs=qs,
        answer=answer,
        selected=selected
    )


@app.route("/export/<int:bank_id>")
def export(bank_id):

    row, qs = load_bank(bank_id)

    if not row:
        return redirect(url_for("index"))

    s = io.StringIO()
    w = csv.writer(s)

    w.writerow([
        "Number",
        "Question",
        "A",
        "B",
        "C",
        "D",
        "Answer"
    ])

    for q in qs:

        w.writerow(
            [q["number"], q["question"]]
            + [q["options"].get(x, "") for x in "ABCD"]
            + [q["answer"]]
        )

    mem = io.BytesIO(
        s.getvalue().encode("utf-8-sig")
    )

    mem.seek(0)

    return send_file(
        mem,
        mimetype="text/csv",
        as_attachment=True,
        download_name="BASMA_questions.csv"
    )


@app.route("/delete/<int:bank_id>", methods=["POST"])
def delete(bank_id):

    c = db()

    c.execute(
        "DELETE FROM banks WHERE id=?",
        (bank_id,)
    )

    c.execute(
        "DELETE FROM attempts WHERE bank_id=?",
        (bank_id,)
    )

    c.commit()
    c.close()

    flash("تم حذف البنك.")

    return redirect(url_for("index"))


if __name__ == "__main__":

    db().close()

    print("BASMA is running at http://127.0.0.1:5000")

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False
    )
