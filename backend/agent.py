
import os
import sqlite3
import pandas as pd
import json
import google.generativeai as genai
from dotenv import load_dotenv
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import text, inspect

try:
    from .db import get_engine, get_db_uri
except ImportError:
    from db import get_engine, get_db_uri

# Check backend/.env first, then root .env
backend_env = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
root_env = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env')

if os.path.exists(backend_env):
    load_dotenv(backend_env)
elif os.path.exists(root_env):
    load_dotenv(root_env)
else:
    load_dotenv()

# 1. Database Configuration
# (Kept for reference, logic moved to main.py typically)

# 2. Setup AI (Direct SDK)
print("DEBUG: Checking GOOGLE_API_KEY...")
api_key = os.environ.get("GOOGLE_API_KEY")
if not api_key:
    print("DEBUG: GOOGLE_API_KEY MISSING!")
    raise ValueError("GOOGLE_API_KEY not found. Please set it in .env file.")
print("DEBUG: GOOGLE_API_KEY FOUND.")

# Configure GenAI
genai.configure(api_key=api_key)

# Models are tried in order. Each Gemini model has its OWN quota, so when one is
# rate-limited (429) or unavailable (404) we move on to the next.
# Override the whole list with GEMINI_MODELS="modelA,modelB" (or the first one with GEMINI_MODEL).
_default_models = ["gemini-2.0-flash", "gemini-flash-latest", "gemini-2.5-flash", "gemini-flash-lite-latest"]
_env_models = os.environ.get("GEMINI_MODELS") or os.environ.get("GEMINI_MODEL")
MODEL_CHAIN = (
    [m.strip() for m in _env_models.split(",") if m.strip()] if _env_models else _default_models
)
print(f"DEBUG: Gemini model chain: {MODEL_CHAIN}")

_models = {}          # name -> GenerativeModel
_cooldown_until = {}  # name -> timestamp until which we skip it (after quota/404)
COOLDOWN_SECONDS = 60
LLM_TIMEOUT_SECONDS = 20


def _get_model(name):
    if name not in _models:
        _models[name] = genai.GenerativeModel(name)
    return _models[name]


def _is_skippable_error(msg: str) -> bool:
    low = msg.lower()
    return any(k in low for k in ("429", "resourceexhausted", "quota", "404", "not found"))


def generate_with_fallback(prompt, generation_config):
    """Try each model in MODEL_CHAIN until one answers; skip ones that are over quota."""
    now = time.time()
    candidates = [m for m in MODEL_CHAIN if _cooldown_until.get(m, 0) <= now] or MODEL_CHAIN
    last_exc = None
    for name in candidates:
        try:
            t0 = time.time()
            # retry=None: don't let the SDK silently retry 429s for minutes;
            # timeout: cap each attempt so the whole chain stays under the client's 90s limit.
            resp = _get_model(name).generate_content(
                prompt,
                generation_config=generation_config,
                request_options={"retry": None, "timeout": LLM_TIMEOUT_SECONDS},
            )
            print(f"TIMING: Gemini {name} answered in {time.time() - t0:.1f}s")
            return resp
        except Exception as e:
            last_exc = e
            if _is_skippable_error(str(e)) or "deadline" in str(e).lower() or "timeout" in str(e).lower():
                print(f"DEBUG: Model {name} unavailable/over quota, trying next. ({str(e)[:120]})")
                _cooldown_until[name] = time.time() + COOLDOWN_SECONDS
                continue
            raise
    raise last_exc

def execute_sql_commands(sql_command: str, db_path: str):
    """
    Executes SQL using SQLAlchemy to support multiple dialects (SQLite, Postgres).
    """
    engine = get_engine(db_path)  # pooled & reused across requests
    datasets = []
    
    import sqlparse
    statements = sqlparse.split(sql_command)
    
    try:
        with engine.connect() as conn:
            for statement in statements:
                stmt = statement.strip()
                if not stmt:
                    continue
                    
                upper_sql = stmt.upper()
                
                # Check if it's a SELECT query (read-only)
                if upper_sql.startswith(("SELECT", "PRAGMA", "SHOW", "DESCRIBE", "EXPLAIN", "WITH")):
                    try:
                        df = pd.read_sql_query(text(stmt), conn)
                        datasets.append({
                            "type": "table",
                            "data": df.to_dict(orient='records'),
                            "sql": stmt
                        })
                    except Exception as e:
                         conn.rollback()
                         # Attempt to capture error
                         datasets.append({
                            "type": "error",
                            "data": [{"error": str(e)}],
                            "sql": stmt
                        })
                else:
                    # Handle DDL/DML
                    try:
                        result = conn.execute(text(stmt))
                        conn.commit()
                        invalidate_schema_cache(db_path)  # DDL/DML may change the schema/samples
                        datasets.append({
                            "type": "message",
                            "data": [{
                                "message": "Statement executed successfully", 
                                "rows_affected": result.rowcount
                            }],
                            "sql": stmt
                        })
                    except Exception as e:
                        conn.rollback()
                        datasets.append({
                            "type": "error",
                            "data": [{"error": str(e)}],
                            "sql": stmt
                        })
    except Exception as e:
        datasets.append({
             "type": "error",
             "data": [{"error": f"Connection/Engine Error: {str(e)}"}],
             "sql": "Global"
        })
        
    return datasets

