import hashlib, json, secrets, getpass
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"

def make_hash(password, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 180_000).hex()

with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
    config = json.load(f)

print("=" * 55)
print("CONFIGURAÇÃO DE ACESSO - DASHBOARD PCP")
print("=" * 55)
username = input("Novo usuário [pcp]: ").strip() or "pcp"
while True:
    password = getpass.getpass("Nova senha: ")
    confirm = getpass.getpass("Confirme a senha: ")
    if not password:
        print("A senha não pode ser vazia.")
    elif password != confirm:
        print("As senhas não conferem.")
    else:
        break

salt = secrets.token_bytes(16).hex()
config["dashboard_auth"] = {"username": username, "salt": salt, "password_hash": make_hash(password, salt)}
with open(CONFIG_FILE, "w", encoding="utf-8") as f:
    json.dump(config, f, ensure_ascii=False, indent=2)
print("\nAcesso do Dashboard PCP atualizado com sucesso.")
print("Reinicie o serviço do painel para aplicar a alteração.")
