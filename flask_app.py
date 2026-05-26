
from flask import Flask, request, jsonify, render_template_string
import sqlite3, re, pandas as pd, ollama

app = Flask(__name__)

MODEL_NAME  = "llama3.1"
NUM_PREDICT = 150
DB_PATH     = r"C:\Users\dcfbh\OneDrive\Desktop\NLP2SQL\jan_aadhaar.db"

def get_db_connection():
    c = sqlite3.connect(DB_PATH)
    c.execute("PRAGMA foreign_keys = ON;")
    return c

def get_relevant_schema(question, connection):
    q = question.lower()
    table_keywords = {
        "family"          : ["family","families","district","bpl","apl","house",
                             "income","caste","religion","pucca","kaccha"],
        "members"         : ["member","members","female","male","gender","age",
                             "disabled","disability","widow","student","farmer",
                             "illiterate","occupation","marital","kyc","verified"],
        "schemes"         : ["scheme","schemes","yojana"],
        "enrollments"     : ["enroll","enrolled","enrollment","active","inactive"],
        "dbt_transactions": ["dbt","transaction","amount","disbursed","payment","bank"],
        "services"        : ["service","services","online","offline","certificate"],
    }
    relevant = set()
    for table, keywords in table_keywords.items():
        if any(kw in q for kw in keywords):
            relevant.add(table)
    if len(relevant) > 1:
        relevant.add("family")
    if not relevant:
        relevant = {"family"}
    schema_text = ""
    for tbl in ["family","schemes","members","enrollments","dbt_transactions","services"]:
        if tbl in relevant:
            schema_text += f"Table: {tbl}\n"
            cols = pd.read_sql(f"PRAGMA table_info({tbl})", connection)
            for _, row in cols.iterrows():
                schema_text += f"  - {row['name']}\n"
    return schema_text

case_corrections = {
    "'male'":"'Male'","'female'":"'Female'",
    "'bpl'":"'BPL'","'apl'":"'APL'",
    "'yes'":"'Yes'","'no'":"'No'",
    "'pucca'":"'Pucca'","'kaccha'":"'Kaccha'",
    "'success'":"'Success'","'failed'":"'Failed'",
    "'pending'":"'Pending'","'completed'":"'Completed'",
    "'rejected'":"'Rejected'","'online'":"'Online'",
    "'offline'":"'Offline'","'csc'":"'CSC'",
    "'active'":"'Active'","'inactive'":"'Inactive'",
    "'widowed'":"'Widowed'","'farmer'":"'Farmer'",
    "'student'":"'Student'","'obc'":"'OBC'",
    "'sc'":"'SC'","'st'":"'ST'",
    "'verified'":"'Verified'","'not done'":"'Not Done'",
}

def fix_sql_case(sql):
    for wrong, correct in case_corrections.items():
        sql = re.sub(re.escape(wrong), correct, sql, flags=re.IGNORECASE)
    return sql

def fix_sql_structure(sql):
    for col, alias in [
        ("district","f"),("tehsil","f"),("religion","f"),
        ("caste_category","f"),("bpl_status","f"),
        ("house_type","f"),("annual_income","f"),
    ]:
        sql = re.sub(rf"\bGROUP BY\s+{col}\b",
                     f"GROUP BY {alias}.{col}", sql, flags=re.IGNORECASE)
        sql = re.sub(rf"\bORDER BY\s+{col}\b",
                     f"ORDER BY {alias}.{col}", sql, flags=re.IGNORECASE)
        sql = re.sub(rf"\bSELECT\s+{col}\b",
                     f"SELECT {alias}.{col}", sql, flags=re.IGNORECASE)
    for col, alias in [
        ("gender","m"),("age","m"),("disability","m"),
        ("occupation","m"),("education","m"),
        ("kyc_status","m"),("marital_status","m"),
    ]:
        sql = re.sub(rf"\bGROUP BY\s+{col}\b",
                     f"GROUP BY {alias}.{col}", sql, flags=re.IGNORECASE)
        sql = re.sub(rf"\bORDER BY\s+{col}\b",
                     f"ORDER BY {alias}.{col}", sql, flags=re.IGNORECASE)
    if ("SUM(" in sql.upper() and
        "dbt_transactions" in sql.lower() and
        "transaction_status" not in sql.lower()):
        sql = sql.rstrip(";").strip()
        if "WHERE" in sql.upper():
            sql += " AND d.transaction_status = 'Success';"
        else:
            sql += " WHERE d.transaction_status = 'Success';"
    def fix_date(match):
        d, m, y = match.group(1), match.group(2), match.group(3)
        return f"'{y}-{m}-{d}'"
    sql = re.sub(r"'(\d{2})-(\d{2})-(\d{4})'", fix_date, sql)
    sql = re.sub(r"\bSUM\(([^)]+)\)", r"COALESCE(SUM(\1), 0)", sql)
    return sql