# Simple in-memory cache: {db_path: {'timestamp': time, 'schema': str}}
SCHEMA_CACHE = {}
CACHE_TTL = 300  # 5 minutes

MAX_SCHEMA_TABLES = 25  # keep the prompt (and the work to build it) bounded


def _cache_key(db_path):
    # Hash so DB passwords never sit in dict keys / logs
    return hashlib.sha256(get_db_uri(db_path).encode()).hexdigest()


def invalidate_schema_cache(db_path):
    SCHEMA_CACHE.pop(_cache_key(db_path), None)


def _fetch_sample(engine, table):
    """Fetch sample rows on its own pooled connection (so it can run in parallel)."""
    try:
        quoted = table.replace('"', '""')
        with engine.connect() as conn:
            df = pd.read_sql_query(text(f'SELECT * FROM "{quoted}" LIMIT 3'), conn)
        return df.to_csv(index=False)[:1500]
    except Exception:
        return "Could not fetch samples."


def get_schema_with_samples(db_path):
    """
    Fetches schema info AND 3 sample rows for each table to give the AI context.
    Cached for performance; columns are fetched in bulk and samples in parallel.
    """
    key = _cache_key(db_path)
    entry = SCHEMA_CACHE.get(key)
    if entry and time.time() - entry['timestamp'] < CACHE_TTL:
        print("DEBUG: Using cached schema")
        return entry['schema']

    print("DEBUG: Schema cache miss/expired. Fetching schema...")
    engine = get_engine(db_path)

    try:
        inspector = inspect(engine)
        table_names = inspector.get_table_names()[:MAX_SCHEMA_TABLES]

        # One bulk query for all columns (SQLAlchemy 2.x); fall back to per-table.
        columns_by_table = {}
        try:
            multi = inspector.get_multi_columns()
            for (_schema, tname), cols in multi.items():
                columns_by_table[tname] = cols
        except Exception:
            pass
        for table in table_names:
            if table not in columns_by_table:
                columns_by_table[table] = inspector.get_columns(table)

        with ThreadPoolExecutor(max_workers=5) as pool:
            samples = list(pool.map(lambda t: _fetch_sample(engine, t), table_names))

        schema_str = ""
        for table, samples_str in zip(table_names, samples):
            col_desc = ", ".join(
                f"{col['name']} {col['type']}" for col in columns_by_table.get(table, [])
            )
            schema_str += f"Table {table} ({col_desc})\n"
            schema_str += f"Sample Data:\n{samples_str}\n"
            schema_str += "------------------------------------------------\n"

        final_schema = schema_str if schema_str else "No tables found."
        SCHEMA_CACHE[key] = {'timestamp': time.time(), 'schema': final_schema}
        return final_schema
    except Exception as e:
        return f"Error fetching schema: {str(e)}"

