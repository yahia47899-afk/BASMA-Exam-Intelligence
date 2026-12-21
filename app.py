from flask import Flask, render_template, request, redirect, url_for, session, send_file, flash
from pypdf import PdfReader
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from werkzeug.utils import secure_filename
import sqlite3, os, re, csv, io, json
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

STOP_WORDS = set(
    "what which when where who why how the a an is are was were of in on to for with from and or as by this that these those below does picture show write explain than then into over under also very more most some such each every their there them they have has had can could will would should".split()
)

TF_ABSOLUTES = ("always", "never", "only", "must", "all", "none", "every", "cannot", "impossible")
TF_SOFT = ("generally", "often", "may", "can", "usually", "sometimes", "typically", "mostly")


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


def _tokenize(text, min_len=4):
    words = re.findall(r"[A-Za-z][A-Za-z0-9_\-()]{%d,}" % (min_len - 1), (text or "").lower())
    return [w.strip("()_-") for w in words if w.strip("()_-") not in STOP_WORDS and len(w.strip("()_-")) >= min_len]


def _normalize_tf(val):
    v = (val or "").strip().upper()
    if v in ("T", "TRUE", "صح", "صحيح"):
        return "TRUE"
    if v in ("F", "FALSE", "خطأ", "غلط"):
        return "FALSE"
    return ""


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

        if re.search(r"(?i)\b(true\s*/\s*false|t\s*/\s*f)\b", txt):
            current_part = "tf"
        elif re.search(r"(?i)\bpart\s*2\b.*matching|\bmatching\b", txt):
            current_part = "matching"
        elif re.search(r"(?i)\bpart\s*3\b.*search|\bsearch\s+problems\b", txt):
            current_part = "search_problem"
        elif re.search(r"(?i)\bpart\s*4\b|\bbreadth\s+first\b|\bdepth\s+first\b", txt):
            current_part = "tree_traversal"
        elif re.search(r"(?i)\bpart\s*5\b|\bessay\s+questions\b", txt):
            current_part = "essay_visual"

        matching_answers_all = re.findall(r"(?im)^\s*answers?\s*:\s*([^\n]+)$", txt)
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

        starts = list(re.finditer(r"(?m)^\s*(?:Q(?:uestion)?\s*)?(\d{1,4})\s*[\.\)\-:]\s+", txt))
        for i, m in enumerate(starts):
            chunk = txt[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(txt)].strip()
            if re.match(r"(?i)^match\s+(every|each)\b", chunk):
                continue

            ans_essay = re.search(r"(?is)\banswers?\s*:\s*(.+)$", chunk)
            ans_tf = re.search(
                r"(?im)^\s*(?:answer|ans|correct answer|key)\s*[:\-]?\s*[\(\[]?(TRUE|FALSE|T|F|صح|خطأ)[\)\]]?\s*$",
                chunk,
            )
            ans_mcq = re.search(
                r"(?im)^\s*(?:answer|ans|correct answer|key)\s*[:\-]?\s*[\(\[]?([A-D])[\)\]]?\s*$",
                chunk,
            )

            answer_text = re.sub(r"\s+", " ", ans_essay.group(1).strip()) if ans_essay else ""
            if ans_essay:
                chunk = chunk[:ans_essay.start()].strip()

            answer_tf = _normalize_tf(ans_tf.group(1)) if ans_tf else ""
            if ans_tf:
                chunk = chunk[:ans_tf.start()].strip()

            answer_mcq = ans_mcq.group(1).upper() if ans_mcq else ""
            if ans_mcq:
                chunk = chunk[:ans_mcq.start()].strip()

            matches = list(re.finditer(r"(?i)(?<![A-Za-z0-9])[\(\[]?([A-D])[\)\].:\-]\s+", chunk))
            opts = {}
            if len(matches) >= 2:
                q_text = chunk[:matches[0].start()].strip()
                for j, om in enumerate(matches):
                    val = chunk[om.end(): matches[j + 1].start() if j + 1 < len(matches) else len(chunk)].strip()
                    opts[om.group(1).upper()] = re.sub(r"\s+", " ", val).strip()
            else:
                q_text = chunk

            q_text = re.sub(r"\s+", " ", q_text).strip()
            if not q_text:
                continue

            has_search_fields = bool(re.search(
                r"(?i)\b(initial state|goal state|path cost|transition model)\s*[:\-]",
                chunk,
            ))
            has_tree_fields = bool(re.search(
                r"(?i)\b(find the (bfs|dfs)|traverse.*(bfs|dfs)|traversal order)\b",
                chunk,
            ))
            has_tf_inline = bool(re.search(
                r"(?i)\b(true\s*/\s*false|t\s*/\s*f|\(t/f\)|\[t/f\])\b",
                q_text,
            ))

            if len(opts) >= 2 or (answer_mcq and not answer_text and not answer_tf):
                q_type = "mcq"
                ans_val = answer_mcq
            elif answer_tf or (current_part == "tf" and not answer_text and not has_search_fields and not has_tree_fields) or (has_tf_inline and not answer_text):
                q_type = "tf"
                ans_val = answer_tf or _normalize_tf(answer_text)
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
                "image": img_url if q_type not in ("mcq", "tf") else None,
                "page": page_num,
            })

    return out


