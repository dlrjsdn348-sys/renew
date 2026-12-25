import base64
import json
import logging
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any
from urllib import error, request

import pandas as pd
import psycopg
from psycopg.rows import dict_row
import streamlit as st

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("wrong_answer_ai_v70")

APP_TITLE = "AI 오답노트 워크스페이스 (v70)"
EXAM_TYPES = ["기출", "비기출"]
ERROR_TAGS = ["개념 부족", "계산 실수", "문제 이해", "시간 부족", "선지 함정"]
STATUS_OPTIONS = ["미해결", "재풀이 중", "복습 완료"]
SUBJECT_OPTIONS = ["수학", "영어", "국어", "탐구", "기타"]


def _mask_db_url(url: str) -> str:
    return re.sub(r"://([^:]+):([^@]+)@", r"://\1:***@", url or "")


def get_secret_str(key: str, default: str = "") -> str:
    val = st.secrets.get(key, default)
    return val.strip() if isinstance(val, str) else default


def get_db_url() -> str:
    url = get_secret_str("SUPABASE_DB_URL")
    if not url:
        st.error("Secrets에 `SUPABASE_DB_URL`이 설정되지 않았습니다.")
        st.stop()
    return url


def load_access_codes() -> dict[str, dict[str, Any]]:
    raw = st.secrets.get("ACCESS_CODES_JSON", "{}")
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            st.error(f"ACCESS_CODES_JSON 파싱 실패: {exc}")
            st.stop()
    else:
        st.error("ACCESS_CODES_JSON 형식이 올바르지 않습니다.")
        st.stop()

    codes: dict[str, dict[str, Any]] = {}
    for code, cfg in data.items():
        if not isinstance(cfg, dict) or not cfg.get("active", True):
            continue
        codes[str(code).strip().upper()] = {
            "user_id": str(cfg.get("user_id", code)).strip(),
            "label": str(cfg.get("label", code)).strip(),
            "role": str(cfg.get("role", "student")).strip().lower(),
            "active": True,
        }
    return codes


