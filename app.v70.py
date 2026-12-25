import json
import logging
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import psycopg
from psycopg.rows import dict_row
import streamlit as st

# ---------------------------------------------------------------------------
# 로깅 설정 (민감정보 마스킹 포함)
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("streamlit_supabase_app")

APP_TITLE = "통합 워크스페이스 (v70 Final)"
DEFAULT_PROJECT_REF = "dmigicxgvlgczlsdqktq"


def _mask_db_url(url: str) -> str:
    return re.sub(r"://([^:]+):([^@]+)@", r"://\1:***@", url or "")


# ---------------------------------------------------------------------------
# Secrets 로드 및 검증
# ---------------------------------------------------------------------------
def get_db_url() -> str:
    url = st.secrets.get("SUPABASE_DB_URL", "")
    if not isinstance(url, str) or not url.strip():
        st.error("Secrets에 `SUPABASE_DB_URL`이 설정되지 않았습니다.")
        st.stop()
    url = url.strip()
    if "db." in url and ".supabase.co:5432" in url:
        st.warning(
            "Direct DB 주소가 감지되었습니다. Streamlit Cloud에서는 "
            "Transaction Pooler(`aws-1-eu-west-1.pooler.supabase.com:6543`) 사용을 권장합니다."
        )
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

    normalized: dict[str, dict[str, Any]] = {}
    for code, cfg in data.items():
        if not isinstance(cfg, dict):
            continue
        if not cfg.get("active", True):
            continue
        normalized[str(code).strip().upper()] = {
            "user_id": str(cfg.get("user_id", code)).strip(),
            "label": str(cfg.get("label", code)).strip(),
            "role": str(cfg.get("role", "student")).strip().lower(),
            "active": True,
        }
    return normalized


# ---------------------------------------------------------------------------
# DB 연결 및 스키마 초기화 (Transaction Pooler 호환)
# ---------------------------------------------------------------------------
@contextmanager
def get_db_conn():
    db_url = get_db_url()
    conn = None
    try:
        # Transaction Pooler(pgbouncer) 환경에서는 autocommit/prepare_threshold 제어 권장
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
CREATE TABLE IF NOT EXISTS workspace_items (
    id BIGSERIAL PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    owner_label TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '일반',
    status TEXT NOT NULL DEFAULT '진행중',
    content TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_workspace_items_owner
    ON workspace_items (owner_user_id, updated_at DESC);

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
        logger.info("DB 스키마 초기화 완료 (fingerprint=%s)", db_fingerprint)
        return True, "OK"
    except Exception as exc:
        logger.exception("DB 스키마 초기화 실패")
        return False, str(exc)


# ---------------------------------------------------------------------------
# 감사 로그 및 CRUD (사용자별 격리 + 관리자 조회)
# ---------------------------------------------------------------------------
def write_audit_log(actor_user_id: str, actor_role: str, action: str, target_id: int | None, detail: str = "") -> None:
    try:
        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO audit_logs (actor_user_id, actor_role, action, target_id, detail)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (actor_user_id, actor_role, action, target_id, detail[:500]),
                )
    except Exception:
        logger.warning("감사 로그 기록 생략 (action=%s)", action)