def extract_bank_shortcuts(qs):
    """اكتشاف ثغرات البصمجة وروابط الحفظ تلقائيًا لأي بنك أسئلة."""
    # 1) Keyword Lift في أسئلة الـ MCQ
    pos_counts = Counter()
    neg_counts = Counter()
    pos_examples = defaultdict(list)
    total_pos = 0
    total_neg = 0

    # 2) Stem -> Answer Cues
    cue_pairs = Counter()
    cue_examples = defaultdict(list)

    # 3) T/F Polarity Hints
    tf_abs = Counter()
    tf_soft = Counter()
    tf_total = 0

    # 4) Visual / Essay Hooks
    visual_hooks = []

    for q in qs:
        q_type = q.get("type", "mcq")
        q_num = q.get("number", "")
        q_text = q.get("question") or ""
        ans = (q.get("answer") or "").strip()

        if q_type == "mcq" and ans in "ABCD":
            opts = q.get("options") or {}
            stem_words = set(_tokenize(q_text, min_len=4))
            ans_text = opts.get(ans, "")
            ans_words = set(_tokenize(ans_text, min_len=3))

            for k, v in opts.items():
                words = set(_tokenize(v, min_len=3))
                if k == ans:
                    total_pos += 1
                    for w in words:
                        pos_counts[w] += 1
                        if len(pos_examples[w]) < 3 and q_num not in pos_examples[w]:
                            pos_examples[w].append(q_num)
                else:
                    total_neg += 1
                    for w in words:
                        neg_counts[w] += 1

            for sw in stem_words:
                for aw in ans_words:
                    if sw != aw:
                        cue_pairs[(sw, aw)] += 1
                        if len(cue_examples[(sw, aw)]) < 2 and q_num not in cue_examples[(sw, aw)]:
                            cue_examples[(sw, aw)].append(q_num)

        elif q_type == "tf" and ans in ("TRUE", "FALSE"):
            tf_total += 1
            ql = q_text.lower()
            if any(re.search(rf"\b{w}\b", ql) for w in TF_ABSOLUTES):
                tf_abs[ans] += 1
            if any(re.search(rf"\b{w}\b", ql) for w in TF_SOFT):
                tf_soft[ans] += 1

        elif q_type == "essay_visual" and ans:
            first_sent = re.split(r"(?<=[.!?])\s+", ans)[0].strip()
            hook = first_sent[:110] + ("..." if len(first_sent) > 110 else "")
            visual_hooks.append({"number": q_num, "hook": hook})

    # حساب الـ Lift للكلمات (نسبة ظهورها في الصح ÷ نسبة ظهورها في الغلط)
    keyword_lifts = []
    if total_pos > 0 and total_neg > 0:
        for w, pc in pos_counts.items():
            if pc < 2:
                continue
            nc = neg_counts.get(w, 0)
            p_rate = (pc + 0.5) / (total_pos + 1.0)
            n_rate = (nc + 0.5) / (total_neg + 1.0)
            lift = round(p_rate / n_rate, 2)
            precision = int(round((pc / (pc + nc)) * 100))
            if lift >= 1.8 and precision >= 55:
                keyword_lifts.append({
                    "word": w,
                    "correct_hits": pc,
                    "wrong_hits": nc,
                    "precision": precision,
                    "lift": lift,
                    "examples": pos_examples[w],
                })
        keyword_lifts.sort(key=lambda x: (x["precision"], x["correct_hits"], x["lift"]), reverse=True)
        keyword_lifts = keyword_lifts[:12]

    # أقوى روابط (كلمة في السؤال ← كلمة في الإجابة)
    stem_cues = []
    for (sw, aw), cnt in cue_pairs.most_common(12):
        if cnt < 2:
            continue
        stem_cues.append({
            "stem": sw,
            "answer": aw,
            "count": cnt,
            "examples": cue_examples[(sw, aw)],
        })

    tf_polarity_hints = {
        "total": tf_total,
        "absolutes_true": tf_abs["TRUE"],
        "absolutes_false": tf_abs["FALSE"],
        "soft_true": tf_soft["TRUE"],
        "soft_false": tf_soft["FALSE"],
    }

    return {
        "keyword_lifts": keyword_lifts,
        "stem_cues": stem_cues,
        "tf_polarity_hints": tf_polarity_hints,
        "visual_hooks": visual_hooks[:12],
    }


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
    for q in qs:
        for w in _tokenize(q.get("question") or "", min_len=4):
            words[w] += 1

    return {
        "total": len(qs),
        "by_type": dict(Counter(q.get("type", "mcq") for q in qs)),
        "with_answers": len(known),
        "distribution": dict(dist),
        "longest": lens["answer_longest"],
        "unique_longest": lens["uniquely_longest"],
        "topics": words.most_common(12),
        "duplicates": similarity_groups(qs),
        "shortcuts": extract_bank_shortcuts(qs),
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
        return chosen, correct, ok, ("إجابة صحيحة ✅" if ok else f"إجابة غير صحيحة. الإجابة المسجلة: {correct}")

    if q_type == "tf":
        chosen = _normalize_tf(form.get("choice")) or (form.get("choice") or "").strip().upper()
        correct = _normalize_tf(q.get("answer")) or (q.get("answer") or "").strip().upper()
        if not correct:
            return chosen, "", 0, "تم تسجيل إجابتك؛ لا يوجد مفتاح True/False لهذا السؤال في الملف."
        ok = int(chosen == correct)
        return chosen, correct, ok, ("إجابة صحيحة ✅" if ok else f"إجابة غير صحيحة. الإجابة المسجلة: {correct}")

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
        parts = [f"{f}: {(form.get(f) or '').strip()}" for f in ("initial_state", "goal_state", "path_cost", "path", "bfs", "dfs") if (form.get(f) or '').strip()]
        chosen_str = " | ".join(parts)
        correct_str = q.get("answer") or ""
        ratio = SequenceMatcher(None, _normalize(correct_str), _normalize(chosen_str)).ratio() if (correct_str and chosen_str) else 0.0
        ok = int(ratio >= 0.72)
        msg = f"تطابق جيد ({int(ratio*100)}%) ✅" if ok else f"نسبة التطابق {int(ratio*100)}%. الحل المرجعي: {correct_str or 'غير متوفر'}"
        return chosen_str, correct_str, ok, msg

    chosen_str = (form.get("essay_answer") or "").strip()
    correct_str = q.get("answer") or ""
    ok = 1 if form.get("self_grade", "0") == "1" else 0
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
                (request.form.get("bank_name") or name, name, datetime.now().isoformat(timespec="minutes"), 0, "[]"),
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

            c.execute("UPDATE banks SET total=?, raw=? WHERE id=?", (len(qs), json.dumps(qs, ensure_ascii=False), bid))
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
    attempts = c.execute("SELECT COUNT(*) n, COALESCE(SUM(is_correct), 0) ok FROM attempts WHERE bank_id=?", (bank_id,)).fetchone()
    c.close()
    return render_template("dashboard.html", bank=row, qs=qs, stats=stats, attempts=attempts)


@app.route("/quiz/<int:bank_id>", methods=["GET", "POST"])
def quiz(bank_id):
    row, qs = load_bank(bank_id)
    if not row or not qs:
        return redirect(url_for("index"))

    bank_total = len(qs)

    if request.method == "POST":
        qidx = int(request.form.get("qidx", "0"))
        n_param = int(request.form.get("n", "0"))
        q = qs[qidx] if 0 <= qidx < bank_total else None

        if q:
            chosen, correct, is_correct, msg = grade_question(q, request.form)
            c = db()
            c.execute(
                "INSERT INTO attempts(bank_id,question,chosen,correct,is_correct,created) VALUES(?,?,?,?,?,?)",
                (bank_id, f"[{qidx + 1}] {q.get('question', '')}", chosen, correct, is_correct, datetime.now().isoformat(timespec="minutes")),
            )
            c.commit()
            c.close()
            flash(msg)

        next_n = n_param + 1 if (n_param + 1) < bank_total else n_param
        return redirect(url_for("quiz", bank_id=bank_id, n=next_n))

    session["quiz_ids"] = list(range(bank_total))
    session["quiz_bank"] = bank_id

    try:
        idx = int(request.args.get("n", 0))
    except ValueError:
        idx = 0
    idx = max(0, min(idx, bank_total - 1))
    q = qs[idx]

    c = db()
    rows = c.execute("SELECT question, is_correct FROM attempts WHERE bank_id=? ORDER BY id ASC", (bank_id,)).fetchall()
    c.close()

    status_map = {}
    for r in rows:
        q_txt = r["question"] or ""
        if q_txt.startswith("[") and "]" in q_txt:
            prefix = q_txt[1:q_txt.find("]")]
            if prefix.isdigit():
                q_num_idx = int(prefix) - 1
                if 0 <= q_num_idx < bank_total:
                    status_map[q_num_idx] = "ok" if r["is_correct"] else "wrong"

    question_nav = [{"index": i, "number": i + 1, "status": status_map.get(i, "idle")} for i in range(bank_total)]
    return render_template("quiz.html", bank=row, q=q, qidx=idx, n=idx, total=bank_total, question_nav=question_nav)


@app.route("/quiz/<int:bank_id>/reset", methods=["POST"])
def reset_quiz(bank_id):
    row, _ = load_bank(bank_id)
    if not row:
        return redirect(url_for("index"))

    c = db()
    c.execute("DELETE FROM attempts WHERE bank_id=?", (bank_id,))
    c.commit()
    c.close()

    session.pop("quiz_ids", None)
    flash("تمت إعادة تعيين جميع الأسئلة إلى «لم يُحل». يمكنك بدء الاختبار من السؤال الأول.")
    return redirect(url_for("quiz", bank_id=bank_id, n=0))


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
                answer = f"الإجابة المسجلة هي {q['answer']}{extra}. شرح محلي مبني على مفتاح الإجابة."
            else:
                answer = "لا يوجد مفتاح إجابة لهذا السؤال في ملف PDF."
    return render_template("tutor.html", bank=row, qs=qs, answer=answer, selected=selected)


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
        w.writerow([q.get("number", ""), q.get("type", "mcq"), q.get("question", "")] + [opts.get(x, "") for x in "ABCD"] + [q.get("answer", "")])
    mem = io.BytesIO(s.getvalue().encode("utf-8-sig"))
    mem.seek(0)
    return send_file(mem, mimetype="text/csv", as_attachment=True, download_name="BASMA_questions.csv")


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
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
