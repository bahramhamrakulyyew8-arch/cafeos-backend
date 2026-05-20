"""
Генератор secret.env для Oguzon Server.
Вызывается из install.bat.
"""
import os
import secrets

ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secret.env")

if os.path.isfile(ENV_FILE):
    print("[OK] secret.env uzhe sushchestvuet, propuskayu.")
else:
    key = secrets.token_urlsafe(64)
    with open(ENV_FILE, "w", encoding="utf-8") as f:
        f.write(f"SECRET_KEY={key}\n")
        f.write("OGUZON_CORS_ORIGINS=http://localhost,http://127.0.0.1\n")
    print(f"[OK] secret.env sozdan.")
