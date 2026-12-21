from flask import Flask, render_template, request, redirect, url_for, session, send_file, flash
from pypdf import PdfReader
from collections import Counter
from difflib import SequenceMatcher
from werkzeug.utils import secure_filename
import sqlite3, os, re, csv, io, random, json
from datetime import datetime

try:
    import fitz  # PyMuPDF
except Exception:
    fitz = None

APP_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD = os.path.join(APP_DIR, "uploads")
BANK_IMAGES = os.path.join(APP_DIR, "static", "bank_images")
os.makedirs(UPLOAD, exist_ok=True)
os.makedirs(BANK_IMAGES, exist_ok=True)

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


def extract_pdf_pages(path):
    reader = PdfReader(path)
    pages = []
    for idx, p in enumerate(reader.pages, start=1):
        pages.append((idx, p.extract_text() or ""))
    return pages


def render_pdf_page_images(path, bank_id):
    out_dir = os.path.join(BANK_IMAGES, str(bank_id))
    os.makedirs(out_dir, exist_ok=True)
    page_imgs = {}

    if fitz is None:
        return page_imgs

    doc = fitz.open(path)
    try:
        for i, page in enumerate(doc, start=1):
            pix = page.get_pixmap(dpi=130)
            rel_path = f"bank_images/{bank_id}/page_{i}.png"
            abs_path = os.path.join(APP_DIR, "static", rel_path)
            pix.save(abs_path)
            page_imgs[i] = rel_path
    finally:
        doc.close()

    return page_imgs


def _normalize(text):
    text = (text or "").lower()
    text = text.replace("→", "->").replace("—", "-").replace("–", "-")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s\-:>]", " ", text)).strip()


def parse_matching_pairs(ans_line):
    pairs = {}
    for k, v in re.findall(r"\b(\d{1,2})\s*[-:=–—]\s*([A-Ga-g])\b", ans_line or ""):
        pairs[k] = v.upper()
    return pairs


def parse_questions_v2(pages, page_imgs=None):
    page_imgs = page_imgs or {}
    out = []
    current_part = "general"

    for page_num, raw in pages:
        txt = (raw or "").replace("\r", "\n")
        img_url = page_imgs.get(page_num)

        if re.search(r"(?i)\bpart\s*2\b.*matching|\bmatching\b", txt):
            current_part = "matching"
        elif re.search(r"(?i)\bpart\s*3\b.*search|\bsearch\s+problems\b", txt):
            current_part = "search_problem"
        elif re.search(r"(?i)\bpart\s*4\b|\bbreadth\s+first\b|\bdepth\s+first\b", txt):
            current_part = "tree_traversal"
        elif re.search(r"(?i)\bpart\s*5\b|\bessay\s+questions\b", txt):
            current_part = "essay_visual"

        # 1) Matching blocks
        matching_answers_all = re.findall(
            r"(?im)^\s*answers?\s*:\s*([^\n]+)$", txt
        )
        if current_part == "matching" or matching_answers_all:
            m_starts = list(re.finditer(r"(?m)^\s*(\d{1,2})\s*[\)\.]\s+(Match[^\n]+)", txt))
            for i, m in enumerate(m_starts):
                chunk = txt[m.end(): m_starts[i + 1].start() if i + 1 < len(m_starts) else len(txt)]
                ans_m = re.search(r"(?im)^\s*answers?\s*:\s*([^\n]+)$", chunk)
                pairs = parse_matching_pairs(ans_m.group(1)) if ans_m else {}
                items = sorted(pairs.keys(), key=lambda x: int(x)) if pairs else ["1", "2", "3", "4", "5"]
                choices = sorted(set(pairs.values())) if pairs else ["A", "B", "C", "D", "E"]
                out.append({
                    "type": "matching",
                    "number": f"P{page_num}-{m.group(1)}",
                    "question": re.sub(r"\s+", " ", m.group(2)).strip(),
                    "options": {},
                    "items": items,
                    "choices": choices,
                    "pairs": pairs,
                    "answer": ", ".join(f"{k}-{v}" for k, v in pairs.items()),
                    "image": img_url,
                    "page": page_num,
                })

        # 2) Numbered questions (MCQ / Search / Tree / Essay)
        starts = list(re.finditer(r"(?m)^\s*(?:Q(?:uestion)?\s*)?(\d{1,4})\s*[\.\)\-:]\s+", txt))
        for i, m in enumerate(starts):
            chunk = txt[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(txt)].strip()

            # Skip matching header duplicates already captured
            if re.match(r"(?i)^match\s+(every|each)\b", chunk):
                continue

            ans_essay = re.search(r"(?is)\banswers?\s*:\s*(.+)$", chunk)
            ans_mcq = re.search(
                r"(?im)^\s*(?:answer|ans|correct answer|key)\s*[:\-]?\s*[\(\[]?([A-D])[\)\]]?\s*$",
                chunk,
            )

            answer_text = ans_essay.group(1).strip() if ans_essay else ""
            answer_text = re.sub(r"\s+", " ", answer_text)
            if ans_essay:
                chunk = chunk[:ans_essay.start()].strip()

            answer_mcq = ans_mcq.group(1).upper() if ans_mcq else ""
            if ans_mcq:
                chunk = chunk[:ans_mcq.start()].strip()

            matches = list(re.finditer(
                r"(?i)(?<![A-Za-z0-9])[\(\[]?([A-D])[\)\].:\-]\s+",
                chunk,
            ))
            opts = {}
            if len(matches) >= 2:
                q_text = chunk[:matches[0].start()].strip()
                for j, om in enumerate(matches):
                    val = chunk[
                        om.end(): matches[j + 1].start() if j + 1 < len(matches) else len(chunk)
                    ].strip()
                    opts[om.group(1).upper()] = re.sub(r"\s+", " ", val).strip()
            else:
                q_text = chunk

            q_text = re.sub(r"\s+", " ", q_text).strip()
            if not q_text:
                continue

            has_search_fields = bool(re.search(
                r"(?i)\b(initial state|goal state|path cost|transition model)\b",
                chunk + " " + answer_text,
            ))
            has_tree_fields = bool(re.search(
                r"(?i)\b(breadth first|depth first|bfs|dfs)\b",
                chunk + " " + answer_text,
            ))

            if len(opts) >= 2 or (answer_mcq and not answer_text):
                q_type = "mcq"
                ans_val = answer_mcq
            elif has_search_fields:
                q_type = "search_problem"
                ans_val = answer_text
            elif has_tree_fields:
                q_type = "tree_traversal"
                ans_val = answer_text
            else:
                q_type = "essay_visual"
                ans_val = answer_text

            if q_type == "mcq" and not (len(opts) >= 2 or ans_val):
                continue

            out.append({
                "type": q_type,
                "number": f"P{page_num}-{m.group(1)}",
                "question": q_text,
                "options": opts,
                "answer": ans_val,
                "image": img_url if q_type != "mcq" else None,
                "page": page_num,
            })

    return out


