import re
import io
import csv
from collections import Counter
from difflib import SequenceMatcher
from flask import Flask, request, render_template_string, send_file
from pypdf import PdfReader

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 40 * 1024 * 1024

CSS = r'''@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Arabic:wght@400;500;600;700&family=Manrope:wght@400;500;600;700;800&display=swap');
*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 85% 0%,#1d2b3d 0,#0b111b 38%,#080d15 100%);color:#edf2f7;font-family:'IBM Plex Sans Arabic',sans-serif;min-height:100vh}.wrap{max-width:1100px;margin:auto;padding:28px 18px 55px}.hero,.panel,.metric{border:1px solid #29394c;background:rgba(17,27,40,.88);border-radius:19px}.hero{padding:27px 28px;margin-bottom:18px;background:linear-gradient(120deg,rgba(24,39,57,.97),rgba(14,22,33,.9))}.eyebrow{color:#c8ad76;font-size:12px;letter-spacing:2px;font-weight:700}.hero h1{font:800 40px Manrope,sans-serif;margin:8px 0;color:#f6f2e9}.hero p,.muted{color:#aab8c8}.panel{padding:20px;margin:14px 0}.panel h2,.panel h3{margin:0 0 12px;color:#f1e8d5}.upload{border:1px dashed #61748a;border-radius:15px;padding:20px;background:#121e2c}.input{display:block;width:100%;margin:12px 0;color:#dce5ef}.btn{display:inline-block;background:linear-gradient(90deg,#c8ad76,#a88951);color:#101722;border:0;border-radius:11px;padding:12px 22px;font-weight:800;font-size:15px;cursor:pointer}.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}.metric{padding:16px;min-height:100px;background:linear-gradient(145deg,#172536,#101a27)}.num{font:800 29px Manrope;color:#e7d4a4}.lbl{font-size:12px;color:#aab8c8}.row{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}.bar{height:10px;background:#263648;border-radius:20px;overflow:hidden;margin:7px 0 14px}.bar span{display:block;height:100%;background:linear-gradient(90deg,#a88951,#e7d4a4)}.pill{display:inline-block;border:1px solid #44546a;border-radius:99px;padding:4px 10px;color:#d8c69b;font-size:12px;margin:3px}.warn{color:#e8c98c;background:#332b1c;border:1px solid #655132;padding:12px;border-radius:12px}.ok{color:#b9dfc6;background:#183326;border:1px solid #315b43;padding:12px;border-radius:12px}table{width:100%;border-collapse:collapse;font-size:14px}td,th{text-align:right;padding:10px;border-bottom:1px solid #29394c}th{color:#e7d4a4}pre,.textdump{white-space:pre-wrap;overflow-wrap:anywhere;color:#cbd5e1;background:#0b1420;border:1px solid #29394c;border-radius:12px;padding:13px;max-height:420px;overflow:auto}.small{font-size:12px;color:#9eafc1}.two{display:grid;grid-template-columns:1fr 1fr;gap:14px}a{color:#e7d4a4}@media(max-width:700px){.grid,.row{grid-template-columns:repeat(2,1fr)}.two{grid-template-columns:1fr}.hero h1{font-size:34px}.wrap{padding:15px 12px 35px}}'''

