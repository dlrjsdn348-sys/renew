import json
import os
from urllib.parse import urlparse
import streamlit as st

APP_TITLE = "수학 오답 노트"


def _get_supabase_db_url() -> str:
    url = ""
    try:
        url = str(st.secrets.get("SUPABASE_DB_URL", "")).strip()
    except Exception:
        url = ""
    if not url:
        url = (os.getenv("SUPABASE_DB_URL") or "").strip()
    return url


def use_postgres() -> bool:
    return bool(_get_supabase_db_url())


def _pg_connect():
    import psycopg
    from psycopg.rows import dict_row

    url = _get_supabase_db_url()
    parsed = urlparse(url)
    print(
        f"[DB_DEBUG] host={parsed.hostname} port={parsed.port} user={parsed.username}",
        flush=True,
    )
    return psycopg.connect(
        url,
        row_factory=dict_row,
        autocommit=False,
        connect_timeout=10,
    )


def _to_pg_sql(sql: str) -> str:
    return sql.replace("?", "%s")


def init_db() -> None:
    if not use_postgres():
        return
    conn = _pg_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS wrong_notes (
                    id BIGSERIAL PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    subject TEXT NOT NULL DEFAULT '수학',
                    unit TEXT NOT NULL DEFAULT '',
                    question TEXT NOT NULL,
                    my_answer TEXT NOT NULL DEFAULT '',
                    correct_answer TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        conn.commit()
    finally:
        conn.close()


def add_note(
    user_id: str,
    subject: str,
    unit: str,
    question: str,
    my_answer: str,
    correct_answer: str,
    reason: str,
) -> None:
    if not use_postgres():
        st.session_state.setdefault("local_notes", []).append(
            {
                "user_id": user_id,
                "subject": subject,
                "unit": unit,
                "question": question,
                "my_answer": my_answer,
                "correct_answer": correct_answer,
                "reason": reason,
            }
        )
        return
    conn = _pg_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                _to_pg_sql(
                    """
                    INSERT INTO wrong_notes (user_id, subject, unit, question, my_answer, correct_answer, reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """
                ),
                (user_id, subject, unit, question, my_answer, correct_answer, reason),
            )
        conn.commit()
    finally:
        conn.close()


def list_notes(user_id: str) -> list[dict]:
    if not use_postgres():
        return [
            n for n in st.session_state.get("local_notes", []) if n.get("user_id") == user_id
        ]
    conn = _pg_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                _to_pg_sql(
                    """
                    SELECT id, subject, unit, question, my_answer, correct_answer, reason, created_at
                    FROM wrong_notes
                    WHERE user_id = ?
                    ORDER BY id DESC
                    """
                ),
                (user_id,),
            )
            return list(cur.fetchall())
    finally:
        conn.close()


def _load_access_codes() -> dict[str, dict]:
    raw = None
    try:
        raw = st.secrets.get("ACCESS_CODES_JSON", "")
    except Exception:
        raw = ""
    if not raw:
        raw = os.getenv("ACCESS_CODES_JSON")
    if isinstance(raw, dict):
        return {str(k).strip(): v for k, v in raw.items() if isinstance(v, dict)}
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k).strip(): v for k, v in parsed.items() if isinstance(v, dict)}
        except Exception:
            pass
    return {
        "ADMIN-001": {"user_id": "u_admin", "label": "운영자", "active": True},
        "STU-01": {"user_id": "u_01", "label": "학생 01", "active": True},
        "STU-02": {"user_id": "u_02", "label": "학생 02", "active": True},
    }


def require_access_gate() -> tuple[str, str]:
    if st.session_state.get("auth_user_id"):
        return st.session_state["auth_user_id"], st.session_state.get("auth_label", "")

    st.title(f"🔐 {APP_TITLE} — 접속 코드 입장")
    st.caption("배부받은 사용자별 접속 코드를 입력하세요.")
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


def main() -> None:
    st.set_page_config(page_title=APP_TITLE, layout="wide")
    user_id, label = require_access_gate()

    mode_label = "Supabase PostgreSQL" if use_postgres() else "로컬 임시 모드 (Secrets 미설정)"
    st.caption(f"접속자: {label} ({user_id}) · 저장소: {mode_label}")

    try:
        init_db()
    except Exception as e:
        st.error(f"DB 초기화 오류: {e}")
        st.info("Secrets의 SUPABASE_DB_URL이 Pooler 주소(pooler.supabase.com:6543)인지 확인하세요.")
        st.stop()

    with st.form("add_note_form", clear_on_submit=True):
        col1, col2 = st.columns(2)
        subject = col1.text_input("과목", value="수학")
        unit = col2.text_input("단원", placeholder="예: 미적분 - 극한")
        question = st.text_area("문제 / 핵심 내용")
        c1, c2 = st.columns(2)
        my_answer = c1.text_input("내 답")
        correct_answer = c2.text_input("정답")
        reason = st.text_input("오답 원인 / 메모")
        submitted = st.form_submit_button("오답 저장", type="primary")

    if submitted:
        if not question.strip():
            st.warning("문제 내용을 입력하세요.")
        else:
            add_note(user_id, subject.strip() or "수학", unit.strip(), question.strip(), my_answer.strip(), correct_answer.strip(), reason.strip())
            st.success("저장되었습니다.")
            st.rerun()

    st.subheader("내 오답 목록")
    notes = list_notes(user_id)
    if not notes:
        st.info("아직 저장된 오답이 없습니다.")
    else:
        for n in notes:
            with st.container(border=True):
                st.markdown(f"**[{n.get('subject', '')}] {n.get('unit', '')}**")
                st.write(n.get("question", ""))
                st.caption(f"내 답: {n.get('my_answer', '')} | 정답: {n.get('correct_answer', '')} | 메모: {n.get('reason', '')}")


if __name__ == "__main__":
    main()