def extract_sql(raw):
    text = raw.strip()
    text = re.sub(r"```sql","",text,flags=re.IGNORECASE)
    text = re.sub(r"```","",text).strip()
    m = re.search(r"(SELECT\b.+)", text, re.IGNORECASE|re.DOTALL)
    if m: text = m.group(1).strip()
    lines, sql_lines = text.split("\n"), []
    for line in lines:
        s = line.strip()
        if s.startswith("--"): break
        if s == "" and sql_lines: break
        if s: sql_lines.append(s)
    return " ".join(" ".join(sql_lines).split()).rstrip(";") + ";"

def validate_sql(sql, connection):
    sql = sql.strip()
    if not sql.upper().startswith("SELECT"):
        return False, "Only SELECT allowed"
    for word in ["DROP","DELETE","UPDATE","INSERT","ALTER","TRUNCATE"]:
        if re.search(r"\b"+word+r"\b", sql.upper()):
            return False, f"Blocked: {word}"
    known = ["family","members","schemes","enrollments","dbt_transactions","services"]
    if not any(t in sql.lower() for t in known):
        return False, "No known table found"
    try:
        connection.execute(sql)
        return True, sql
    except Exception as e:
        return False, str(e)

FEW_SHOT = """Q: How many BPL families?
SQL: SELECT COUNT(*) FROM family WHERE bpl_status = 'BPL';
Q: How many female members?
SQL: SELECT COUNT(*) FROM members WHERE gender = 'Female';
Q: How many KYC verified members?
SQL: SELECT COUNT(*) FROM members WHERE kyc_status = 'Verified';
Q: Which district has most BPL families?
SQL: SELECT district, COUNT(*) AS cnt FROM family WHERE bpl_status = 'BPL' GROUP BY district ORDER BY cnt DESC LIMIT 1;
Q: How many illiterate members in BPL families?
SQL: SELECT COUNT(*) FROM members m JOIN family f ON m.family_id = f.family_id WHERE m.education = 'Illiterate' AND f.bpl_status = 'BPL';
Q: Which district has highest number of disabled members?
SQL: SELECT f.district, COUNT(*) AS cnt FROM members m JOIN family f ON m.family_id = f.family_id WHERE m.disability = 'Yes' GROUP BY f.district ORDER BY cnt DESC LIMIT 1;
Q: Total DBT amount received by disabled members in BPL families?
SQL: SELECT COALESCE(SUM(d.amount), 0) FROM dbt_transactions d JOIN members m ON d.individual_id = m.individual_id JOIN family f ON d.family_id = f.family_id WHERE m.disability = 'Yes' AND f.bpl_status = 'BPL' AND d.transaction_status = 'Success';
"""

def run_pipeline(question):
    conn   = get_db_connection()
    schema = get_relevant_schema(question, conn)
    prompt = f"""SQLite expert. Output ONLY SQL. End with semicolon.
VALUES: bpl_status='BPL'/'APL' | gender='Male'/'Female' | kyc_status='Verified'/'Pending'/'Not Done'
district,bpl_status,caste_category,tehsil,religion ONLY in family — always use f.district, f.caste_category etc
gender,age,disability,occupation,education,kyc_status ONLY in members — always use m.gender, m.age etc
GROUP BY district → always write GROUP BY f.district
SUM(amount) on dbt_transactions → always add AND d.transaction_status = 'Success'
JOIN members and family: ON members.family_id = family.family_id
JOIN dbt and family: ON dbt_transactions.family_id = family.family_id
{FEW_SHOT}
{schema}
Question: {question}
SQL:"""
    r   = ollama.generate(model=MODEL_NAME, prompt=prompt,
                          options={"temperature":0.0,"num_predict":150,
                                   "stop":["--","```","Question:","\n\n"]})
    sql = fix_sql_structure(fix_sql_case(extract_sql(r["response"])))
    is_val, msg = validate_sql(sql, conn)
    if not is_val:
        conn.close()
        return {"sql": sql, "error": msg, "result": None, "type": "error"}
    result = pd.read_sql(sql.rstrip(";"), conn)
    conn.close()
    if result.shape == (1,1):
        result_text = f"{result.columns[0]} = {result.iloc[0,0]}"
        return {"sql": sql, "error": None, "result": result_text, "type": "scalar"}
    return {"sql": sql, "error": None,
            "result": result.to_html(index=False, classes="table"),
            "type": "table"}