PAGE = r'''<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>BASMA | Exam Intelligence</title><style>{{ css|safe }}</style></head><body><main class="wrap">
<section class="hero"><div class="eyebrow">EXAM INTELLIGENCE • STUDY SMARTER</div><h1>BASMA<span style="color:#c8ad76">.</span></h1><p>حلّل بنك الامتحان، اكتشف الأنماط، وذاكر بذكاء بدل ما تضيّع وقتك في الحفظ العشوائي.</p></section>
<section class="panel"><h3>ارفع بنك الامتحان</h3><form class="upload" method="post" enctype="multipart/form-data"><input class="input" type="file" name="pdf" accept="application/pdf" required><button class="btn" type="submit">ابدأ التحليل ✦</button><p class="small">يدعم ملفات PDF النصية حتى 40MB. الملفات المصوّرة تحتاج OCR.</p></form></section>
{% if error %}<section class="panel warn">{{ error }}</section>{% endif %}
{% if result %}<section class="panel"><h2>نتائج تحليل: {{ filename }}</h2><div class="grid"><div class="metric"><div class="num">{{ pages }}</div><div class="lbl">عدد الصفحات</div></div><div class="metric"><div class="num">{{ total }}</div><div class="lbl">أسئلة تم تحليلها</div></div><div class="metric"><div class="num">{{ textpages }}</div><div class="lbl">صفحات بها نص</div></div><div class="metric"><div class="num">{{ similar|length }}</div><div class="lbl">تشابهات محتملة</div></div></div></section>
<section class="two"><div class="panel"><h3>توزيع الإجابات الصحيحة</h3><div class="row">{% for l in 'ABCD' %}<div class="metric"><div class="num">{{ counts[l] }}</div><div class="lbl">الإجابة {{ l }}</div></div>{% endfor %}</div>{% for l in 'ABCD' %}<p>{{ l }} — {{ counts[l] }} ({{ (counts[l]*100/total)|round(1) if total else 0 }}%)</p><div class="bar"><span style="width:{{ counts[l]*100/total if total else 0 }}%"></span></div>{% endfor %}</div>
<div class="panel"><h3>تحليل طول الاختيارات</h3><div class="metric"><div class="num">{{ longest }}/{{ comparable }}</div><div class="lbl">الإجابة الصحيحة الأطول أو المتعادلة</div></div><p>الأطول وحدها: <b>{{ unique }}</b></p><p class="warn">لا تستخدم طول الاختيار كقاعدة للتخمين؛ المقارنة نصية تقريبية وليست دليلًا على الإجابة.</p></div></section>
<section class="panel"><h3>أكثر الموضوعات ظهورًا</h3>{% for name,n in topics %}<p>{{ name }} — {{ n }}</p><div class="bar"><span style="width:{{ n*100/max_topic if max_topic else 0 }}%"></span></div>{% endfor %}<p class="small">الأرقام تمثل مرات ظهور كلمات مفتاحية، وليست عدد أسئلة مؤكدة.</p></section>
<section class="panel"><h3>أسئلة متشابهة محتملة</h3>{% if similar %}<ul>{% for x,y,r in similar %}<li>السؤال {{ x }} والسؤال {{ y }} — تشابه نصي {{ (r*100)|round|int }}%</li>{% endfor %}</ul>{% else %}<p>لم يظهر تشابه نصي قوي بين الأسئلة المستخرجة.</p>{% endif %}</section>
<section class="panel"><h3>الأسئلة والإجابات المستخرجة</h3><div style="overflow-x:auto"><table><thead><tr><th>رقم</th><th>السؤال</th><th>الإجابة</th><th>الصفحة</th></tr></thead><tbody>{% for q in questions %}<tr><td>{{ q.number }}</td><td>{{ q.question }}</td><td>{{ q.answer }}) {{ q.options.get(q.answer,'') }}</td><td>{{ q.page }}</td></tr>{% endfor %}</tbody></table></div><form method="post" action="/export"><input type="hidden" name="data" value="{{ csvdata }}"><button class="btn" type="submit">تحميل الأسئلة CSV</button></form></section>
<section class="panel"><h3>ملاحظات مهمة</h3><p class="small">التحليل يعتمد على النص الذي أمكن استخراجه من PDF، ويبحث عن أسئلة مرقمة واختيارات A) إلى D) وسطر Answer: A/B/C/D. النتائج إحصائية وصفية ولا تتنبأ بالامتحان الفعلي.</p><a href="/">تحليل ملف آخر</a></section>{% endif %}
{% if not result and not error %}<section class="panel"><h3>ماذا يقدم BASMA؟</h3><span class="pill">توزيع A / B / C / D</span><span class="pill">تحليل طول الاختيارات</span><span class="pill">الموضوعات المتكررة</span><span class="pill">الأسئلة المتشابهة</span><span class="pill">تصدير CSV</span><p class="small">ارفع ملف البنك لبدء التحليل. لا يخمّن BASMA الإجابات غير الموجودة في الملف.</p></section>{% endif %}
</main></body></html>'''

def normalize(s): return re.sub(r'\s+', ' ', s).strip()
def extract_pdf(data):
    reader = PdfReader(io.BytesIO(data))
    pages=[]
    for page in reader.pages:
        try: pages.append(page.extract_text() or '')
        except Exception: pages.append('')
    return pages

def split_question_blocks(text):
    matches=list(re.finditer(r'(?m)^\s*(\d{1,3})[.)]\s+',text))
    blocks=[]
    for i,m in enumerate(matches):
        end=matches[i+1].start() if i+1<len(matches) else len(text)
        block=text[m.start():end]
        if re.search(r'(?i)\bAnswer\s*:',block): blocks.append((int(m.group(1)),block))
    return blocks