def similarity_groups(qs, threshold=0.86):
    groups = []
    used = set()

    for i, a in enumerate(qs):
        if i in used:
            continue

        group = [i]
        aa = re.sub(r"\W+", " ", (a.get("question") or "").lower())

        for j in range(i + 1, len(qs)):
            if j in used:
                continue
            bb = re.sub(r"\W+", " ", (qs[j].get("question") or "").lower())
            if SequenceMatcher(None, aa, bb).ratio() >= threshold:
                group.append(j)
                used.add(j)

        if len(group) > 1:
            used.add(i)
            groups.append(group)

    return groups


def analyze(qs):
    mcq_qs = [q for q in qs if q.get("type", "mcq") == "mcq"]
    known = [q for q in mcq_qs if q.get("answer") in "ABCD"]
    dist = Counter(q["answer"] for q in known)

    lens = Counter()
    for q in known:
        opts = q.get("options") or {}
        if opts:
            mx = max(map(len, opts.values()))
            longest = [k for k, v in opts.items() if len(v) == mx]
            if q["answer"] in longest:
                lens["answer_longest"] += 1
            if len(longest) == 1 and q["answer"] == longest[0]:
                lens["uniquely_longest"] += 1

    words = Counter()
    stop = set(
        "what which when where who why how the a an is are was were of in on to for with from and or as by this that these those".split()
    )
    for q in qs:
        for w in re.findall(r"[A-Za-z]{4,}", (q.get("question") or "").lower()):
            if w not in stop:
                words[w] += 1

    by_type = Counter(q.get("type", "mcq") for q in qs)

    return {
        "total": len(qs),
        "by_type": dict(by_type),
        "with_answers": len(known),
        "distribution": dict(dist),
        "longest": lens["answer_longest"],
        "unique_longest": lens["uniquely_longest"],
        "topics": words.most_common(12),
        "duplicates": similarity_groups(qs),
    }


def load_bank(bank_id):
    c = db()
    row = c.execute("SELECT * FROM banks WHERE id=?", (bank_id,)).fetchone()
    c.close()

    if not row:
        return None, []

    try:
        qs = json.loads(row["raw"])
    except Exception:
        qs = []

    return row, qs