HTML_PAGE = """
<!DOCTYPE html>
<html>
<head>
    <title>Jan Aadhaar NLP to SQL</title>
    <style>
        body { font-family: Arial, sans-serif; max-width: 1000px;
               margin: 40px auto; padding: 20px; background: #f5f5f5; }
        h1   { color: #1a5276; }
        h3   { color: #555; }
        input[type=text] { width: 75%; padding: 12px; font-size: 16px;
                           border: 2px solid #1a5276; border-radius: 6px; }
        button { padding: 12px 24px; font-size: 16px; background: #1a5276;
                 color: white; border: none; border-radius: 6px; cursor: pointer; }
        button:hover { background: #154360; }
        .box  { background: white; padding: 16px; border-radius: 8px;
                margin-top: 16px; box-shadow: 0 2px 6px rgba(0,0,0,0.1); }
        .sql  { background: #1e1e1e; color: #00ff88; padding: 14px;
                border-radius: 6px; font-family: monospace; font-size: 14px; }
        .table { border-collapse: collapse; width: 100%; }
        .table th { background: #1a5276; color: white; padding: 8px; }
        .table td { border: 1px solid #ddd; padding: 8px; }
        .table tr:nth-child(even) { background: #f2f2f2; }
        .error { color: red; font-weight: bold; }
        .spinner { display: none; color: #1a5276; font-size: 18px; margin-top: 10px; }
        .examples { margin-top: 10px; }
        .ex-btn { background: #eaf2ff; color: #1a5276; border: 1px solid #1a5276;
                  margin: 4px; padding: 6px 12px; font-size: 13px;
                  border-radius: 4px; cursor: pointer; }
    </style>
</head>
<body>
    <h1>🏛️ Jan Aadhaar NLP → SQL</h1>
    <h3>Rajasthan Government Family Welfare Database</h3>
    <p>Ask in plain English — get instant SQL and results!</p>
    <div>
        <input type="text" id="question"
               placeholder="e.g. How many BPL families in Jaipur?" />
        <button onclick="runQuery()">🔍 Run</button>
    </div>
    <div class="examples">
        <b>Try:</b>
        <button class="ex-btn" onclick="setQ(this)">How many BPL families?</button>
        <button class="ex-btn" onclick="setQ(this)">How many KYC verified members?</button>
        <button class="ex-btn" onclick="setQ(this)">Which district has most BPL families?</button>
        <button class="ex-btn" onclick="setQ(this)">Which district has most disabled members?</button>
        <button class="ex-btn" onclick="setQ(this)">Total DBT amount in Jaipur?</button>
        <button class="ex-btn" onclick="setQ(this)">How many illiterate members in BPL families?</button>
    </div>
    <div class="spinner" id="spinner">⏳ Generating SQL... please wait 30-60 seconds</div>
    <div id="output"></div>
    <script>
        function setQ(btn) {
            document.getElementById("question").value = btn.innerText;
        }
        function runQuery() {
            var q = document.getElementById("question").value.trim();
            if (!q) return;
            document.getElementById("spinner").style.display = "block";
            document.getElementById("output").innerHTML = "";
            fetch("/query", {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({question: q})
            })
            .then(r => r.json())
            .then(data => {
                document.getElementById("spinner").style.display = "none";
                var html = "<div class='box'><b>📝 SQL:</b><div class='sql'>"
                           + data.sql + "</div></div>";
                if (data.error) {
                    html += "<div class='box error'>❌ " + data.error + "</div>";
                } else if (data.type === "scalar") {
                    html += "<div class='box'><b>📊 Result:</b><br><h2>"
                            + data.result + "</h2></div>";
                } else {
                    html += "<div class='box'><b>📊 Results:</b><br>"
                            + data.result + "</div>";
                }
                document.getElementById("output").innerHTML = html;
            })
            .catch(err => {
                document.getElementById("spinner").style.display = "none";
                document.getElementById("output").innerHTML =
                    "<div class='box error'>❌ Error: " + err + "</div>";
            });
        }
        document.getElementById("question").addEventListener("keypress", function(e) {
            if (e.key === "Enter") runQuery();
        });
    </script>
</body>
</html>
"""

@app.route("/")
def index():
    return render_template_string(HTML_PAGE)

@app.route("/query", methods=["POST"])
def query():
    data     = request.get_json()
    question = data.get("question", "")
    result   = run_pipeline(question)
    return jsonify(result)

if __name__ == "__main__":
    app.run(debug=False, port=5000)
