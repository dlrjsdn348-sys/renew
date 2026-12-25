import html
import io
import json
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import fitz
import requests
import streamlit as st
from dotenv import load_dotenv
from google import genai
from google.genai import types

# =========================================================
# 기본 설정
# =========================================================
APP_TITLE = "수학 오답 분석 AI v6"
BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "wrong_answers.db"
ENV_PATH = BASE_DIR / ".env"
PAST_EXAM_DIR = BASE_DIR / "기출자료"
PAST_EXAM_DIR.mkdir(exist_ok=True)

load_dotenv(ENV_PATH)
for _k, _v in getattr(st, "secrets", {}).items():
    if isinstance(_v, str) and _k not in os.environ:
        os.environ[_k] = _v


# 연도(학년도)별 수능 수학 체제
# 2028~     : 통합형
# 2022~2027 : 공통+선택 (가·나 없음)
# 2017~2021 : 가형 / 나형
# 2014~2016 : A형 / B형
# ~2013     : 수리 가형 / 나형
SUBJECTS_SELECT_2022 = [
    "수학Ⅰ",
    "수학Ⅱ",
    "미적분",
    "확률과 통계",
    "기하",
]
SUBJECTS_2028_ONWARD = [
    "공통수학1",
    "공통수학2",
    "대수",
    "미적분Ⅰ",
    "확률과 통계",
    "미적분Ⅱ",
    "기하",
]
SUBJECTS_GA = ["수학 가형"]
SUBJECTS_NA = ["수학 나형"]
SUBJECTS_A = ["수학 A형"]
SUBJECTS_B = ["수학 B형"]
FORMAT_GA_NA = ["가형", "나형"]
FORMAT_A_B = ["A형", "B형"]
FORMAT_2022 = ["2022 개정(공통+선택)"]
FORMAT_2028 = ["2028 개정(통합)"]
# 하위 호환 별칭
SUBJECTS_PRE_2028 = SUBJECTS_SELECT_2022

ERROR_TYPES = [
    "조건 해석 오류",
    "개념 이해 부족",
    "풀이 방향 설정 오류",
    "논리적 비약",
    "계산 실수",
    "식 변형 오류",
    "문제 접근은 맞았으나 마무리 실패",
    "시간 부족",
    "실수·검산 부족",
    "아직 판단하지 못함",
]

SOCRATIC_QUESTIONS = [
    ("접근 방법", "1. 이 문제를 처음 봤을 때 어떻게 접근하려고 했나요?"),
    ("진행된 단계", "2. 어디까지 풀었나요? 마지막으로 제대로 진행된 단계는 무엇인가요?"),
    ("막힌 지점", "3. 정확히 어느 지점에서 막혔나요?"),
    ("막힌 이유", "4. 왜 거기서 막혔다고 생각하나요? (개념 부족 / 방법을 모름 / 계산 / 조건 놓침 등)"),
    ("그 순간의 의도", "5. 막힌 순간에 무엇을 하려고 했나요?"),
]

GEMINI_FLASH = "gemini-3.5-flash-lite"
GEMINI_LITE = "gemini-3.5-flash-lite"

st.set_page_config(
    page_title=APP_TITLE,
    page_icon="📘",
    layout="wide",
    initial_sidebar_state="expanded",
)




def repeat_color_badge(cnt: int) -> tuple[str, str, str] | None:
    """5~10 노랑, 10~15 주황, 15 이상 빨강."""
    if cnt >= 15:
        return ("#fee2e2", "#991b1b", f"빨강 · {cnt}회 반복")
    if cnt >= 10:
        return ("#ffedd5", "#9a3412", f"주황 · {cnt}회 반복")
    if cnt >= 5:
        return ("#fef9c3", "#854d0e", f"노랑 · {cnt}회 반복")
    return None


def all_subject_options() -> list[str]:
    ordered = (
        list(SUBJECTS_2028_ONWARD)
        + list(SUBJECTS_SELECT_2022)
        + list(SUBJECTS_GA)
        + list(SUBJECTS_NA)
        + list(SUBJECTS_A)
        + list(SUBJECTS_B)
    )
    seen = []
    for s in ordered:
        if s not in seen:
            seen.append(s)
    return seen


def curriculum_era(year) -> str:
    """학년도 → 체제 키."""
    try:
        y = int(year)
    except (TypeError, ValueError):
        y = 2025
    if y >= 2028:
        return "2028"
    if y >= 2022:
        return "2022"
    if y >= 2017:
        return "ga_na"  # 가형·나형
    if y >= 2014:
        return "a_b"  # A형·B형
    return "ga_na_old"  # ~2013 수리 가·나


def subjects_for_year(year, exam_format: str | None = None) -> list[str]:
    era = curriculum_era(year)
    if era == "2028":
        return list(SUBJECTS_2028_ONWARD)
    if era == "2022":
        return list(SUBJECTS_SELECT_2022)
    if era in ("ga_na", "ga_na_old"):
        if exam_format == "나형":
            return list(SUBJECTS_NA)
        return list(SUBJECTS_GA)  # 기본 가형
    if era == "a_b":
        if exam_format == "B형":
            return list(SUBJECTS_B)
        return list(SUBJECTS_A)
    return list(SUBJECTS_SELECT_2022)


def formats_for_year(year) -> list[str]:
    era = curriculum_era(year)
    if era == "2028":
        return list(FORMAT_2028)
    if era == "2022":
        return list(FORMAT_2022)
    if era in ("ga_na", "ga_na_old"):
        return list(FORMAT_GA_NA)
    if era == "a_b":
        return list(FORMAT_A_B)
    return list(FORMAT_2022)


def era_help_text(year) -> str:
    era = curriculum_era(year)
    y = year
    if era == "2028":
        return f"**{y}학년도** · 2028 통합형 — 대수·미적분Ⅰ·확률과 통계 등"
    if era == "2022":
        return (
            f"**{y}학년도** · 2022 개정(공통+선택) — "
            "수학Ⅰ·수학Ⅱ·미적분·확률과 통계·기하만 (가형/나형 없음)"
        )
    if era == "ga_na":
        return f"**{y}학년도** · 가형 / 나형 체제 (2017~2021)"
    if era == "a_b":
        return f"**{y}학년도** · A형 / B형 체제 (2014~2016)"
    return f"**{y}학년도** · 수리 가형 / 나형 체제 (~2013)"


# =========================================================
# DB (Supabase PostgreSQL 우선, 미설정 시 로컬 SQLite 폴백)
# =========================================================
def _get_supabase_db_url() -> str:
    url = (os.getenv("SUPABASE_DB_URL") or "").strip()
    if not url:
        try:
            url = str(st.secrets.get("SUPABASE_DB_URL", "")).strip()
        except Exception:
            url = ""
    return url


def use_postgres() -> bool:
    return bool(_get_supabase_db_url())


def _pg_connect():
    import psycopg
    from psycopg.rows import dict_row
    url = _get_supabase_db_url()
    return psycopg.connect(url, row_factory=dict_row, autocommit=False)


def _to_pg_sql(sql: str) -> str:
    return sql.replace("?", "%s")


def _load_access_codes() -> dict[str, dict]:
    raw = os.getenv("ACCESS_CODES_JSON")
    if not raw:
        try:
            raw = st.secrets.get("ACCESS_CODES_JSON", "")
        except Exception:
            raw = ""
    if isinstance(raw, dict):
        return {str(k).strip(): v for k, v in raw.items() if isinstance(v, dict)}
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k).strip(): v for k, v in parsed.items() if isinstance(v, dict)}
        except Exception:
            pass
    # 기본 테스트 코드 (운영 시 Secrets의 ACCESS_CODES_JSON으로 교체 권장)
    return {
        "ADMIN-001": {"user_id": "u_admin", "label": "운영자", "active": True},
        "STU-01": {"user_id": "u_01", "label": "학생 01", "active": True},
        "STU-02": {"user_id": "u_02", "label": "학생 02", "active": True},
    }


def require_access_gate() -> tuple[str, str]:
    if st.session_state.get("auth_user_id"):
        return st.session_state["auth_user_id"], st.session_state.get("auth_label", "")

    st.title(f"🔐 {APP_TITLE} — 접속 코드 입장")
    st.caption("배부받은 사용자별 접속 코드를 입력하세요. (URL의 ?code= 파라미터는 보안상 자동 로그인하지 않고 입력란만 채웁니다.)")
    qp_code = str(st.query_params.get("code", "") or "").strip()
    code_input = st.text_input("접속 코드", value=qp_code, type="password", placeholder="예: STU-01")
    if st.button("입장하기", type="primary"):
        code_map = _load_access_codes()
        entry = code_map.get((code_input or "").strip())
        if entry and entry.get("active", True):
            st.session_state["auth_user_id"] = str(entry.get("user_id") or code_input.strip())
            st.session_state["auth_label"] = str(entry.get("label") or st.session_state["auth_user_id"])
            st.rerun()
        st.error("유효하지 않거나 비활성화된 접속 코드입니다.")
    st.stop()