def parse_mcqs(pages):
    found=[]
    for page_no,page in enumerate(pages,1):
        for qnum,block in split_question_blocks(page):
            ans=re.search(r'(?i)\bAnswer\s*:\s*([ABCD])\b',block)
            if not ans: continue
            matches=list(re.finditer(r'(?m)(?:^|\s)([ABCD])\)\s*',block))
            opts={}
            for j,m in enumerate(matches):
                end=matches[j+1].start() if j+1<len(matches) else ans.start()
                val=normalize(block[m.end():end])
                val=re.sub(r'(?i)\bAnswer\s*:.*$','',val).strip()
                if val: opts[m.group(1)]=val
            if len(opts)>=3:
                qstart=matches[0].start() if matches else ans.start()
                question=normalize(re.sub(r'(?is)^\s*\d+[.)]\s*','',block[:qstart]))
                found.append({'number':qnum,'page':page_no,'question':question,'options':opts,'answer':ans.group(1).upper()})
    return found

def analyze(pages):
    full='\n'.join(pages); qs=parse_mcqs(pages); counts=Counter(q['answer'] for q in qs)
    comparable=longest=unique=0
    for q in qs:
        if q['answer'] not in q['options']: continue
        lens={k:len(v) for k,v in q['options'].items()}; mx=max(lens.values()); comparable+=1
        if lens[q['answer']]==mx:
            longest+=1
            if list(lens.values()).count(mx)==1: unique+=1
    pairs=[]
    for i,a in enumerate(qs):
        if len(a['question'])<20: continue
        for b in qs[i+1:]:
            if len(b['question'])<20: continue
            ratio=SequenceMatcher(None,a['question'].lower(),b['question'].lower()).ratio()
            if ratio>=.82: pairs.append((a['number'],b['number'],ratio))
    keywords={'Search algorithms':['breadth-first','depth-first','uniform cost','greedy','a*','forward chaining','backward chaining','heuristic'],'Machine learning':['supervised','unsupervised','reinforcement','clustering','classification','regression','overfitting','underfitting'],'Python libraries':['numpy','pandas','matplotlib','scikit-learn','sklearn','dataframe','series'],'Model workflow':['fit()','predict()','transform()','train','test','scaling','preprocessing'],'AI foundations':['agent','environment','goal state','transition model','path cost']}
    low=full.lower(); topics=Counter({k:sum(low.count(t) for t in terms) for k,terms in keywords.items()})
    return full,qs,counts,comparable,longest,unique,pairs[:30],topics

@app.route('/',methods=['GET','POST'])
def home():
    ctx={'css':CSS,'result':False,'error':None}
    if request.method=='POST':
        f=request.files.get('pdf')
        if not f or not f.filename.lower().endswith('.pdf'):
            ctx['error']='من فضلك اختر ملف PDF صحيح.'
        else:
            try:
                pages=extract_pdf(f.read()); full,qs,counts,comp,longest,unique,pairs,topics=analyze(pages)
                if not full.strip(): ctx['error']='لم أستطع استخراج نص من الملف. يبدو أنه PDF مصوّر ويحتاج OCR.'
                else:
                    buf=io.StringIO(); w=csv.writer(buf); w.writerow(['Question','Correct answer','Correct option text','Page'])
                    for q in qs: w.writerow([q['question'],q['answer'],q['options'].get(q['answer'],''),q['page']])
                    import base64
                    ctx.update(result=True,filename=f.filename,pages=len(pages),total=len(qs),textpages=sum(bool(p.strip()) for p in pages),counts=counts,comparable=comp,longest=longest,unique=unique,similar=pairs,topics=topics.most_common(),max_topic=max(topics.values()) if topics else 0,questions=qs,csvdata=base64.b64encode(buf.getvalue().encode('utf-8-sig')).decode())
            except Exception as e: ctx['error']=f'حدث خطأ أثناء قراءة الملف: {e}'
    return render_template_string(PAGE,**ctx)

@app.route('/export',methods=['POST'])
def export():
    import base64
    raw=base64.b64decode(request.form.get('data',''))
    return send_file(io.BytesIO(raw),mimetype='text/csv',as_attachment=True,download_name='basma_questions.csv')

if __name__=='__main__':
    print('\nBASMA is running. Open: http://127.0.0.1:5000\n')
    app.run(host='0.0.0.0',port=5000,debug=False)