def grade_question(q, form):
    q_type = q.get("type", "mcq")

    if q_type == "mcq":
        chosen = (form.get("choice") or "").strip().upper()
        correct = (q.get("answer") or "").strip().upper()
        if not correct:
            return chosen, "", 0, "تم تسجيل إجابتك؛ لا يوجد مفتاح إجابة لهذا السؤال في الملف."
        ok = int(chosen == correct)
        msg = "إجابة صحيحة ✅" if ok else f"إجابة غير صحيحة. الإجابة المسجلة: {correct}"
        return chosen, correct, ok, msg

    if q_type == "matching":
        pairs = q.get("pairs") or {}
        user_pairs = {}
        for item in q.get("items") or []:
            val = (form.get(f"match_{item}") or "").strip().upper()
            if val:
                user_pairs[item] = val
        chosen_str = ", ".join(f"{k}-{v}" for k, v in user_pairs.items())
        correct_str = q.get("answer") or ""
        if not pairs:
            return chosen_str, correct_str, 0, "تم تسجيل التوصيل؛ لا يوجد مفتاح توصيل في الملف."
        matched = sum(1 for k, v in pairs.items() if user_pairs.get(k) == v)
        ok = int(matched == len(pairs))
        msg = f"تطابق {matched} من {len(pairs)}." + (" ممتاز ✅" if ok else f" المفتاح: {correct_str}")
        return chosen_str, correct_str, ok, msg

    if q_type in ("search_problem", "tree_traversal"):
        parts = []
        for field in ("initial_state", "goal_state", "path_cost", "path", "bfs", "dfs"):
            v = (form.get(field) or "").strip()
            if v:
                parts.append(f"{field}: {v}")
        chosen_str = " | ".join(parts)
        correct_str = q.get("answer") or ""
        norm_ans = _normalize(correct_str)
        norm_chosen = _normalize(chosen_str)
        ratio = SequenceMatcher(None, norm_ans, norm_chosen).ratio() if (norm_ans and norm_chosen) else 0.0
        ok = int(ratio >= 0.72)
        msg = (
            f"تطابق جيد ({int(ratio*100)}%) ✅"
            if ok
            else f"نسبة التطابق {int(ratio*100)}%. راجع الحل المرجعي: {correct_str or 'غير متوفر'}"
        )
        return chosen_str, correct_str, ok, msg

    # essay_visual (تقييم ذاتي)
    chosen_str = (form.get("essay_answer") or "").strip()
    correct_str = q.get("answer") or ""
    verdict = form.get("self_grade", "0")
    ok = 1 if verdict == "1" else 0
    msg = "تم حفظ محاولتك وتقييمك الذاتي ✅" if ok else "تم حفظ محاولتك؛ قارن إجابتك بالحل المرجعي."
    return chosen_str, correct_str, ok, msg


@app.route("/", methods=["GET", "POST"])
def index():
    c = db()

    if request.method == "POST":
        f = request.files.get("pdf")
        filename = (f.filename if f else "") or ""

        if not filename.lower().endswith(".pdf"):
            flash("ارفع ملف PDF صحيح.")
            c.close()
            return redirect(url_for("index"))

        name = secure_filename(filename) or "bank.pdf"
        path = os.path.join(UPLOAD, name)
        f.save(path)

        try:
            pages = extract_pdf_pages(path)
            cur = c.execute(
                "INSERT INTO banks(name,filename,created,total,raw) VALUES(?,?,?,?,?)",
                (
                    request.form.get("bank_name") or name,
                    name,
                    datetime.now().isoformat(timespec="minutes"),
                    0,
                    "[]",
                ),
            )
            c.commit()
            bid = cur.lastrowid

            page_imgs = render_pdf_page_images(path, bid)
            qs = parse_questions_v2(pages, page_imgs=page_imgs)

            if not qs:
                c.execute("DELETE FROM banks WHERE id=?", (bid,))
                c.commit()
                c.close()
                flash("لم أستطع اكتشاف أسئلة تلقائيًا. تأكد أن PDF يحتوي نصًا قابلًا للتحديد أو ترقيمًا واضحًا.")
                return redirect(url_for("index"))

            c.execute(
                "UPDATE banks SET total=?, raw=? WHERE id=?",
                (len(qs), json.dumps(qs, ensure_ascii=False), bid),
            )
            c.commit()
            c.close()
            return redirect(url_for("dashboard", bank_id=bid))

        except Exception as e:
            c.close()
            flash("تعذر قراءة الملف: " + str(e))
            return redirect(url_for("index"))

    banks = c.execute("SELECT id,name,created,total FROM banks ORDER BY id DESC").fetchall()
    c.close()
    return render_template("index.html", banks=banks)