def get_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    if use_postgres():
        with _pg_connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS wrong_answers (
                        id BIGSERIAL PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        title TEXT NOT NULL,
                        question TEXT NOT NULL,
                        student_solution TEXT NOT NULL,
                        correct_answer TEXT NOT NULL,
                        ideal_solution TEXT,
                        error_type TEXT,
                        error_step TEXT,
                        ai_analysis TEXT,
                        ai_recommended_type TEXT,
                        ai_recommended_step TEXT,
                        review_note TEXT,
                        problem_type TEXT,
                        exam_year TEXT,
                        exam_type TEXT,
                        question_number TEXT,
                        ebs_solution TEXT,
                        subject TEXT,
                        exam_format TEXT,
                        solution_source TEXT,
                        correction_method TEXT,
                        linked_pattern TEXT,
                        self_why_wrong TEXT,
                        diagram_spec TEXT
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS error_patterns (
                        id BIGSERIAL PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        pattern_key TEXT NOT NULL,
                        display_text TEXT NOT NULL,
                        category_group TEXT NOT NULL DEFAULT '',
                        examples_json TEXT NOT NULL DEFAULT '[]',
                        occurrence_count INTEGER NOT NULL DEFAULT 1,
                        last_seen_at TEXT NOT NULL,
                        alert_triggered INTEGER NOT NULL DEFAULT 0,
                        CONSTRAINT uq_error_patterns_user_key UNIQUE (user_id, pattern_key)
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pattern_checklist (
                        id BIGSERIAL PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        pattern_text TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'active',
                        relapse_count INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL,
                        related_pattern TEXT DEFAULT '',
                        examples_json TEXT DEFAULT '[]',
                        CONSTRAINT uq_pattern_checklist_user_text UNIQUE (user_id, pattern_text)
                    )
                    """
                )
            conn.commit()
        return

    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS wrong_answers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'default',
                created_at TEXT NOT NULL,
                title TEXT NOT NULL,
                question TEXT NOT NULL,
                student_solution TEXT NOT NULL,
                correct_answer TEXT NOT NULL,
                ideal_solution TEXT,
                error_type TEXT,
                error_step TEXT,
                ai_analysis TEXT,
                ai_recommended_type TEXT,
                ai_recommended_step TEXT,
                review_note TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS error_patterns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'default',
                pattern_key TEXT NOT NULL,
                display_text TEXT NOT NULL,
                category_group TEXT NOT NULL DEFAULT '',
                examples_json TEXT NOT NULL DEFAULT '[]',
                occurrence_count INTEGER NOT NULL DEFAULT 1,
                last_seen_at TEXT NOT NULL,
                alert_triggered INTEGER NOT NULL DEFAULT 0,
                UNIQUE(user_id, pattern_key)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pattern_checklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'default',
                pattern_text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                relapse_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                related_pattern TEXT DEFAULT '',
                examples_json TEXT DEFAULT '[]',
                UNIQUE(user_id, pattern_text)
            )
            """
        )
        conn.commit()


def ensure_metadata_columns():
    if use_postgres():
        return
    with get_connection() as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(wrong_answers)").fetchall()]
        if "user_id" not in columns:
            conn.execute("ALTER TABLE wrong_answers ADD COLUMN user_id TEXT NOT NULL DEFAULT 'default'")
        additions = {
            "problem_type": "TEXT", "exam_year": "TEXT", "exam_type": "TEXT",
            "question_number": "TEXT", "ebs_solution": "TEXT", "subject": "TEXT",
            "exam_format": "TEXT", "solution_source": "TEXT", "correction_method": "TEXT",
            "linked_pattern": "TEXT", "self_why_wrong": "TEXT", "diagram_spec": "TEXT",
        }
        for column_name, column_decl in additions.items():
            if column_name not in columns:
                conn.execute(f"ALTER TABLE wrong_answers ADD COLUMN {column_name} {column_decl}")
        for tbl in ("error_patterns", "pattern_checklist"):
            cols = [row[1] for row in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
            if "user_id" not in cols:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN user_id TEXT NOT NULL DEFAULT 'default'")
        chk_cols = [row[1] for row in conn.execute("PRAGMA table_info(pattern_checklist)").fetchall()]
        if "related_pattern" not in chk_cols:
            conn.execute("ALTER TABLE pattern_checklist ADD COLUMN related_pattern TEXT DEFAULT ''")
        if "examples_json" not in chk_cols:
            conn.execute("ALTER TABLE pattern_checklist ADD COLUMN examples_json TEXT DEFAULT '[]'")
        conn.commit()


def fetch_all_records(user_id: str = "default"):
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM wrong_answers WHERE user_id = %s ORDER BY id DESC", (user_id,))
            return cur.fetchall()
    with get_connection() as conn:
        return conn.execute("SELECT * FROM wrong_answers WHERE user_id = ? ORDER BY id DESC", (user_id,)).fetchall()


def fetch_record(record_id, user_id: str = "default"):
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM wrong_answers WHERE id = %s AND user_id = %s", (record_id, user_id))
            return cur.fetchone()
    with get_connection() as conn:
        return conn.execute("SELECT * FROM wrong_answers WHERE id = ? AND user_id = ?", (record_id, user_id)).fetchone()


def insert_record(data, user_id: str = "default"):
    params = (
        user_id,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        data["title"], data["question"], data["student_solution"],
        data["correct_answer"], data["ideal_solution"], data["error_type"],
        data["error_step"], data["ai_analysis"], data["ai_recommended_type"],
        data["ai_recommended_step"], data["review_note"], data.get("problem_type"),
        data.get("exam_year"), data.get("exam_type"), data.get("question_number"),
        data.get("ebs_solution"), data.get("subject"), data.get("exam_format"),
        data.get("solution_source", "사용자 입력"), data.get("correction_method", ""),
        data.get("linked_pattern", ""), data.get("self_why_wrong", ""),
        data.get("diagram_spec", ""),
    )
    sql_sqlite = """
        INSERT INTO wrong_answers (
            user_id, created_at, title, question, student_solution,
            correct_answer, ideal_solution, error_type, error_step,
            ai_analysis, ai_recommended_type, ai_recommended_step,
            review_note, problem_type, exam_year, exam_type,
            question_number, ebs_solution, subject, exam_format,
            solution_source, correction_method, linked_pattern,
            self_why_wrong, diagram_spec
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute(_to_pg_sql(sql_sqlite), params)
        return
    with get_connection() as conn:
        conn.execute(sql_sqlite, params)
        conn.commit()


def delete_record(record_id, user_id: str = "default"):
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM wrong_answers WHERE id = %s AND user_id = %s", (record_id, user_id))
        return
    with get_connection() as conn:
        conn.execute("DELETE FROM wrong_answers WHERE id = ? AND user_id = ?", (record_id, user_id))
        conn.commit()


def normalize_pattern_key(text: str) -> str:
    t = re.sub(r"\s+", "", (text or "").strip().lower())
    t = re.sub(r"[^가-힣a-z0-9]", "", t)
    replacements = [
        (r"부등호.*(반전|반대|틀림)", "부호방향"),
        (r"(마이너스|플러스|부호).*(실수|오류|틀림)", "부호방향"),
        (r"(숫자|계수|상수).*(잘못|오독|틀림)", "숫자오독"),
        (r"(조건|범위|정의역).*(누락|놓침|무시)", "조건누락"),
        (r"(계산|연산|전개).*(실수|오류)", "계산실수"),
        (r"(개념|정의|정리|공식).*(부족|틀림|오류)", "개념부족"),
    ]
    for pat, key in replacements:
        if re.search(pat, t):
            return key
    return t[:48] if t else "unnamed"


def record_concrete_pattern(pattern_name: str, example_detail: str = "", action_rule: str = "", user_id: str = "default"):
    name = re.sub(r"\s+", " ", (pattern_name or "").strip())
    if not name or name in ("기타", "기타 실수", "아직 판단하지 못함"):
        name = re.sub(r"\s+", " ", (example_detail or "").strip())[:40]
    if len(name) < 2:
        return None, None
    key = normalize_pattern_key(name)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    detail = re.sub(r"\s+", " ", (example_detail or name).strip())
    rule = re.sub(r"\s+", " ", (action_rule or "").strip())
    checklist_text = rule if rule else f"[{name}] 같은 실수를 막기 위한 점검 습관을 만든다."
    events = []
    if use_postgres():
        # psycopg connection context commits on successful exit and rolls back on error.
        # Keep every query inside this context; do not call conn.commit() afterward.
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM error_patterns WHERE user_id = %s AND pattern_key = %s", (user_id, key))
            row = cur.fetchone()
            if row:
                new_count = row["occurrence_count"] + 1
                try:
                    exs = json.loads(row["examples_json"] or "[]")
                except Exception:
                    exs = []
                if detail and detail not in exs:
                    exs.append(detail)
                cur.execute(
                    "UPDATE error_patterns SET occurrence_count=%s, last_seen_at=%s, alert_triggered=%s, examples_json=%s, display_text=%s WHERE id=%s AND user_id=%s",
                    (new_count, now, 1 if new_count >= 5 else row["alert_triggered"], json.dumps(exs, ensure_ascii=False), name, row["id"], user_id),
                )
            else:
                cur.execute(
                    "INSERT INTO error_patterns (user_id, pattern_key, display_text, category_group, examples_json, occurrence_count, last_seen_at, alert_triggered) VALUES (%s,%s,%s,%s,%s,1,%s,0)",
                    (user_id, key, name, name, json.dumps([detail] if detail else [], ensure_ascii=False), now),
                )
            cur.execute(
                """
                INSERT INTO pattern_checklist (user_id, pattern_text, status, relapse_count, updated_at, related_pattern, examples_json)
                VALUES (%s,%s,'active',0,%s,%s,%s)
                ON CONFLICT (user_id, pattern_text) DO UPDATE SET
                    updated_at = EXCLUDED.updated_at,
                    status = CASE WHEN pattern_checklist.status = 'cleared' THEN 'active' ELSE pattern_checklist.status END,
                    relapse_count = CASE WHEN pattern_checklist.status = 'cleared' THEN pattern_checklist.relapse_count + 1 ELSE pattern_checklist.relapse_count END
                """,
                (user_id, checklist_text, now, name, json.dumps([detail] if detail else [], ensure_ascii=False)),
            )
        return events, name

    with get_connection() as conn:
        row = conn.execute("SELECT * FROM error_patterns WHERE user_id = ? AND pattern_key = ?", (user_id, key)).fetchone()
        if row:
            new_count = row["occurrence_count"] + 1
            try:
                exs = json.loads(row["examples_json"] or "[]")
            except Exception:
                exs = []
            if detail and detail not in exs:
                exs.append(detail)
            conn.execute(
                "UPDATE error_patterns SET occurrence_count=?, last_seen_at=?, alert_triggered=?, examples_json=?, display_text=? WHERE id=? AND user_id=?",
                (new_count, now, 1 if new_count >= 5 else row["alert_triggered"], json.dumps(exs, ensure_ascii=False), name, row["id"], user_id),
            )
        else:
            conn.execute(
                "INSERT INTO error_patterns (user_id, pattern_key, display_text, category_group, examples_json, occurrence_count, last_seen_at, alert_triggered) VALUES (?,?,?,?,?,1,?,0)",
                (user_id, key, name, name, json.dumps([detail] if detail else [], ensure_ascii=False), now),
            )
        chk = conn.execute("SELECT * FROM pattern_checklist WHERE user_id = ? AND pattern_text = ?", (user_id, checklist_text)).fetchone()
        if chk is None:
            conn.execute(
                "INSERT INTO pattern_checklist (user_id, pattern_text, status, relapse_count, updated_at, related_pattern, examples_json) VALUES (?,?,'active',0,?,?,?)",
                (user_id, checklist_text, now, name, json.dumps([detail] if detail else [], ensure_ascii=False)),
            )
        elif chk["status"] == "cleared":
            conn.execute(
                "UPDATE pattern_checklist SET status='active', relapse_count=relapse_count+1, updated_at=? WHERE id=? AND user_id=?",
                (now, chk["id"], user_id),
            )
        conn.commit()
    return events, name


def toggle_checklist_cleared(item_id: int, cleared: bool, user_id: str = "default"):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    status = "cleared" if cleared else "active"
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE pattern_checklist SET status=%s, updated_at=%s WHERE id=%s AND user_id=%s", (status, now, item_id, user_id))
        return
    with get_connection() as conn:
        conn.execute("UPDATE pattern_checklist SET status=?, updated_at=? WHERE id=? AND user_id=?", (status, now, item_id, user_id))
        conn.commit()


def update_checklist_text(item_id: int, text: str, user_id: str = "default"):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE pattern_checklist SET pattern_text=%s, updated_at=%s WHERE id=%s AND user_id=%s", (text, now, item_id, user_id))
        return
    with get_connection() as conn:
        conn.execute("UPDATE pattern_checklist SET pattern_text=?, updated_at=? WHERE id=? AND user_id=?", (text, now, item_id, user_id))
        conn.commit()


def fetch_checklist_items(user_id: str = "default"):
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM pattern_checklist WHERE user_id = %s ORDER BY id DESC", (user_id,))
            return cur.fetchall()
    with get_connection() as conn:
        return conn.execute("SELECT * FROM pattern_checklist WHERE user_id = ? ORDER BY id DESC", (user_id,)).fetchall()


def fetch_patterns(user_id: str = "default"):
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM error_patterns WHERE user_id = %s ORDER BY occurrence_count DESC", (user_id,))
            return cur.fetchall()
    with get_connection() as conn:
        return conn.execute("SELECT * FROM error_patterns WHERE user_id = ? ORDER BY occurrence_count DESC", (user_id,)).fetchall()


def delete_checklist_item(item_id: int, user_id: str = "default"):
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM pattern_checklist WHERE id=%s AND user_id=%s", (item_id, user_id))
        return
    with get_connection() as conn:
        conn.execute("DELETE FROM pattern_checklist WHERE id=? AND user_id=?", (item_id, user_id))
        conn.commit()


def cleanup_checklist(remove_cleared: bool = False, deduplicate: bool = True, user_id: str = "default"):
    removed = 0
    merged = 0
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            if remove_cleared:
                cur.execute("DELETE FROM pattern_checklist WHERE user_id=%s AND status='cleared'", (user_id,))
                removed += cur.rowcount or 0
        return removed, merged
    with get_connection() as conn:
        if remove_cleared:
            cur = conn.execute("DELETE FROM pattern_checklist WHERE user_id=? AND status='cleared'", (user_id,))
            removed += cur.rowcount or 0
        conn.commit()
    return removed, merged


def find_similar_checklist_pairs(user_id: str = "default"):
    items = [dict(r) for r in fetch_checklist_items(user_id)]
    pairs = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            same_rel = bool(a.get("related_pattern") and a.get("related_pattern") == b.get("related_pattern"))
            if same_rel:
                pairs.append((a, b, 1.0))
    return pairs


def merge_checklist_items(keep_id: int, drop_id: int, merged_text: str, user_id: str = "default"):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if use_postgres():
        with _pg_connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE pattern_checklist SET pattern_text=%s, updated_at=%s WHERE id=%s AND user_id=%s", (merged_text.strip(), now, keep_id, user_id))
            cur.execute("DELETE FROM pattern_checklist WHERE id=%s AND user_id=%s", (drop_id, user_id))
        return
    with get_connection() as conn:
        conn.execute("UPDATE pattern_checklist SET pattern_text=?, updated_at=? WHERE id=? AND user_id=?", (merged_text.strip(), now, keep_id, user_id))
        conn.execute("DELETE FROM pattern_checklist WHERE id=? AND user_id=?", (drop_id, user_id))
        conn.commit()


def render_math_diagram(spec_text: str):
    text = (spec_text or "").strip()
    if not text:
        return None
    try:
        import matplotlib.pyplot as plt
        import numpy as np
    except Exception:
        return None
    fig, ax = plt.subplots(figsize=(6.5, 2.8))
    if text.lower().startswith("sign:"):
        body = text.split(":", 1)[1]
        parts = [p.strip() for p in body.split("|")]
        pts = []
        for tok in parts[0].split(","):
            try:
                pts.append(float(tok.strip()))
            except ValueError:
                pass
        signs = [s.strip() for s in parts[1].split(",")] if len(parts) > 1 else []
        pts = sorted(set(pts)) or [-1.0, 1.0]
        x_min, x_max = pts[0] - 2.0, pts[-1] + 2.0
        ax.axhline(0, color="#334155", lw=1.5)
        ax.scatter(pts, [0] * len(pts), color="#dc2626", zorder=5, s=45)
        for p in pts:
            ax.text(p, 0.16, f"{p:g}", ha="center", fontsize=9, fontweight="bold")
        bounds = [x_min] + pts + [x_max]
        for idx in range(len(bounds) - 1):
            mid = (bounds[idx] + bounds[idx + 1]) / 2
            lbl = signs[idx] if idx < len(signs) else "?"
            ax.text(mid, -0.25, lbl, ha="center", fontsize=11, color="#2563eb", fontweight="bold")
        ax.set_ylim(-0.6, 0.6)
        ax.set_yticks([])
        ax.set_title("부호 변화선", fontsize=10)
    else:
        expr, x_min, x_max = text, -5.0, 5.0
        if "|" in text:
            left, rng = text.split("|", 1)
            expr = left.strip()
            nums = [float(n.strip()) for n in rng.split(",") if n.strip()]
            if len(nums) >= 2:
                x_min, x_max = nums[0], nums[1]
        xs = np.linspace(x_min, x_max, 400)
        safe_ns = {"x": xs, "np": np, "sin": np.sin, "cos": np.cos, "tan": np.tan, "exp": np.exp, "log": np.log, "sqrt": np.sqrt, "abs": np.abs}
        ys = eval(expr.replace("^", "**"), {"__builtins__": {}}, safe_ns)
        ys = np.where(np.isfinite(ys) & (np.abs(ys) < 1e3), ys, np.nan)
        ax.axhline(0, color="#94a3b8", lw=0.8)
        ax.axvline(0, color="#94a3b8", lw=0.8)
        ax.plot(xs, ys, color="#2563eb", lw=2)
        ax.set_title(f"y = {expr}", fontsize=10)
        ax.grid(True, alpha=0.25)
    plt.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150)
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()


def build_record_markdown(rec) -> str:
    return "\n".join([
        f"# {rec['title']}",
        f"- 작성일: {rec['created_at']}",
        f"- 과목/체형: {rec['subject'] or '미지정'} / {rec['exam_format'] or '미지정'}",
        f"- 오류 유형: {rec['error_type'] or '미지정'}",
        "## 문제", rec["question"] or "",
        "## 참고 풀이", rec["ideal_solution"] or "(없음)",
        "## 정답", rec["correct_answer"] or "",
        "## 내 풀이", rec["student_solution"] or "",
        "## 내가 생각한 '왜 틀렸는가?'", rec["self_why_wrong"] or "(미입력)",
        "## AI 분석", rec["ai_analysis"] or "(없음)",
        "## 행동강령", rec["correction_method"] or "(없음)",
        "## 복습 메모", rec["review_note"] or "(없음)",
    ])


def build_record_pdf_bytes(rec) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    rect = fitz.Rect(36, 36, page.rect.width - 36, page.rect.height - 36)
    page.insert_textbox(rect, build_record_markdown(rec), fontsize=10)
    return doc.tobytes()

# =========================================================
# AI
# =========================================================
def _track_tokens(bucket: str, text: str):
    approx = max(1, len(text or "") // 4)
    st.session_state["token_usage"][bucket] = (
        st.session_state["token_usage"].get(bucket, 0) + approx
    )


def _gemini_text_call(model: str, prompt: str) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY 미설정")
    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(model=model, contents=prompt)
    text = (resp.text or "").strip()
    if not text:
        raise RuntimeError("Gemini 빈 응답")
    return text


def _gemini_vision_call(model: str, image_bytes: bytes, mime_type: str, prompt: str) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY 미설정")
    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model=model,
        contents=[types.Part.from_bytes(data=image_bytes, mime_type=mime_type), prompt],
    )
    text = (resp.text or "").strip()
    if not text:
        raise RuntimeError("Gemini Vision 빈 응답")
    return text


def _groq_text_call(prompt: str) -> tuple[str, str]:
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise ValueError("GROQ_API_KEY 미설정")
    model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
    res = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0.2},
        timeout=120,
    )
    if res.status_code != 200:
        raise RuntimeError(f"Groq HTTP {res.status_code}: {res.text[:200]}")
    content = (res.json()["choices"][0]["message"]["content"] or "").strip()
    if not content:
        raise RuntimeError("Groq 빈 응답")
    return content, f"Groq ({model})"


def _openai_text_call(prompt: str) -> tuple[str, str]:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY 미설정")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    res = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0.2},
        timeout=120,
    )
    if res.status_code != 200:
        raise RuntimeError(f"OpenAI HTTP {res.status_code}: {res.text[:200]}")
    content = (res.json()["choices"][0]["message"]["content"] or "").strip()
    if not content:
        raise RuntimeError("OpenAI 빈 응답")
    return content, f"OpenAI ({model})"


def run_tiered_text(prompt: str, tier_order: list[str], bucket: str):
    errors = []
    for idx, tier in enumerate(tier_order):
        try:
            if tier == "gemini_flash":
                text = _gemini_text_call(GEMINI_FLASH, prompt)
                provider = f"Gemini ({GEMINI_FLASH})"
            elif tier == "gemini_lite":
                text = _gemini_text_call(GEMINI_LITE, prompt)
                provider = f"Gemini ({GEMINI_LITE})"
            elif tier == "groq":
                text, provider = _groq_text_call(prompt)
            elif tier == "openai":
                text, provider = _openai_text_call(prompt)
            else:
                continue
            _track_tokens(bucket, prompt + text)
            fallback_note = f"⚠️ {idx}차 폴백 전환: {tier_order[0]} 실패 → {provider}로 처리됨" if idx > 0 else None
            return text, provider, fallback_note, errors
        except Exception as exc:
            errors.append(f"[{tier}] {exc}")
            time.sleep(0.5)
    raise RuntimeError("모든 AI 층위 호출 실패:\n" + "\n".join(errors))


def _parse_json_loose(raw_text: str) -> dict | None:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?", "", cleaned).strip()
        cleaned = re.sub(r"```$", "", cleaned).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return None


def _parse_json_strict_or_regex(raw_text: str) -> dict | None:
    parsed = _parse_json_loose(raw_text)
    if isinstance(parsed, dict):
        return parsed
    match = re.search(r"\{[\s\S]*\}", raw_text or "")
    if match:
        try:
            obj = json.loads(match.group(0))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            return None
    return None


def _local_ocr_fallback(image_bytes: bytes) -> str | None:
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        return None
    try:
        engine = RapidOCR()
        result, _ = engine(image_bytes)
        if not result:
            return None
        lines = [item[1].strip() for item in result if len(item) >= 2 and str(item[1]).strip()]
        return "\n".join(lines) if lines else None
    except Exception:
        return None


def extract_from_image(image_bytes: bytes, mime_type: str, content_role: str, question_number: str = ""):
    q_hint = f"\n중요: 문항 번호 '{question_number}' 에 해당하는 내용만 추출하라." if (question_number or "").strip() else ""
    role_hint = {"question": "문제", "student_solution": "학생 풀이", "ideal_solution": "참고 풀이", "ebs": "EBS/추가 해설"}.get(content_role, "수학 자료")
    prompt = f"""너는 수학 시험지와 학생 풀이 이미지에서 수식·기호·문장·풀이 순서를 추출하는 이미지 인식 AI다.
이 업로드의 사용자가 지정한 역할은 [{role_hint}]다. 해당 역할의 내용만 text에 추출하고 다른 영역은 섞지 마라.{q_hint}
- 문제 이미지라면 문항 지문, 조건, 보기, 식, 문항 번호를 보존하고 학생 풀이·해설은 제외한다.
- 학생 풀이 이미지라면 학생이 실제 쓴 풀이를 줄 순서와 수식 전개 그대로 보존하고 문제 지문·정답 해설은 제외한다.
- 참고 풀이 또는 EBS 해설이라면 해당 해설만 추출하고 학생 풀이와 섞지 않는다.
- 분수, 루트, 지수, 적분·미분 기호, 부등호, 괄호, 첨자, 도형의 점/선/각 표시를 최대한 정확히 표현한다.
- 읽기 어려운 부분을 임의로 보충하지 말고 uncertain 배열에 위치와 불확실한 문자를 기록한다.
- 이미지가 지정 역할과 맞지 않으면 role_match=false로 하고 role_note에 이유를 쓴다.
반드시 JSON만 출력:
{{"content_type":"{content_role}","text":"","answer_hint":"","exam_info":"정보 없음","uncertain":[],"role_match":true,"role_note":"","found_question_number":""}}"""
    tiers = [(GEMINI_FLASH, f"Gemini ({GEMINI_FLASH})"), (GEMINI_LITE, f"Gemini ({GEMINI_LITE})")]
    errors = []
    for idx, (model, label) in enumerate(tiers):
        try:
            raw = _gemini_vision_call(model, image_bytes, mime_type, prompt)
            _track_tokens("ocr", raw)
            parsed = _parse_json_strict_or_regex(raw) or {"content_type": "unknown", "text": raw.strip(), "answer_hint": "", "exam_info": "정보 없음", "uncertain": ["검수 필요"], "role_match": True, "role_note": "", "found_question_number": ""}
            parsed["provider"] = label
            parsed["fallback_note"] = f"⚠️ OCR 폴백: 1차 실패 → {label}" if idx > 0 else None
            parsed["errors"] = errors
            return parsed
        except Exception as exc:
            errors.append(f"[{model}] {exc}")
    local_text = _local_ocr_fallback(image_bytes)
    if local_text:
        return {"content_type": "unknown", "text": local_text, "answer_hint": "", "exam_info": "정보 없음", "uncertain": ["로컬 OCR 초안", "문제/풀이 역할 자동 구분 불가"], "role_match": False, "role_note": "로컬 OCR은 텍스트를 읽지만 문제와 풀이를 의미적으로 분리하지 못합니다. 검수 후 수동 반영하세요.", "found_question_number": "", "provider": "로컬 OCR (RapidOCR)", "fallback_note": "⚠️ Gemini 비전 실패 → 로컬 OCR. 역할 분리/수식 정확도 검수가 필요합니다.", "errors": errors}
    return {"content_type": "unknown", "text": "", "answer_hint": "", "exam_info": "정보 없음", "uncertain": ["인식 실패"], "role_match": False, "role_note": "인식 실패", "found_question_number": "", "provider": "수동 입력 폴백", "fallback_note": "⚠️ 이미지 인식 실패 → 수동 입력", "errors": errors}


def extract_from_pdf_bytes(pdf_bytes: bytes, question_number: str, content_role: str = "ideal_solution"):
    q_tag = str(question_number).strip()
    if not q_tag:
        return {"matched_pages": [], "text_excerpt": "", "ai_recognized": "", "errors": ["문항 번호가 비어 있습니다."]}
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    matched_pages, broken_pages = [], []
    for i, page in enumerate(doc, start=1):
        txt = page.get_text("text") or ""
        if re.search(rf"(^|\s){re.escape(q_tag)}[\.\)번\s]", txt):
            matched_pages.append((i, txt))
        if len(re.findall(r"[□■\ufffd]", txt)) >= 3 or len(txt.strip()) < 25:
            broken_pages.append(i)
    target_pages = [p for p, _ in matched_pages[:2]] or (broken_pages[:1] if broken_pages else [])
    vision_notes, errors = [], []
    for pno in target_pages:
        pix = doc[pno - 1].get_pixmap(matrix=fitz.Matrix(2.5, 2.5), alpha=False)
        parsed = extract_from_image(pix.tobytes("png"), "image/png", content_role, q_tag)
        if parsed.get("errors"):
            errors.extend([f"{pno}쪽 {e}" for e in parsed["errors"]])
        if parsed.get("text"):
            vision_notes.append(f"[{pno}쪽 · {q_tag}번] {parsed['text']}")
    return {"matched_pages": [p for p, _ in matched_pages], "text_excerpt": "\n".join(t for _, t in matched_pages)[:2000], "ai_recognized": "\n\n".join(vision_notes), "errors": errors}


def analyze_wrong_answer(
    question, student_solution, correct_answer, ideal_solution,
    user_error_type, user_error_step, problem_type, exam_year, exam_type,
    question_number, ebs_solution, subject, exam_format, self_why_wrong: str = "",
):
    prompt = f"""
너는 수학 오답을 사고 과정 수준에서 진단하는 전문 강사다. 학생 풀이에 실제로 나타난 근거를 바탕으로 분석하고, 근거가 없는 심리 추측은 단정하지 마라.
analysis는 아래 4개 섹션을 Markdown 제목과 충분한 줄바꿈으로 작성한다. 한두 문장으로 뭉뚱그리지 말고, 각 섹션을 읽기 쉽게 나눠라.

## 1. 왜 틀렸는가? (가장 상세하게)
- 학생 풀이에서 최초로 잘못되거나 불안정해진 단계가 어디인지 구체적으로 지목한다.
- 그 단계에서 학생이 사용한 조건·개념·식·논리와 실제 문제의 요구가 어떻게 어긋났는지 설명한다.
- 단순히 '조건 해석 오류', '계산 실수'라고 이름 붙이지 말고, 어떤 정보를 놓쳤고 어떤 잘못된 판단으로 이어졌는지 인과관계를 분석한다.
- 풀이에서 확인되는 사실과 가능한 원인 추론을 구분한다. 자료가 부족하면 불확실하다고 쓴다.

## 2. 어떻게 풀어야 했을까? (구체적인 올바른 사고·풀이)
- 첫 판단부터 결론까지 핵심 단계들을 순서대로 제시한다.
- 각 단계에서 왜 그 방법을 선택하는지, 어떤 조건이나 성질을 활용하는지 설명한다.
- 학생 풀이와 비교할 수 있도록 문제의 핵심 발상과 필수 확인 지점을 분명히 한다.
- 참고 풀이가 있다면 그 논리를 반영하되, 문제에 맞는 설명으로 풀어 쓴다.

## 3. 학생의 접근과 올바른 접근의 차이
- 학생 풀이와 바람직한 풀이의 차이를 핵심 2~4개로 비교한다.
- 단순한 정답/오답 비교가 아니라 접근 순서, 조건 활용, 논리 연결, 검증 방식의 차이를 말한다.

## 4. 극복 방법 및 행동강령
- 다음 문제 풀이에서 실행 가능한 짧고 명확한 점검 행동을 제시한다.
- 추상적인 '주의하자', '꼼꼼히 풀자'는 피하고, 언제 무엇을 어떻게 확인할지 적는다.

[과목/시험 체제] {subject or "미지정"} / {exam_format or "미지정"}
[문제] {question}
[학생 풀이] {student_solution}
[정답] {correct_answer}
[참고 풀이] {ideal_solution or "없음"}
[학생 입력 오류 유형/단계] {user_error_type} / {user_error_step or "미입력"}
[학생이 직접 적은 '왜 틀렸는가?' (선택)] {self_why_wrong or "미입력(AI가 직접 판단)"}
반드시 JSON만 출력하고 analysis 안에 위 4개 Markdown 섹션을 넣어라:
{{"analysis":"","recommended_error_type":"아직 판단하지 못함","recommended_error_step":"","pattern_name":"","concrete_mistake":"","correction_suggestion":""}}
"""
    raw_text, provider, fallback_note, errors = run_tiered_text(prompt, ["gemini_flash", "groq", "gemini_lite"], "wrong_ai")
    parsed = _parse_json_loose(raw_text) or {"analysis": raw_text, "recommended_error_type": "아직 판단하지 못함", "recommended_error_step": "", "pattern_name": "", "concrete_mistake": "", "correction_suggestion": ""}
    pname = str(parsed.get("pattern_name") or parsed.get("concrete_mistake") or "").strip()
    return {"analysis": str(parsed.get("analysis", raw_text)), "recommended_error_type": str(parsed.get("recommended_error_type", "아직 판단하지 못함")), "recommended_error_step": str(parsed.get("recommended_error_step", "")), "pattern_name": pname, "concrete_mistake": str(parsed.get("concrete_mistake", "")), "correction_suggestion": str(parsed.get("correction_suggestion", "")), "provider": provider, "fallback_note": fallback_note, "errors": errors}


def ask_helper_ai(question_text: str, chat_history: list[dict], user_msg: str):
    history_text = "\n".join(
        f"{('사용자' if m.get('role') == 'user' else 'AI')}: {m.get('content', '')}"
        for m in (chat_history or [])[-8:]
    )
    prompt = f"너는 수학 문제와 풀이에 관한 무엇이든 질문에 답하는 AI다. 문제 맥락을 유지하고 개념·공식·풀이·검증·오류 가능성을 폭넓게 다루며, 불확실성은 분명히 말하라.\n맥락:{question_text[:2500]}\n이전 대화:{history_text}\n질문:{user_msg}"
    reply, provider, fallback_note, errors = run_tiered_text(prompt, ["groq", "gemini_lite"], "helper_ai")
    return reply, provider, fallback_note, errors


def ask_socratic_ai(question: str, student_solution: str, chat_history: list, user_msg: str):
    history_text = "\n".join(
        f"{('학생' if m.get('role') == 'user' else '코치')}: {m.get('content', '')}"
        for m in (chat_history or [])[-8:]
    )
    prompt = f"""너는 정답을 바로 알려주지 않는 수학 소크라테스식 코치다. 학생이 스스로 다음 단계를 찾도록 질문과 짧은 힌트를 제공하라. 풀이를 통째로 대신하지 말고, 학생의 질문에 맞춰 한 단계씩 돕는다.
[문제] {question[:2500]}
[학생 풀이] {student_solution[:2500]}
[이전 대화] {history_text}
[학생의 새 메시지] {user_msg}
"""
    reply, provider, fallback_note, errors = run_tiered_text(prompt, ["gemini_flash", "groq", "gemini_lite"], "helper_ai")
    return reply, provider, fallback_note, errors


def render_helper_ai_panel(question_text: str, key_prefix: str = "main"):
    st.markdown("**무엇이든 물어보세요** — 문제·개념·공식·풀이·검토에 자유롭게 질문")
    messages_key = f"helper_messages_{key_prefix}"
    st.session_state.setdefault(messages_key, [])
    for m in st.session_state[messages_key]:
        st.chat_message(m["role"]).write(m["content"])
    with st.form(key=f"helper_form_{key_prefix}", clear_on_submit=True):
        q_msg = st.text_input("문제나 수학에 관해 무엇이든 질문하세요", key=f"helper_input_{key_prefix}")
        submitted = st.form_submit_button("질문 보내기")
    if submitted and q_msg.strip():
        st.session_state[messages_key].append({"role": "user", "content": q_msg.strip()})
        with st.spinner("AI가 답변을 작성하고 있습니다..."):
            try:
                ans, provider, fallback_note, errors = ask_helper_ai(question_text or "", st.session_state[messages_key], q_msg.strip())
                st.session_state[messages_key].append({"role": "assistant", "content": ans})
                st.session_state["helper_last_meta"] = provider
                if fallback_note:
                    st.warning(fallback_note)
            except Exception as exc:
                st.error(f"무엇이든 물어보세요 AI 호출 실패: {exc}")
        st.rerun()


def render_socratic_panel(question_text: str, solution_text: str, key_prefix: str = "main"):
    st.markdown("**오답노트 작성 도움 AI** — 풀이의 막힌 지점과 오류 원인을 짚고, 오답 분석·교정 문장을 함께 정리합니다.")
    messages_key = f"socratic_chat_{key_prefix}"
    st.session_state.setdefault(messages_key, [])
    for m in st.session_state[messages_key]:
        st.chat_message(m["role"]).write(m["content"])
    with st.form(key=f"socratic_form_{key_prefix}", clear_on_submit=True):
        user_msg = st.text_input("오답 원인 분석이나 오답노트 문장 작성에서 도움받고 싶은 내용을 입력하세요", key=f"socratic_input_{key_prefix}")
        submitted = st.form_submit_button("오답노트 작성 도움 요청")
    if submitted and user_msg.strip():
        history = st.session_state[messages_key]
        history.append({"role": "user", "content": user_msg.strip()})
        with st.spinner("AI가 풀이와 오답노트 작성 맥락을 살펴보고 있습니다..."):
            try:
                answer, provider, fallback_note, errors = ask_socratic_ai(question_text or "", solution_text or "", history, user_msg.strip())
                history.append({"role": "assistant", "content": answer})
                if fallback_note:
                    st.warning(fallback_note)
            except Exception as exc:
                st.error(f"오답노트 작성 도움 AI 호출 실패: {exc}")
        st.rerun()
    if st.button("오답노트 작성 대화 초기화", key=f"clear_socratic_{key_prefix}"):
        st.session_state[messages_key] = []
        st.rerun()


def render_answer_box(answer: str, label: str = "정답"):
    st.markdown(
        f"""
        <div style="padding:10px 14px;border-left:5px solid #2563eb;background:#eff6ff;
        border-radius:6px;margin:8px 0 14px 0;color:#0f172a;">
            <strong>▶ {html.escape(label)}:</strong>
            <span style="font-size:1.05rem;font-weight:700;">{html.escape(answer or "미입력")}</span>
        </div>
        """,
        unsafe_allow_html=True,
    )


def init_session():
    defaults = {
        "ai_analysis": "", "ai_recommended_type": "아직 판단하지 못함", "ai_recommended_step": "",
        "ai_pattern_name": "", "ai_concrete_mistake": "", "ai_correction_suggestion": "",
        "analysis_provider": "Gemini", "analysis_fallback_note": None, "analysis_errors": [],
        "edit_record_id": None, "photo_uncertain": [], "photo_used": False, "pattern_alerts": [],
        "helper_open": False, "helper_messages": [], "helper_last_meta": "",
        "token_usage": {"ocr": 0, "wrong_ai": 0, "helper_ai": 0}, "socratic_chat": [],
        "pending_load": None, "pending_apply_correction": False,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


def _apply_pending_load():
    pending = st.session_state.get("pending_load")
    if pending:
        for k, v in pending.items():
            st.session_state[k] = v
        st.session_state["pending_load"] = None


def _apply_pending_correction():
    if st.session_state.get("pending_apply_correction"):
        suggestion = st.session_state.get("ai_correction_suggestion", "")
        if suggestion:
            st.session_state["correction_method_input"] = suggestion
        st.session_state["pending_apply_correction"] = False


def apply_ai_recommendation_cb():
    rec_type = st.session_state.get("ai_recommended_type", "")
    if rec_type in ERROR_TYPES:
        st.session_state["error_type_input"] = rec_type
    st.session_state["error_step_input"] = st.session_state.get("ai_recommended_step", "")
    suggestion = st.session_state.get("ai_correction_suggestion", "")
    if suggestion:
        st.session_state["correction_method_input"] = suggestion


def apply_correction_cb():
    st.session_state["pending_apply_correction"] = True


def clear_analysis():
    for k in ["ai_analysis", "ai_recommended_step", "ai_pattern_name", "ai_concrete_mistake", "ai_correction_suggestion"]:
        st.session_state[k] = ""
    st.session_state["ai_recommended_type"] = "아직 판단하지 못함"
    st.session_state["analysis_fallback_note"] = None
    st.session_state["analysis_errors"] = []


def add_socratic_answers():
    pass


def reflect_socratic_chat_to_solution():
    pass


def reset_all_inputs_cb():
    st.session_state["pending_load"] = {
        "title_input": "", "question_input": "", "student_solution_input": "",
        "correct_answer_input": "", "ideal_solution_input": "", "error_step_input": "",
        "self_why_wrong_input": "", "ebs_solution_input": "", "correction_method_input": "", "review_note_input": "",
        "error_type_input": "아직 판단하지 못함",
    }
    st.session_state["edit_record_id"] = None
    clear_analysis()


def queue_load_record_cb(record_id: int, user_id: str | None = None):
    rec = fetch_record(record_id, user_id or st.session_state.get("auth_user_id", "default"))
    if not rec:
        return
    st.session_state["edit_record_id"] = rec["id"]
    st.session_state["pending_load"] = {
        "title_input": rec["title"] or "", "question_input": rec["question"] or "",
        "student_solution_input": rec["student_solution"] or "", "correct_answer_input": rec["correct_answer"] or "",
        "ideal_solution_input": rec["ideal_solution"] or "", "error_type_input": rec["error_type"] or "아직 판단하지 못함",
        "error_step_input": rec["error_step"] or "", "review_note_input": rec["review_note"] or "",
        "correction_method_input": rec["correction_method"] or "", "ebs_solution_input": rec["ebs_solution"] or "",
    }


def apply_upload_result(parsed: dict, target: str):
    text = (parsed.get("text") or "").strip()
    if text and target in ("question", "student_solution", "ideal_solution", "ebs"):
        st.session_state[f"{target}_input"] = text[:3000] if target == "ebs" else text


def infer_solution_source(ideal: str, ebs: str) -> str:
    if ideal and "[AI 생성]" in ideal:
        return "AI 생성 풀이"
    if (ideal or "").strip() or (ebs or "").strip():
        return "공식 해설"
    return "사용자 입력"


init_db()
ensure_metadata_columns()
init_session()
user_id, auth_label = require_access_gate()
_apply_pending_load()
_apply_pending_correction()

with st.sidebar:
    st.markdown(f"**접속 계정:** {auth_label} (`{user_id}`)")
    st.caption("저장소: Supabase PostgreSQL" if use_postgres() else "저장소: 로컬 SQLite (임시)")
    st.caption("AI 제공자: Gemini / Groq API (무료 사용량 한도 내 설정; 무제한 무료는 아님)")
    if st.button("로그아웃", use_container_width=True):
        st.session_state.pop("auth_user_id", None)
        st.session_state.pop("auth_label", None)
        st.rerun()


st.title(f"📘 {APP_TITLE}")
tab_new, tab_records, tab_checklist = st.tabs(["✍️ 오답 분석", "📚 기록 관리", "✅ 교정 체크리스트"])

with tab_new:
    problem_type = st.selectbox("문제 구분", ["기출", "비기출"], key="problem_type")
    exam_year, exam_type, question_number, exam_format, ebs_solution, subject = None, None, "", None, "", None
    if problem_type == "기출":
        exam_year = st.selectbox("시험 연도(학년도)", list(range(2030, 1993, -1)), key="exam_year")
        year_formats = formats_for_year(exam_year)
        exam_format = st.selectbox("체형", year_formats, key="exam_format_input")
        year_subjects = subjects_for_year(exam_year, exam_format)
        subject = st.selectbox("과목", year_subjects, key="subject_input")
        question_number = st.text_input("문제 번호 (인식 타겟)", key="question_number")
    else:
        subject = st.selectbox("과목", SUBJECTS_2028_ONWARD, key="subject_input")

    with st.expander("📷 이미지·PDF에서 문제/풀이 인식하기", expanded=False):
        st.caption("수학 수식 이미지 인식(비전 AI) 기능입니다. 업로드 자료의 역할을 선택하면 그 내용만 지정 입력란에 추출합니다. 문제 이미지와 학생 풀이 이미지는 각각 역할을 선택해 따로 인식시키세요. 수식·기호는 인식 후 반드시 검수하세요.")
        upload_target = st.selectbox("인식 결과를 넣을 입력란", ["question", "student_solution", "ideal_solution", "ebs"], format_func=lambda x: {"question":"문제", "student_solution":"내 풀이", "ideal_solution":"참고 풀이", "ebs":"EBS/추가 해설"}[x], key="upload_target")
        image_file = st.file_uploader("이미지 업로드 (PNG/JPG/JPEG/WEBP)", type=["png", "jpg", "jpeg", "webp"], key="math_image_upload")
        if image_file is not None and st.button("🧠 수식 이미지 인식 실행", key="run_image_ocr"):
            with st.spinner("이미지를 읽고 있습니다..."):
                try:
                    parsed = extract_from_image(image_file.getvalue(), image_file.type or "image/png", upload_target, question_number)
                    if parsed.get("text"):
                        st.session_state["image_recognition_preview"] = parsed.get("text", "")
                        st.session_state["photo_uncertain"] = parsed.get("uncertain", [])
                        if parsed.get("role_match", True):
                            apply_upload_result(parsed, upload_target)
                            st.success(f"인식 완료 · 제공자: {parsed.get('provider', '알 수 없음')}. 선택한 [{upload_target}] 입력란에 반영했습니다.")
                        else:
                            st.warning("이미지 역할을 확실히 분리하지 못해 자동 반영하지 않았습니다. 아래 인식 결과를 확인하고 필요한 부분만 복사하세요.")
                            if parsed.get("role_note"):
                                st.caption(parsed["role_note"])
                        if parsed.get("uncertain"):
                            st.warning("검수 필요: " + ", ".join(map(str, parsed["uncertain"])))
                    else:
                        st.error("인식 결과가 비어 있습니다. 더 선명한 이미지 또는 수동 입력을 이용하세요.")
                    if parsed.get("fallback_note"):
                        st.info(parsed["fallback_note"])
                    if st.session_state.get("image_recognition_preview"):
                        st.text_area("이미지 인식 결과 미리보기", value=st.session_state["image_recognition_preview"], height=160, key="image_recognition_preview_display")
                    if parsed.get("errors"):
                        with st.expander("이미지 인식 시도 오류 보기"):
                            st.code("\n".join(parsed["errors"]))
                except Exception as exc:
                    st.error(f"이미지 OCR 실패: {exc}")
        pdf_file = st.file_uploader("PDF 업로드 (기출/해설)", type=["pdf"], key="math_pdf_upload")
        if pdf_file is not None and st.button("📄 PDF에서 문항 추출", key="run_pdf_extract"):
            if not question_number.strip():
                st.warning("PDF에서 특정 문항을 찾으려면 먼저 문제 번호를 입력하세요.")
            else:
                with st.spinner("PDF 페이지를 찾고 이미지 인식을 수행합니다..."):
                    try:
                        result = extract_from_pdf_bytes(pdf_file.getvalue(), question_number, upload_target)
                        extracted = result.get("ai_recognized") or result.get("text_excerpt") or ""
                        if extracted:
                            st.session_state[f"{upload_target}_input"] = extracted[:12000]
                            st.success(f"PDF 추출 완료 · 후보 페이지: {result.get('matched_pages', [])}. 선택한 입력란에 반영했습니다.")
                            st.text_area("PDF 추출 결과 미리보기", value=extracted, height=180, key="pdf_extract_preview")
                        else:
                            st.warning("문항을 찾지 못했습니다. 문제 번호와 PDF 텍스트를 확인하세요.")
                        if result.get("errors"):
                            st.warning("일부 페이지 인식 오류: " + " | ".join(result["errors"][:3]))
                    except Exception as exc:
                        st.error(f"PDF 추출 실패: {exc}")

    title = st.text_input("기록 제목", key="title_input")
    question = st.text_area("문제", height=150, key="question_input")
    ideal_solution = st.text_area("참고 풀이 (공식 해설 등)", height=90, key="ideal_solution_input")
    correct_answer = st.text_input("정답", key="correct_answer_input")
    render_answer_box(correct_answer, label="정답 확인")
    student_solution = st.text_area("내 풀이", height=200, key="student_solution_input")
    self_why_wrong = st.text_area("왜 틀렸는가? (선택 · 비워도 AI 분석 가능)", height=85, key="self_why_wrong_input")
    error_type = st.selectbox("내가 생각하는 오류 유형", ERROR_TYPES, key="error_type_input")
    error_step = st.text_area("오류가 발생한 단계", height=80, key="error_step_input")
    analyze_clicked = st.button("🤖 오답 AI 분석하기", type="primary", use_container_width=True)
    if analyze_clicked:
        if not question.strip() or not student_solution.strip() or not correct_answer.strip():
            st.warning("문제, 내 풀이, 정답을 입력한 뒤 분석을 실행하세요.")
        else:
            with st.spinner("AI가 오답 원인을 분석하고 있습니다..."):
                try:
                    res = analyze_wrong_answer(question, student_solution, correct_answer, ideal_solution, error_type, error_step, problem_type, exam_year, exam_type, question_number, ebs_solution, subject, exam_format, self_why_wrong)
                    st.session_state["ai_analysis"] = res["analysis"]
                    st.session_state["ai_pattern_name"] = res["pattern_name"]
                    st.session_state["ai_correction_suggestion"] = res["correction_suggestion"]
                    st.session_state["ai_recommended_type"] = res["recommended_error_type"]
                    st.session_state["ai_recommended_step"] = res["recommended_error_step"]
                    st.session_state["analysis_provider"] = res["provider"]
                    st.session_state["analysis_fallback_note"] = res["fallback_note"]
                    st.session_state["analysis_errors"] = res["errors"]
                except Exception as exc:
                    st.error(f"오답 분석 AI 호출 실패: {exc}")
    if st.session_state.get("ai_analysis"):
        st.markdown(st.session_state["ai_analysis"])
        st.caption(f"AI 제공자: {st.session_state.get('analysis_provider', '미확인')}")
        if st.session_state.get("analysis_fallback_note"):
            st.info(st.session_state["analysis_fallback_note"])
        if st.session_state.get("analysis_errors"):
            with st.expander("AI 폴백/호출 오류 세부 정보"):
                st.code("\n".join(st.session_state["analysis_errors"]))
        st.button("⬇️ AI 추천(오류유형·단계·행동강령) 불러오기", on_click=apply_ai_recommendation_cb, use_container_width=True)
    with st.expander("📝 오답노트 작성 도움 AI", expanded=False):
        render_socratic_panel(question, student_solution, key_prefix="new")
    with st.expander("💬 무엇이든 물어보세요", expanded=False):
        render_helper_ai_panel(question + "\n내 풀이: " + student_solution + "\n참고 풀이: " + ideal_solution, key_prefix="new")

    correction_method = st.text_area("교정 방법 · 행동강령", height=70, key="correction_method_input")
    review_note = st.text_area("복습 메모", key="review_note_input")
    if st.button("💾 현재 오답 기록 저장", type="primary", use_container_width=True):
        try:
            insert_record({
                "title": title.strip() or question.strip()[:50] or "제목 없는 오답",
                "question": question, "student_solution": student_solution, "correct_answer": correct_answer,
                "ideal_solution": ideal_solution, "error_type": error_type, "error_step": error_step,
                "ai_analysis": st.session_state.get("ai_analysis", ""),
                "ai_recommended_type": st.session_state.get("ai_recommended_type", ""),
                "ai_recommended_step": st.session_state.get("ai_recommended_step", ""),
                "review_note": review_note, "problem_type": problem_type,
                "exam_year": str(exam_year) if problem_type == "기출" else None,
                "exam_type": exam_type, "question_number": question_number, "ebs_solution": ebs_solution,
                "subject": subject, "exam_format": exam_format,
                "solution_source": infer_solution_source(ideal_solution, ebs_solution),
                "correction_method": correction_method, "linked_pattern": "",
            }, user_id=user_id)
            try:
                record_concrete_pattern(
                    st.session_state.get("ai_pattern_name", "") or error_type,
                    example_detail=title.strip() or question.strip()[:40],
                    action_rule=correction_method,
                    user_id=user_id,
                )
                st.success("오답 기록과 교정 체크리스트 저장 완료")
            except Exception as pattern_exc:
                st.warning(f"오답 기록은 저장됐지만 교정 체크리스트 반영에 실패했습니다: {pattern_exc}")
        except Exception as save_exc:
            st.error(f"오답 저장 실패: {save_exc}")

    st.button("🧹 새 문제 입력 · 앞의 내용 전체 초기화", on_click=reset_all_inputs_cb, use_container_width=True)

with tab_records:
    records = fetch_all_records(user_id)
    if not records:
        st.info("저장된 오답 기록이 없습니다.")
    else:
        f1, f2, f3, f4 = st.columns(4)
        kw = f1.text_input("검색어").strip().lower()
        db_subjs = {r["subject"] for r in records if r["subject"]}
        subj_opts = ["전체"] + all_subject_options() + sorted(db_subjs - set(all_subject_options()))
        f_subj = f2.selectbox("과목", subj_opts)
        f_year = f3.selectbox("연도", ["전체"] + sorted({str(r["exam_year"]) for r in records if r["exam_year"]}, reverse=True))
        f_err = f4.selectbox("오류 유형", ["전체"] + sorted({r["error_type"] for r in records if r["error_type"]}))
        filtered = [
            r for r in records
            if (f_subj == "전체" or (r["subject"] or "") == f_subj)
            and (f_year == "전체" or str(r["exam_year"] or "") == f_year)
            and (f_err == "전체" or (r["error_type"] or "") == f_err)
            and (not kw or kw in f"{r['title']} {r['question']} {r['review_note'] or ''}".lower())
        ]
        opts = {f"#{r['id']} | {r['title']} | {r['created_at']}": r["id"] for r in filtered}
        if opts:
            sel = st.selectbox("기록 선택", list(opts.keys()))
            rec = fetch_record(opts[sel], user_id)
            if rec:
                st.markdown(rec["question"])
                if rec["ideal_solution"]:
                    st.markdown("**참고 풀이**")
                    st.markdown(rec["ideal_solution"])
                render_answer_box(rec["correct_answer"], label="정답")
                st.markdown(f"**내 풀이:** {rec['student_solution']}")
                meta_parts = [p for p in [rec["problem_type"], rec["exam_year"], rec["exam_format"], rec["subject"], rec["question_number"] and f"{rec['question_number']}번"] if p]
                if meta_parts:
                    st.caption(" · ".join(meta_parts))
                if rec["self_why_wrong"]:
                    st.info(f"**내가 생각한 '왜 틀렸는가?':** {rec['self_why_wrong']}")
                st.markdown(f"- **오류 유형:** {rec['error_type'] or '미지정'} / **발생 단계:** {rec['error_step'] or '미입력'}")
                if rec["ai_analysis"]:
                    with st.expander("🤖 AI 오답 분석", expanded=True):
                        st.markdown(rec["ai_analysis"])
                        if rec["ai_recommended_type"] or rec["ai_recommended_step"]:
                            st.caption(f"AI 추천: {rec['ai_recommended_type'] or '-'} / {rec['ai_recommended_step'] or '-'}")
                if rec["correction_method"]:
                    st.success(f"**교정 방법 · 행동강령:** {rec['correction_method']}")
                if rec["review_note"]:
                    st.markdown(f"**복습 메모:** {rec['review_note']}")
                if rec["diagram_spec"]:
                    png = render_math_diagram(rec["diagram_spec"])
                    if png:
                        st.image(png)
                d1, d2 = st.columns(2)
                d1.download_button("⬇️ 노트 백업 (.md)", build_record_markdown(rec).encode("utf-8"), f"wrong_note_{rec['id']}.md", use_container_width=True)
                d2.download_button("⬇️ PDF 백업 (.pdf)", build_record_pdf_bytes(rec), f"wrong_note_{rec['id']}.pdf", use_container_width=True)
                confirm_rec_key = f"confirm_del_rec_{rec['id']}"
                if st.button("🗑️ 이 기록 삭제", use_container_width=True):
                    st.session_state[confirm_rec_key] = True
                    st.rerun()
                if st.session_state.get(confirm_rec_key):
                    st.warning("정말로 삭제하시겠습니까?")
                    cy, cn = st.columns(2)
                    if cy.button("예", key=f"yes_rec_{rec['id']}", use_container_width=True):
                        delete_record(rec["id"], user_id)
                        st.session_state.pop(confirm_rec_key, None)
                        st.rerun()
                    if cn.button("아니요", key=f"no_rec_{rec['id']}", use_container_width=True):
                        st.session_state.pop(confirm_rec_key, None)
                        st.rerun()

with tab_checklist:
    patterns = fetch_patterns(user_id)
    count_map = {p["display_text"]: p["occurrence_count"] for p in patterns}

    st.subheader("의식적 교정 체크리스트 (행동강령)")
    st.caption(
        "체크리스트 항목은 **행동강령(교정 방법)**입니다. "
        "'자세히 보기'에서 포괄 실수 유형과 구체 실수 이유를 확인하고, 행동강령을 수정·삭제할 수 있습니다."
    )

    c1, c2 = st.columns(2)
    if c1.button("🧹 중복 행동강령 정리", use_container_width=True):
        rem, mrg = cleanup_checklist(remove_cleared=False, deduplicate=True, user_id=user_id)
        st.success(f"병합 {mrg}건")
        st.rerun()
    if c2.button("🗑️ 완료 항목 일괄 삭제", use_container_width=True):
        st.session_state["confirm_bulk_clear"] = True
        st.rerun()
    if st.session_state.get("confirm_bulk_clear"):
        st.warning("정말로 삭제하시겠습니까?")
        by, bn = st.columns(2)
        if by.button("예", key="yes_bulk_clear", use_container_width=True):
            rem, _ = cleanup_checklist(remove_cleared=True, deduplicate=False, user_id=user_id)
            st.session_state.pop("confirm_bulk_clear", None)
            st.success(f"삭제 {rem}건")
            st.rerun()
        if bn.button("아니요", key="no_bulk_clear", use_container_width=True):
            st.session_state.pop("confirm_bulk_clear", None)
            st.rerun()

    for c in fetch_checklist_items(user_id):
        rel = c["related_pattern"] or ""
        cnt = max(count_map.get(rel, 0), c["relapse_count"] or 0)
        is_cleared = c["status"] == "cleared"
        label = f"~~{c['pattern_text']}~~" if is_cleared else c["pattern_text"]
        badge = repeat_color_badge(cnt)
        col_a, col_b = st.columns([4, 2])
        new_val = col_a.checkbox(label, value=is_cleared, key=f"chk_{c['id']}")
        if badge:
            bg, fg, txt = badge
            col_b.markdown(
                f'<div style="background:{bg};color:{fg};padding:4px 8px;border-radius:6px;'
                f'font-size:0.82rem;font-weight:700;text-align:center;">{html.escape(txt)}</div>',
                unsafe_allow_html=True,
            )
        else:
            col_b.caption(f"관련 {cnt}회")
        if new_val != is_cleared:
            toggle_checklist_cleared(c["id"], new_val, user_id)
            st.rerun()

        with st.expander("자세히 보기 (포괄 실수 유형 · 구체 실수 이유 · 행동강령 수정/삭제)"):
            st.markdown(f"- **포괄 실수 유형:** {rel or '미지정'}")
            st.markdown("**구체적인 실수 이유들**")
            try:
                exs = json.loads(c["examples_json"] or "[]")
            except Exception:
                exs = []
            if exs:
                for ex in exs:
                    st.markdown(f"- {ex}")
            else:
                st.caption("등록된 구체 실수 이유가 아직 없습니다.")

            edited_rule = st.text_area(
                "행동강령 수정",
                value=c["pattern_text"] or "",
                key=f"edit_rule_{c['id']}",
                height=65,
            )
            b_save, b_del = st.columns(2)
            if b_save.button("행동강령 저장", key=f"corr_save_{c['id']}", use_container_width=True):
                update_checklist_text(c["id"], edited_rule, user_id)
                st.success("저장됨")
                st.rerun()
            del_key = f"confirm_del_chk_{c['id']}"
            if b_del.button("삭제", key=f"del_chk_{c['id']}", use_container_width=True):
                st.session_state[del_key] = True
                st.rerun()
            if st.session_state.get(del_key):
                st.warning("정말로 삭제하시겠습니까?")
                dy, dn = st.columns(2)
                if dy.button("예", key=f"yes_chk_{c['id']}", use_container_width=True):
                    delete_checklist_item(c["id"], user_id)
                    st.session_state.pop(del_key, None)
                    st.rerun()
                if dn.button("아니요", key=f"no_chk_{c['id']}", use_container_width=True):
                    st.session_state.pop(del_key, None)
                    st.rerun()

    for idx, (a, b, score) in enumerate(find_similar_checklist_pairs(user_id)[:5]):
        with st.expander(f"유사 행동강령 병합 확인 #{idx+1} ({score})"):
            st.write(f"A: {a['pattern_text']}")
            st.write(f"B: {b['pattern_text']}")
            merged_txt = st.text_input("병합 문구", value=a["pattern_text"], key=f"mtxt_{a['id']}_{b['id']}")
            if st.button("병합 확정", key=f"mbtn_{a['id']}_{b['id']}"):
                merge_checklist_items(a["id"], b["id"], merged_txt, user_id)
                st.rerun()