def list_items(user_id: str, role: str, search: str = "", category: str = "전체") -> list[dict[str, Any]]:
    clauses = []
    params: list[Any] = []

    if role != "admin":
        clauses.append("owner_user_id = %s")
        params.append(user_id)

    if category != "전체":
        clauses.append("category = %s")
        params.append(category)

    if search.strip():
        clauses.append("(title ILIKE %s OR content ILIKE %s)")
        like = f"%{search.strip()}%"
        params.extend([like, like])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT id, owner_user_id, owner_label, title, category, status, content, created_at, updated_at
        FROM workspace_items
        {where_sql}
        ORDER BY updated_at DESC, id DESC
        LIMIT 500
    """
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())


def create_item(user_id: str, label: str, role: str, title: str, category: str, status: str, content: str) -> int:
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO workspace_items (owner_user_id, owner_label, title, category, status, content)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (user_id, label, title.strip(), category, status, content),
            )
            new_id = int(cur.fetchone()["id"])
    write_audit_log(user_id, role, "CREATE", new_id, title.strip())
    return new_id


def update_item(item_id: int, user_id: str, role: str, title: str, category: str, status: str, content: str) -> bool:
    now = datetime.now(timezone.utc)
    if role == "admin":
        sql = """
            UPDATE workspace_items
            SET title=%s, category=%s, status=%s, content=%s, updated_at=%s
            WHERE id=%s
        """
        params = (title.strip(), category, status, content, now, item_id)
    else:
        sql = """
            UPDATE workspace_items
            SET title=%s, category=%s, status=%s, content=%s, updated_at=%s
            WHERE id=%s AND owner_user_id=%s
        """
        params = (title.strip(), category, status, content, now, item_id, user_id)

    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            updated = cur.rowcount > 0
    if updated:
        write_audit_log(user_id, role, "UPDATE", item_id, title.strip())
    return updated


def delete_item(item_id: int, user_id: str, role: str) -> bool:
    if role == "admin":
        sql = "DELETE FROM workspace_items WHERE id=%s"
        params: tuple[Any, ...] = (item_id,)
    else:
        sql = "DELETE FROM workspace_items WHERE id=%s AND owner_user_id=%s"
        params = (item_id, user_id)

    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            deleted = cur.rowcount > 0
    if deleted:
        write_audit_log(user_id, role, "DELETE", item_id, "")
    return deleted


# ---------------------------------------------------------------------------
# 인증 UI
# ---------------------------------------------------------------------------
def render_login(codes: dict[str, dict[str, Any]]) -> None:
    st.title(APP_TITLE)
    st.caption("접속 코드를 입력해 로그인하세요.")

    with st.form("login_form", clear_on_submit=False):
        entered = st.text_input("접속 코드", type="password", placeholder="예: STU-01").strip().upper()
        submitted = st.form_submit_button("로그인", use_container_width=True)

    if submitted:
        if not codes:
            st.error("유효한 `ACCESS_CODES_JSON` 설정이 없습니다.")
            return
        cfg = codes.get(entered)
        if not cfg:
            st.error("등록되지 않았거나 비활성화된 접속 코드입니다.")
            return
        st.session_state["auth"] = {
            "code": entered,
            "user_id": cfg["user_id"],
            "label": cfg["label"],
            "role": cfg["role"],
        }
        write_audit_log(cfg["user_id"], cfg["role"], "LOGIN", None, entered)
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
    db_fingerprint = str(abs(hash(db_url)))
    schema_ok, schema_msg = init_schema_once(db_fingerprint)

    with st.sidebar:
        st.markdown(f"### {label}")
        st.caption(f"ID: `{user_id}` · 권한: `{role}`")
        st.caption(f"Pooler 상태: `{'정상' if schema_ok else '오류'}`")
        if st.button("로그아웃", use_container_width=True):
            st.session_state.pop("auth", None)
            st.rerun()

    st.title(APP_TITLE)
    if not schema_ok:
        st.error(f"DB 초기화에 실패했습니다: {schema_msg}")
        st.stop()

    tab_list, tab_create, tab_manage = st.tabs(["목록·검색·내보내기", "새 항목 작성", "수정·삭제"])

    with tab_list:
        col1, col2, col3 = st.columns([2, 1, 1])
        search = col1.text_input("검색(제목/내용)")
        category = col2.selectbox("분류", ["전체", "일반", "과제", "메모", "공지"])
        refresh = col3.button("새로고침", use_container_width=True)
        if refresh:
            st.rerun()

        try:
            rows = list_items(user_id, role, search=search, category=category)
        except Exception as exc:
            st.error(f"목록 조회 실패: {exc}")
            rows = []

        if rows:
            df = pd.DataFrame(rows)
            st.dataframe(df, use_container_width=True, hide_index=True)
            csv_bytes = df.to_csv(index=False).encode("utf-8-sig")
            st.download_button(
                "CSV 다운로드",
                data=csv_bytes,
                file_name=f"workspace_{user_id}.csv",
                mime="text/csv",
            )
        else:
            st.info("표시할 항목이 없습니다.")

    with tab_create:
        with st.form("create_form", clear_on_submit=True):
            title = st.text_input("제목 *")
            c1, c2 = st.columns(2)
            new_cat = c1.selectbox("분류", ["일반", "과제", "메모", "공지"])
            new_status = c2.selectbox("상태", ["진행중", "검토중", "완료"])
            content = st.text_area("내용", height=180)
            ok = st.form_submit_button("저장", use_container_width=True)

        if ok:
            if not title.strip():
                st.warning("제목을 입력하세요.")
            else:
                try:
                    new_id = create_item(user_id, label, role, title, new_cat, new_status, content)
                    st.success(f"저장되었습니다. (ID: {new_id})")
                except Exception as exc:
                    st.error(f"저장 실패: {exc}")

    with tab_manage:
        try:
            rows = list_items(user_id, role)
        except Exception as exc:
            st.error(f"항목 로드 실패: {exc}")
            rows = []

        if not rows:
            st.info("수정하거나 삭제할 항목이 없습니다.")
        else:
            options = {f"#{r['id']} · {r['title']} ({r['owner_user_id']})": r for r in rows}
            selected_key = st.selectbox("대상 항목 선택", list(options.keys()))
            target = options[selected_key]

            with st.form("edit_form"):
                e_title = st.text_input("제목", value=target["title"])
                c1, c2 = st.columns(2)
                cats = ["일반", "과제", "메모", "공지"]
                statuses = ["진행중", "검토중", "완료"]
                e_cat = c1.selectbox("분류", cats, index=cats.index(target["category"]) if target["category"] in cats else 0)
                e_status = c2.selectbox("상태", statuses, index=statuses.index(target["status"]) if target["status"] in statuses else 0)
                e_content = st.text_area("내용", value=target["content"], height=160)
                save_btn = st.form_submit_button("수정 저장", use_container_width=True)

            if save_btn:
                if not e_title.strip():
                    st.warning("제목은 비워둘 수 없습니다.")
                else:
                    if update_item(target["id"], user_id, role, e_title, e_cat, e_status, e_content):
                        st.success("수정되었습니다.")
                        st.rerun()
                    else:
                        st.error("수정 권한이 없거나 항목이 존재하지 않습니다.")

            if st.button("선택 항목 삭제", type="secondary"):
                if delete_item(target["id"], user_id, role):
                    st.success("삭제되었습니다.")
                    st.rerun()
                else:
                    st.error("삭제 권한이 없거나 항목이 존재하지 않습니다.")


if __name__ == "__main__":
    main()