@app.route("/bank/<int:bank_id>")
def dashboard(bank_id):
    row, qs = load_bank(bank_id)
    if not row:
        return redirect(url_for("index"))

    stats = analyze(qs)

    c = db()
    attempts = c.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(is_correct), 0) ok FROM attempts WHERE bank_id=?",
        (bank_id,),
    ).fetchone()
    c.close()

    return render_template(
        "dashboard.html",
        bank=row,
        qs=qs,
        stats=stats,
        attempts=attempts,
    )


@app.route("/quiz/<int:bank_id>", methods=["GET", "POST"])
def quiz(bank_id):
    row, qs = load_bank(bank_id)
    if not row or not qs:
        return redirect(url_for("index"))

    if request.method == "POST":
        qidx = int(request.form.get("qidx", "0"))
        n_param = int(request.form.get("n", "0"))
        q = qs[qidx] if 0 <= qidx < len(qs) else None

        if q:
            chosen, correct, is_correct, msg = grade_question(q, request.form)
            c = db()
            c.execute(
                "INSERT INTO attempts(bank_id,question,chosen,correct,is_correct,created) VALUES(?,?,?,?,?,?)",
                (
                    bank_id,
                    q["question"],
                    chosen,
                    correct,
                    is_correct,
                    datetime.now().isoformat(timespec="minutes"),
                ),
            )
            c.commit()
            c.close()
            flash(msg)

        return redirect(url_for("quiz", bank_id=bank_id, n=n_param + 1))

    if "quiz_ids" not in session or session.get("quiz_bank") != bank_id:
        ids = list(range(len(qs)))
        random.shuffle(ids)
        session["quiz_ids"] = ids[: min(15, len(ids))]
        session["quiz_bank"] = bank_id

    ids = [i for i in session["quiz_ids"] if 0 <= i < len(qs)]
    if not ids:
        ids = list(range(len(qs)))

    idx = int(request.args.get("n", 0))
    if idx >= len(ids):
        idx = 0

    qidx = ids[idx]
    q = qs[qidx]

    return render_template(
        "quiz.html",
        bank=row,
        q=q,
        qidx=qidx,
        n=idx,
        total=len(ids),
    )


@app.route("/flashcards/<int:bank_id>")
def flashcards(bank_id):
    row, qs = load_bank(bank_id)
    if not row:
        return redirect(url_for("index"))
    return render_template("flashcards.html", bank=row, qs=qs)


@app.route("/tutor/<int:bank_id>", methods=["GET", "POST"])
def tutor(bank_id):
    row, qs = load_bank(bank_id)
    if not row:
        return redirect(url_for("index"))

    answer = None
    selected = None

    if request.method == "POST" and qs:
        selected = int(request.form.get("qidx", 0))
        if 0 <= selected < len(qs):
            q = qs[selected]
            if q.get("answer"):
                correct_opt = (q.get("options") or {}).get(q["answer"], "")
                extra = f": {correct_opt}" if correct_opt else ""
                answer = (
                    f"الإجابة المسجلة هي {q['answer']}{extra}. "
                    "هذا شرح محلي مبني على مفتاح الإجابة في الملف وليس نموذجًا توليديًا."
                )
            else:
                answer = (
                    "لا يوجد مفتاح إجابة لهذا السؤال في ملف PDF. "
                    "أضف Answer Key أو راجع المصدر الدراسي."
                )

    return render_template(
        "tutor.html",
        bank=row,
        qs=qs,
        answer=answer,
        selected=selected,
    )


@app.route("/export/<int:bank_id>")
def export(bank_id):
    row, qs = load_bank(bank_id)
    if not row:
        return redirect(url_for("index"))

    s = io.StringIO()
    w = csv.writer(s)
    w.writerow(["Number", "Type", "Question", "A", "B", "C", "D", "Answer"])

    for q in qs:
        opts = q.get("options") or {}
        w.writerow(
            [q.get("number", ""), q.get("type", "mcq"), q.get("question", "")]
            + [opts.get(x, "") for x in "ABCD"]
            + [q.get("answer", "")]
        )

    mem = io.BytesIO(s.getvalue().encode("utf-8-sig"))
    mem.seek(0)

    return send_file(
        mem,
        mimetype="text/csv",
        as_attachment=True,
        download_name="BASMA_questions.csv",
    )


@app.route("/delete/<int:bank_id>", methods=["POST"])
def delete(bank_id):
    c = db()
    c.execute("DELETE FROM banks WHERE id=?", (bank_id,))
    c.execute("DELETE FROM attempts WHERE bank_id=?", (bank_id,))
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
        debug=False,
    )
