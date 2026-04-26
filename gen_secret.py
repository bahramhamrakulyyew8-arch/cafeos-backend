"""Создаёт secret.env с SECRET_KEY и базовым CAFEOS_CORS_ORIGINS, если файла ещё нет."""
import os
import secrets

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secret.env")

if os.path.exists(PATH):
    print("[gen_secret] secret.env уже существует, пропускаю.")
    raise SystemExit(0)

with open(PATH, "w", encoding="utf-8") as f:
    f.write(f"SECRET_KEY={secrets.token_urlsafe(48)}\n")
    f.write("CAFEOS_CORS_ORIGINS=http://localhost,http://127.0.0.1\n")

print(f"[gen_secret] secret.env создан: {PATH}")