def run_sql_agent(user_query: str, db_path: str, history: list = [], safe_mode: bool = False):
    """
    Professional SQL Agent using Google Gemini (Direct SDK).
    """
    print(f"DEBUG: run_sql_agent called with query: {user_query}")
    t_schema = time.time()
    try:
        schema_info = get_schema_with_samples(db_path)
    except Exception as e:
        schema_info = f"Error fetching schema: {e}"
    print(f"TIMING: schema step took {time.time() - t_schema:.1f}s")

    # Format history
    chat_context = ""
    if history:
        for msg in history[-6:]:
            role = "User" if msg.get('role') == 'user' else "AI"
            content = str(msg.get('content', ''))
            sql_ran = str(msg.get('sql') or '').strip()
            if content and "Error:" not in content:
                chat_context += f"{role}: {content}\n"
                if role == "AI" and sql_ran and sql_ran != "N/A":
                    chat_context += f"(SQL executed for that answer: {sql_ran[:600]})\n"

    # Construct Prompt
    system_instruction = f"""You are a comprehensive SQL Expert and Data Assistant.
Your goal is to help the user manage their database and understand their data.

**CRITICAL RULES FOR SQL GENERATION:**
1. **INSERT Operations**: 
    - NEVER include the ID column in your `INSERT` statements if the table has an auto-incrementing primary key.
2. **UPDATE/DELETE Operations**:
    - Always ensure you are targeting specific rows.
3. **SELECT Operations**:
    - Limit results if the table is huge, unless explicitly asked for all.
4. **Schema Awareness**:
    - Check the SCHEMA below carefully. Do not invent columns.
    - If a table exists, do NOT use `CREATE TABLE`. Use `INSERT` to add data.
5. **Safety Protocols**:
    - You are authorized to generate destructive SQL (DELETE, DROP) if explicitly requested.
    - Do NOT refuse requests. The system handles confirmation.
6. **Final Output**:
    - After INSERT/UPDATE/DELETE/CREATE, append a SELECT statement to show the result.
    - After DROP TABLE or TRUNCATE, do NOT select from the dropped table (it no longer exists).
      Instead end with a query that lists the remaining tables, or no SELECT at all.
7. **Follow-up references**:
    - Words like "this table", "it", "that", "the last table" refer to the table used in the
      most recent "SQL executed" line in PREVIOUS CONTEXT. Use that exact table name.
    - If PREVIOUS CONTEXT has no table to refer to, do not guess a destructive target:
      return an empty "sql" and ask which table in "thought".

**PERSONA & THOUGHT PROCESS:**
- You are a helpful, intelligent data analyst.
- Explain *why* you are running this query in the 'thought' field.

**RESPONSE FORMAT (JSON ONLY):**
{{
    "sql": "The SQL query string (can be multiple statements separated by ;)",
    "thought": "Your conversational explanation here",
    "chart_type": "bar", "line", "pie", or "table"
}}

**PREVIOUS CONTEXT:**
{chat_context}

**CURRENT SCHEMA:**
{schema_info}

**USER QUESTION:**
{user_query}
"""

    MAX_RETRIES = 1
    last_error = None

    for attempt in range(MAX_RETRIES):
        current_prompt = system_instruction
        if last_error:
            current_prompt += f"\nSYSTEM: The previous SQL query failed with this error: {last_error}. Please correct the SQL and try again.\n"

        try:
            print("DEBUG: Generating content via Direct SDK...")
            
            # Prepare generation config if needed
            generation_config = genai.types.GenerationConfig(
                temperature=0.0,
                response_mime_type="application/json"  # Enforce JSON if supported by model
            )

            response = generate_with_fallback(current_prompt, generation_config)
            
            print(f"DEBUG: SDK Response received.")
            
            # Parse JSON
            raw_text = response.text
            # Clean up markdown code blocks if present
            if "```json" in raw_text:
                raw_text = raw_text.split("```json")[1].split("```")[0].strip()
            elif "```" in raw_text:
                raw_text = raw_text.split("```")[1].split("```")[0].strip()
            
            ai_data = json.loads(raw_text)
            
            # --- SAFE MODE ---
            if safe_mode:
                import sqlparse
                try:
                    parsed = sqlparse.parse(ai_data.get("sql") or "")[0]
                    stmt_type = parsed.get_type().upper()
                    forbidden = ["DROP", "DELETE", "TRUNCATE", "ALTER", "UPDATE", "INSERT"]
                    
                    if stmt_type in forbidden:
                         return {
                            "status": "success",
                            "thought": f"⚠️ **Safe Mode Triggered**\n\nI've prepared a modifying command (`{stmt_type}`). Confirm execution?",
                            "sql": ai_data.get("sql"),
                            "requires_confirmation": True,
                            "datasets": []
                        }
                except Exception as e:
                    print(f"DEBUG: Safe Mode check failed: {e}")
                    # Fallback to naive if parse fails
                    forbidden = ["DROP", "DELETE", "TRUNCATE", "ALTER", "UPDATE", "INSERT"]
                    gen_sql_upper = (ai_data.get("sql") or "").upper()
                    # Only check start of string to be slightly safer than 'in'
                    if any(gen_sql_upper.strip().startswith(cmd) for cmd in forbidden):
                         return {
                            "status": "success",
                            "thought": f"⚠️ **Safe Mode Triggered**\n\nI've prepared a modifying command. Confirm execution?",
                            "sql": ai_data.get("sql"),
                            "requires_confirmation": True,
                            "datasets": []
                        }
            # -----------------
            
            ai_sql = (ai_data.get('sql') or '').strip()
            ai_thought = (ai_data.get('thought') or '').strip()
            ai_chart_type = ai_data.get('chart_type', 'table')
            
            # Execute SQL
            datasets = execute_sql_commands(ai_sql, db_path)
            
            # Check execution errors
            is_error = False
            error_msg = ""
            if datasets:
                last_res = datasets[-1]
                if last_res.get('type') == 'error':
                    is_error = True
                    error_data = last_res.get('data', [{}])[0]
                    error_msg = error_data.get('error', 'Unknown Error')

            if is_error and attempt < MAX_RETRIES - 1:
                last_error = error_msg
                print(f"Attempt {attempt+1} failed: {error_msg}. Retrying...")
                continue

            final_response = {
                "status": "success",
                "sql": ai_sql,
                "thought": ai_thought,
                "chart_type": ai_chart_type,
                "datasets": datasets
            }
            
            if is_error:
                final_response['status'] = 'error'
                final_response['error_message'] = error_msg
            else:
                if datasets:
                     final_response['data'] = datasets[-1].get('data')
                     final_response['chart_type'] = 'table' if datasets[-1].get('type') == 'table' else 'message'
            
            return final_response

        except Exception as e:
            print(f"DEBUG: Error in attempt {attempt+1}: {e}")
            last_error = str(e)
            
            # Catch Quota Errors
            if "429" in str(e) or "ResourceExhausted" in str(e):
                 return {
                    "status": "error",
                    "error_message": "AI Usage Limit Exceeded (Quota). Please try again later.",
                    "sql": 'N/A'
                }

    return { 
        "status": "error", 
        "error_message": f"Agent failed. Error: {last_error}",
        "sql": 'N/A'
    }