@contextmanager
def get_db_conn():
    db_url = get_db_url()
    conn = None
    try:
        conn = psycopg.connect(
            db_url,
            row_factory=dict_row,
            connect_timeout=10,
            prepare_threshold=None,
        )
        yield conn
        conn.commit()
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        logger.error("DB 작업 실패 (%s): %s", _mask_db_url(db_url), exc)
        raise
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS wrong_answer_items (
    id BIGSERIAL PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    owner_label TEXT NOT NULL DEFAULT '',
    exam_type TEXT NOT NULL DEFAULT '기출',
    subject TEXT NOT NULL DEFAULT '수학',
    title TEXT NOT NULL,
    question_text TEXT NOT NULL DEFAULT '',
    student_attempt TEXT NOT NULL DEFAULT '',
    error_tag TEXT NOT NULL DEFAULT '개념 부족',
    status TEXT NOT NULL DEFAULT '미해결',
    rechecked BOOLEAN NOT NULL DEFAULT FALSE,
    ai_provider TEXT NOT NULL DEFAULT '',
    ai_feedback TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_wrong_answers_owner_updated
    ON wrong_answer_items (owner_user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS audit_logs (
    id BIGSERIAL PRIMARY KEY,
    actor_user_id TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    action TEXT NOT NULL,
    target_id BIGINT,
    detail TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


@st.cache_resource
def init_schema_once(db_fingerprint: str) -> tuple[bool, str]:
    try:
        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(SCHEMA_SQL)
        return True, "OK"
    except Exception as exc:
        logger.exception("스키마 초기화 실패")
        return False, str(exc)


def write_audit_log(
    actor_user_id: str,
    actor_role: str,
    action: str,
    target_id: int | None,
    detail: str = "",
) -> None:
    try:
        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO audit_logs (actor_user_id, actor_role, action, target_id, detail)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (actor_user_id, actor_role, action, target_id, detail[:400]),
                )
    except Exception:
        logger.warning("감사 로그 기록 생략 (%s)", action)


# ---------------------------------------------------------------------------
# AI 분석 (Gemini 우선 -> Groq openai/gpt-oss-120b 폴백 -> 기본 안내)
# ---------------------------------------------------------------------------
def _post_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: int = 40,
) -> dict[str, Any]:
    req = request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def analyze_wrong_answer_with_ai(
    exam_type: str,
    subject: str,
    title: str,
    question_text: str,
    student_attempt: str,
    error_tag: str,
    image_bytes: bytes | None = None,
    image_mime: str = "image/png",
) -> tuple[str, str]:
    prompt = (
        f"과목: {subject} | 구분: {exam_type} | 문항명: {title}\n"
        f"학생 자가진단 태그: {error_tag}\n"
        f"문제 내용:\n{question_text.strip() or '(첨부 이미지 참고)'}\n\n"
        f"학생 풀이/답안:\n{student_attempt.strip() or '(직접 입력 없음)'}\n\n"
        "아래 형식으로 한국어 오답 피드백을 작성해 주세요.\n"
        "1. 핵심 오답 원인 (1~2문장)\n"
        "2. 단계별 풀이 방향\n"
        "3. 재풀이 체크리스트 (한 줄)"
    )

    gemini_key = get_secret_str("GEMINI_API_KEY")
    if gemini_key:
        try:
            parts: list[dict[str, Any]] = [{"text": prompt}]
            if image_bytes:
                parts.append(
                    {
                        "inline_data": {
                            "mime_type": image_mime,
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                        }
                    }
                )
            data = _post_json(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_key}",
                {},
                {"contents": [{"parts": parts}]},
            )
            candidates = data.get("candidates") or []
            if candidates:
                out_parts = candidates[0].get("content", {}).get("parts") or []
                text = "\n".join(p.get("text", "") for p in out_parts if p.get("text")).strip()
                if text:
                    return "gemini-2.5-flash", text
        except (error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as exc:
            logger.warning("Gemini 호출 실패, Groq 폴백 시도: %s", exc)

    groq_key = get_secret_str("GROQ_API_KEY")
    groq_model = get_secret_str("GROQ_MODEL", "openai/gpt-oss-120b") or "openai/gpt-oss-120b"
    if groq_key:
        try:
            groq_prompt = prompt
            if image_bytes:
                groq_prompt += "\n(참고: 이미지 파일이 첨부되었으나 텍스트 폴백 모드로 분석 중입니다.)"
            data = _post_json(
                "https://api.groq.com/openai/v1/chat/completions",
                {"Authorization": f"Bearer {groq_key}"},
                {
                    "model": groq_model,
                    "messages": [
                        {"role": "system", "content": "당신은 꼼꼼하고 친절한 학습 오답 코치입니다."},
                        {"role": "user", "content": groq_prompt},
                    ],
                    "temperature": 0.3,
                },
            )
            choices = data.get("choices") or []
            if choices:
                text = (choices[0].get("message", {}).get("content") or "").strip()
                if text:
                    return f"groq:{groq_model}", text
        except (error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as exc:
            logger.warning("Groq 호출 실패, 기본 템플릿 폴백: %s", exc)

    fallback = (
        f"1. 핵심 오답 원인: '{error_tag}' 관점에서 조건 누락이나 풀이 순서를 다시 점검하세요.\n"
        f"2. 단계별 풀이 방향: {exam_type}({subject}) 문제의 요구사항과 주어진 수치를 분리해 다시 적어보세요.\n"
        "3. 재풀이 체크리스트: 해설을 보지 않고 핵심 1문제를 처음부터 끝까지 다시 풀어보기"
    )
    return "fallback-template", fallback


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------
def list_items(
    user_id: str,
    role: str,
    exam_type: str = "전체",
    status: str = "전체",
    error_tag: str = "전체",
    search: str = "",
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if role != "admin":
        clauses.append("owner_user_id = %s")
        params.append(user_id)
    if exam_type != "전체":
        clauses.append("exam_type = %s")
        params.append(exam_type)
    if status != "전체":
        clauses.append("status = %s")
        params.append(status)
    if error_tag != "전체":
        clauses.append("error_tag = %s")
        params.append(error_tag)
    if search.strip():
        like = f"%{search.strip()}%"
        clauses.append("(title ILIKE %s OR question_text ILIKE %s OR subject ILIKE %s)")
        params.extend([like, like, like])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT id, owner_user_id, owner_label, exam_type, subject, title,
               question_text, student_attempt, error_tag, status, rechecked,
               ai_provider, ai_feedback, created_at, updated_at
        FROM wrong_answer_items
        {where_sql}
        ORDER BY updated_at DESC, id DESC
        LIMIT 500
    """
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())


def create_item(payload: dict[str, Any], user_id: str, label: str, role: str) -> int:
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO wrong_answer_items (
                    owner_user_id, owner_label, exam_type, subject, title,
                    question_text, student_attempt, error_tag, status, rechecked,
                    ai_provider, ai_feedback
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    user_id,
                    label,
                    payload["exam_type"],
                    payload["subject"],
                    payload["title"].strip(),
                    payload["question_text"],
                    payload["student_attempt"],
                    payload["error_tag"],
                    payload["status"],
                    bool(payload["rechecked"]),
                    payload["ai_provider"],
                    payload["ai_feedback"],
                ),
            )
            new_id = int(cur.fetchone()["id"])
    write_audit_log(user_id, role, "CREATE_WRONG_ANSWER", new_id, payload["title"].strip())
    return new_id


def update_item(item_id: int, payload: dict[str, Any], user_id: str, role: str) -> bool:
    now = datetime.now(timezone.utc)
    owner_clause = "" if role == "admin" else " AND owner_user_id = %s"
    params: list[Any] = [
        payload["exam_type"],
        payload["subject"],
        payload["title"].strip(),
        payload["question_text"],
        payload["student_attempt"],
        payload["error_tag"],
        payload["status"],
        bool(payload["rechecked"]),
        payload["ai_provider"],
        payload["ai_feedback"],
        now,
        item_id,
    ]
    if role != "admin":
        params.append(user_id)

    sql = f"""
        UPDATE wrong_answer_items
        SET exam_type=%s, subject=%s, title=%s, question_text=%s,
            student_attempt=%s, error_tag=%s, status=%s, rechecked=%s,
            ai_provider=%s, ai_feedback=%s, updated_at=%s
        WHERE id=%s{owner_clause}
    """
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            ok = cur.rowcount > 0
    if ok:
        write_audit_log(user_id, role, "UPDATE_WRONG_ANSWER", item_id, payload["title"].strip())
    return ok


def toggle_rechecked(item_id: int, rechecked: bool, user_id: str, role: str) -> bool:
    now = datetime.now(timezone.utc)
    new_status = "복습 완료" if rechecked else "재풀이 중"
    owner_clause = "" if role == "admin" else " AND owner_user_id = %s"
    params: list[Any] = [rechecked, new_status, now, item_id]
    if role != "admin":
        params.append(user_id)

    sql = f"""
        UPDATE wrong_answer_items
        SET rechecked=%s, status=%s, updated_at=%s
        WHERE id=%s{owner_clause}
    """
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            ok = cur.rowcount > 0
    if ok:
        write_audit_log(user_id, role, "TOGGLE_RECHECK", item_id, f"rechecked={rechecked}")
    return ok


def delete_item(item_id: int, user_id: str, role: str) -> bool:
    if role == "admin":
        sql = "DELETE FROM wrong_answer_items WHERE id=%s"
        params: tuple[Any, ...] = (item_id,)
    else:
        sql = "DELETE FROM wrong_answer_items WHERE id=%s AND owner_user_id=%s"
        params = (item_id, user_id)

    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            ok = cur.rowcount > 0
    if ok:
        write_audit_log(user_id, role, "DELETE_WRONG_ANSWER", item_id, "")
    return ok


def list_audit_logs(limit: int = 100) -> list[dict[str, Any]]:
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, actor_user_id, actor_role, action, target_id, detail, created_at
                FROM audit_logs
                ORDER BY id DESC
                LIMIT %s
                """,
                (limit,),
            )
            return list(cur.fetchall())


# ---------------------------------------------------------------------------
# 인증 UI
# ---------------------------------------------------------------------------
def render_login(codes: dict[str, dict[str, Any]]) -> None:
    st.title(APP_TITLE)
    st.caption("발급된 접속 코드로 로그인하세요.")
    with st.form("login_form"):
        code_input = st.text_input("접속 코드", type="password", placeholder="예: STU-01").strip().upper()
        submitted = st.form_submit_button("로그인", use_container_width=True)

    if submitted:
        cfg = codes.get(code_input)
        if not cfg:
            st.error("등록되지 않았거나 비활성화된 접속 코드입니다.")
            return
        st.session_state["auth"] = {
            "code": code_input,
            "user_id": cfg["user_id"],
            "label": cfg["label"],
            "role": cfg["role"],
        }
        write_audit_log(cfg["user_id"], cfg["role"], "LOGIN", None, code_input)
        st.rerun()


# ---------------------------------------------------------------------------
# 메인 앱
# ---------------------------------------------------------------------------
def main() -> None:
    st.set_page_config(page_title=APP_TITLE, layout="wide")

    codes = load_access_codes()
    auth = st.session_state.get("auth")
    if not auth:
        render_login(codes)
        return

    user_id = auth["user_id"]
    label = auth["label"]
    role = auth["role"]

    db_url = get_db_url()
    schema_ok, schema_msg = init_schema_once(str(abs(hash(db_url))))

    with st.sidebar:
        st.markdown(f"### {label}")
        st.caption(f"ID: `{user_id}` · 권한: `{role}`")
        st.caption(f"DB 상태: `{'정상' if schema_ok else '오류'}`")
        st.caption(
            "AI 키: "
            f"Gemini `{'ON' if get_secret_str('GEMINI_API_KEY') else 'OFF'}` · "
            f"Groq `{'ON' if get_secret_str('GROQ_API_KEY') else 'OFF'}`"
        )
        if st.button("로그아웃", use_container_width=True):
            st.session_state.pop("auth", None)
            st.rerun()

    st.title(APP_TITLE)
    if not schema_ok:
        st.error(f"DB 초기화 실패: {schema_msg}")
        st.stop()

    tab_names = ["오답 체크리스트", "오답 등록·AI 분석", "수정·삭제"]
    if role == "admin":
        tab_names.append("감사 로그")
    tabs = st.tabs(tab_names)

    # 1. 체크리스트·필터·CSV
    with tabs[0]:
        f1, f2, f3, f4 = st.columns([1, 1, 1, 2])
        f_exam = f1.selectbox("기출/비기출", ["전체"] + EXAM_TYPES)
        f_status = f2.selectbox("상태", ["전체"] + STATUS_OPTIONS)
        f_tag = f3.selectbox("오답 태그", ["전체"] + ERROR_TAGS)
        f_search = f4.text_input("검색(문항명/문제/과목)")

        try:
            rows = list_items(user_id, role, f_exam, f_status, f_tag, f_search)
        except Exception as exc:
            st.error(f"조회 실패: {exc}")
            rows = []

        total_cnt = len(rows)
        done_cnt = sum(1 for r in rows if r["rechecked"])
        past_cnt = sum(1 for r in rows if r["exam_type"] == "기출")
        m1, m2, m3 = st.columns(3)
        m1.metric("전체 오답", total_cnt)
        m2.metric("복습 완료", f"{done_cnt} / {total_cnt}")
        m3.metric("기출 비율", f"{past_cnt} / {total_cnt}")

        if rows:
            df = pd.DataFrame(rows)
            st.dataframe(
                df[["id", "owner_user_id", "exam_type", "subject", "title", "error_tag", "status", "rechecked", "ai_provider", "updated_at"]],
                use_container_width=True,
                hide_index=True,
            )
            st.download_button(
                "CSV 다운로드",
                data=df.to_csv(index=False).encode("utf-8-sig"),
                file_name=f"wrong_answers_{user_id}.csv",
                mime="text/csv",
            )

            st.subheader("빠른 재풀이 체크")
            for r in rows[:30]:
                c_chk, c_info, c_exp = st.columns([0.12, 0.58, 0.30])
                checked = c_chk.checkbox(
                    "완료",
                    value=bool(r["rechecked"]),
                    key=f"chk_{r['id']}",
                    label_visibility="collapsed",
                )
                c_info.markdown(
                    f"**#{r['id']} [{r['exam_type']}·{r['subject']}] {r['title']}** "
                    f"`{r['error_tag']}` · `{r['status']}`"
                )
                if checked != bool(r["rechecked"]):
                    if toggle_rechecked(r["id"], checked, user_id, role):
                        st.rerun()
                with c_exp.expander("AI 피드백 보기"):
                    st.write(r["ai_feedback"] or "저장된 AI 피드백이 없습니다.")
        else:
            st.info("조건에 맞는 오답 항목이 없습니다.")

    # 2. 오답 등록 + AI 분석
    with tabs[1]:
        st.session_state.setdefault("draft_ai_provider", "")
        st.session_state.setdefault("draft_ai_feedback", "")

        c1, c2, c3, c4 = st.columns(4)
        exam_type = c1.selectbox("구분", EXAM_TYPES, key="new_exam_type")
        subject = c2.selectbox("과목", SUBJECT_OPTIONS, key="new_subject")
        error_tag = c3.selectbox("오답 태그", ERROR_TAGS, key="new_error_tag")
        status = c4.selectbox("상태", STATUS_OPTIONS, key="new_status")

        title = st.text_input("문항 제목 *", placeholder="예: 2025 수능 수학 14번", key="new_title")
        question_text = st.text_area("문제 텍스트", height=120, key="new_question")
        student_attempt = st.text_area("내 풀이 / 오답 메모", height=120, key="new_attempt")
        uploaded_img = st.file_uploader("문제/손글씨 이미지(선택)", type=["png", "jpg", "jpeg", "webp"])
        rechecked = st.checkbox("재풀이 완료 체크", value=False, key="new_rechecked")

        b_ai, b_save = st.columns(2)
        if b_ai.button("AI 오답 분석 실행", use_container_width=True):
            if not title.strip() and not question_text.strip() and not uploaded_img:
                st.warning("제목, 문제 텍스트, 이미지 중 하나는 입력하세요.")
            else:
                img_bytes = uploaded_img.getvalue() if uploaded_img else None
                img_mime = uploaded_img.type if uploaded_img and uploaded_img.type else "image/png"
                with st.spinner("AI 분석 중..."):
                    provider, feedback = analyze_wrong_answer_with_ai(
                        exam_type=exam_type,
                        subject=subject,
                        title=title or "무제",
                        question_text=question_text,
                        student_attempt=student_attempt,
                        error_tag=error_tag,
                        image_bytes=img_bytes,
                        image_mime=img_mime,
                    )
                st.session_state["draft_ai_provider"] = provider
                st.session_state["draft_ai_feedback"] = feedback
                st.rerun()

        if st.session_state["draft_ai_feedback"]:
            st.info(f"분석 엔진: `{st.session_state['draft_ai_provider']}`")
            st.markdown(st.session_state["draft_ai_feedback"])

        if b_save.button("DB에 저장", type="primary", use_container_width=True):
            if not title.strip():
                st.warning("문항 제목을 입력하세요.")
            else:
                try:
                    new_id = create_item(
                        {
                            "exam_type": exam_type,
                            "subject": subject,
                            "title": title,
                            "question_text": question_text,
                            "student_attempt": student_attempt,
                            "error_tag": error_tag,
                            "status": status,
                            "rechecked": rechecked,
                            "ai_provider": st.session_state["draft_ai_provider"],
                            "ai_feedback": st.session_state["draft_ai_feedback"],
                        },
                        user_id,
                        label,
                        role,
                    )
                    st.session_state["draft_ai_provider"] = ""
                    st.session_state["draft_ai_feedback"] = ""
                    st.success(f"저장 완료 (ID: {new_id})")
                    st.rerun()
                except Exception as exc:
                    st.error(f"저장 실패: {exc}")

    # 3. 수정·삭제
    with tabs[2]:
        try:
            rows = list_items(user_id, role)
        except Exception as exc:
            st.error(f"항목 로드 실패: {exc}")
            rows = []

        if not rows:
            st.info("수정하거나 삭제할 항목이 없습니다.")
        else:
            opt_map = {f"#{r['id']} [{r['exam_type']}] {r['title']} ({r['owner_user_id']})": r for r in rows}
            selected_key = st.selectbox("대상 항목", list(opt_map.keys()))
            target = opt_map[selected_key]

            with st.form("edit_wrong_answer_form"):
                c1, c2, c3, c4 = st.columns(4)
                e_exam = c1.selectbox("구분", EXAM_TYPES, index=EXAM_TYPES.index(target["exam_type"]) if target["exam_type"] in EXAM_TYPES else 0)
                e_subj = c2.selectbox("과목", SUBJECT_OPTIONS, index=SUBJECT_OPTIONS.index(target["subject"]) if target["subject"] in SUBJECT_OPTIONS else 0)
                e_tag = c3.selectbox("오답 태그", ERROR_TAGS, index=ERROR_TAGS.index(target["error_tag"]) if target["error_tag"] in ERROR_TAGS else 0)
                e_status = c4.selectbox("상태", STATUS_OPTIONS, index=STATUS_OPTIONS.index(target["status"]) if target["status"] in STATUS_OPTIONS else 0)
                e_title = st.text_input("문항 제목", value=target["title"])
                e_question = st.text_area("문제 텍스트", value=target["question_text"], height=100)
                e_attempt = st.text_area("내 풀이", value=target["student_attempt"], height=100)
                e_feedback = st.text_area("AI 피드백", value=target["ai_feedback"], height=120)
                e_rechecked = st.checkbox("재풀이 완료", value=bool(target["rechecked"]))
                save_edit = st.form_submit_button("수정 저장", use_container_width=True)

            if save_edit:
                if not e_title.strip():
                    st.warning("제목은 비워둘 수 없습니다.")
                else:
                    ok = update_item(
                        target["id"],
                        {
                            "exam_type": e_exam,
                            "subject": e_subj,
                            "title": e_title,
                            "question_text": e_question,
                            "student_attempt": e_attempt,
                            "error_tag": e_tag,
                            "status": e_status,
                            "rechecked": e_rechecked,
                            "ai_provider": target["ai_provider"],
                            "ai_feedback": e_feedback,
                        },
                        user_id,
                        role,
                    )
                    if ok:
                        st.success("수정되었습니다.")
                        st.rerun()
                    else:
                        st.error("수정 권한이 없거나 항목이 없습니다.")

            if st.button("선택 항목 삭제", type="secondary"):
                if delete_item(target["id"], user_id, role):
                    st.success("삭제되었습니다.")
                    st.rerun()
                else:
                    st.error("삭제 권한이 없거나 항목이 없습니다.")

    # 4. 관리자 감사 로그
    if role == "admin" and len(tabs) > 3:
        with tabs[3]:
            try:
                logs = list_audit_logs(150)
                if logs:
                    st.dataframe(pd.DataFrame(logs), use_container_width=True, hide_index=True)
                else:
                    st.info("로그가 없습니다.")
            except Exception as exc:
                st.error(f"로그 조회 실패: {exc}")


if __name__ == "__main__":
    main()
