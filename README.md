# 수학 오답 노트 (Streamlit + Supabase)

## 처음부터 다시 세팅하는 순서
1. GitHub 저장소 루트에 `app.v70.py`와 `requirements.txt`를 업로드합니다.
   - 저장소 안에 `.streamlit/secrets.toml` 파일이 올라가 있다면 **삭제**합니다.
2. **Streamlit Community Cloud (`share.streamlit.io`)**에서:
   - Main file path를 `app.v70.py`로 맞춥니다.
   - **Settings → Secrets**에 `secrets.example.toml` 형식대로 `SUPABASE_DB_URL`을 입력하고 **Save**합니다.
   - 비밀번호에 `@` 등 특수문자가 있으면 URL 인코딩(`@` -> `%40`)합니다.
   - Supabase 비밀번호 재설정 팝업의 Direct 주소(`db....supabase.co`)는 쓰지 않고 **Pooler** 주소(`pooler.supabase.com`)를 사용합니다.
3. **Manage app**에서 앱을 재시작하고 Logs에 `[DB_DEBUG]` 호스트가 Pooler로 찍히는지 확인합니다.
