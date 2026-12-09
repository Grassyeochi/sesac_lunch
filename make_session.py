#!/usr/bin/env python3
"""브라우저 쿠키 값으로 instaloader 세션 파일을 만든다."""
import instaloader

user = input("계정 사용자 이름: ").strip()

cookies = {}
for key in ["sessionid", "csrftoken", "ds_user_id"]:
    value = input(f"{key}: ").strip()   # 입력값이 화면에 보임
    if not value:
        raise SystemExit(f"{key} 는 필수입니다.")
    cookies[key] = value

L = instaloader.Instaloader()
L.load_session(user, cookies)

who = L.test_login()
if who != user:
    raise SystemExit(f"로그인 확인 실패 (응답: {who}). 쿠키 값을 다시 확인하세요.")

L.save_session_to_file()  # ~/.config/instaloader/session-<user>
print(f"세션 저장 완료: {who}")
