#!/usr/bin/env python3
"""E2E de passkeys (huella/cara) del jugador — LOCAL, no toca prod.

Usa un autenticador por SOFTWARE (llave P-256 de verdad + CBOR + firmas
ECDSA), así se prueba el backend completo sin navegador:

  1. Activar: clave incorrecta → 400; dealer → 403; OK → 201 y la passkey
     abre SOLO las cuentas que la clave abre (no la de otra clave).
  2. Un desafío = un intento (replay → 400). Origen ajeno → rechazo.
  3. Entrar: multi-cuenta → selector; firma falsa, sin verificación de
     usuario (UV) o credencial desconocida → 401.
  4. Cambio de clave: esa cuenta deja de abrirse; si cambian todas, la
     passkey se borra (passkey_revoked).
  5. Quitar: solo las propias (otro jugador → 404); después ya no entra.
  6. Desafío vencido o falsificado → 400. Borrar el usuario borra sus
     passkeys (CASCADE).
  7. Revisión: login sin escribir en DB; nadie quema el desafío de activación
     de otro; cuentas de staff con la misma clave NO entran por huella; quitar
     desde la otra cuenta de la misma sesión (multi-cuenta).

Uso: python scripts/e2e_passkeys.py
"""
import base64
import hashlib
import json
import os
import pathlib
import struct
import subprocess
import sys
import time

import hmac

import cbor2
import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from jose import jwt
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8022
BASE = f"http://127.0.0.1:{PORT}"
RP_ID = "localhost"
ORIGIN = "http://localhost:5173"
PHONE = "573009990111"
PW = "ClaveJugador1"
TAG = "PK-"


def load_env(path):
    env = {}
    p = ROOT / path
    if p.exists():
        for line in p.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


for k, v in load_env(".env").items():
    os.environ.setdefault(k, v)
assert "localhost:5433" in os.environ.get("DATABASE_URL", ""), "DATABASE_URL debe ser la DB LOCAL"
sys.path.insert(0, str(ROOT))
from app import accounts, auth_utils  # noqa: E402


def psql(sql):
    out = subprocess.run(
        ["docker", "exec", "-i", "poker_db", "psql", "-U", "poker_admin", "-d", "poker_treasury_db",
         "-t", "-A", "-F", "\t", "-c", sql], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"psql falló: {out.stderr}\nSQL: {sql}")
    return out.stdout.strip()


_passed = 0


def check(cond, m):
    global _passed
    if not cond:
        print(f"  \033[91m✗ {m}\033[0m")
        sys.exit(1)
    _passed += 1
    print(f"  \033[92m✓\033[0m {m}")


def b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


class SoftAuthenticator:
    """Un 'teléfono' con huella: guarda una llave P-256 por credencial."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.count = 0

    def _cose(self):
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})

    def create(self, options, origin=ORIGIN, transports=("internal",), cose=None):
        cdj = json.dumps({"type": "webauthn.create", "challenge": options["challenge"],
                          "origin": origin, "crossOrigin": False}).encode()
        auth_data = (hashlib.sha256(options["rp"]["id"].encode()).digest()
                     + bytes([0x45]) + struct.pack(">I", self.count)
                     + bytes(16) + struct.pack(">H", len(self.cred_id)) + self.cred_id + (cose or self._cose()))
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(cdj), "attestationObject": b64(att), "transports": transports},
                "clientExtensionResults": {}, "authenticatorAttachment": "platform"}

    def get(self, options, user_handle=b"", flags=0x05, signer=None):
        self.count += 1
        cdj = json.dumps({"type": "webauthn.get", "challenge": options["challenge"],
                          "origin": ORIGIN, "crossOrigin": False}).encode()
        auth_data = hashlib.sha256(RP_ID.encode()).digest() + bytes([flags]) + struct.pack(">I", self.count)
        sig = (signer or self.key).sign(auth_data + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"authenticatorData": b64(auth_data), "clientDataJSON": b64(cdj),
                             "signature": b64(sig), "userHandle": b64(user_handle)},
                "clientExtensionResults": {}, "authenticatorAttachment": "platform"}


def jwt_for(uid, club, role, uids=None):
    """Sesión abierta con la clave que esas cuentas tienen AHORA."""
    uids = uids or [uid]
    opened = [SimpleNamespace(id=u, hashed_password=psql(f"SELECT hashed_password FROM users WHERE id={u}")) for u in uids]
    return auth_utils.create_access_token({"sub": PHONE, "club_id": club, "user_id": uid,
                                           "role": role, "uids": uids, "marks": accounts.marks_for(opened)})


def new_hash(password):
    return auth_utils.get_password_hash(password).replace("'", "''")


def seed_user(club, role, name, password, phone=PHONE):
    psql(f"INSERT INTO users (club_id, role, is_active, hashed_password, phone, name) "
         f"VALUES ({club}, '{role}', true, '{new_hash(password)}', '{phone}', '{TAG}{name}');")
    return int(psql(f"SELECT id FROM users WHERE club_id={club} AND name='{TAG}{name}'"))


def register_club(c, email):
    r = c.post(f"{BASE}/auth/register", json={"name": f"Club {email}", "email": email,
                                              "password": "OwnerPass123", "accept_terms": True})
    check(r.status_code in (201, 400), f"club {email} listo")
    return int(psql(f"SELECT id FROM clubs WHERE email='{email}'"))


def cleanup_users():
    psql(f"DELETE FROM passkey_challenges WHERE user_id IN (SELECT id FROM users WHERE name LIKE '{TAG}%');")
    psql(f"DELETE FROM players WHERE name LIKE '{TAG}%';")
    psql(f"DELETE FROM users WHERE name LIKE '{TAG}%';")


def main():
    env = {**os.environ, "WEBAUTHN_RP_ID": RP_ID, "WEBAUTHN_ORIGINS": ORIGIN}
    proc = subprocess.Popen([str(ROOT / "venv/bin/uvicorn"), "app.main:app", "--host", "127.0.0.1",
                             "--port", str(PORT)], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        for _ in range(25):
            time.sleep(1)
            try:
                if httpx.get(f"{BASE}/", timeout=3).status_code == 200:
                    break
            except Exception:
                pass
        else:
            check(False, "el backend no levantó")

        with httpx.Client(timeout=30) as c:
            print("\n[0] Datos")
            cleanup_users()
            ca, cb = register_club(c, "pk-a@rakeflow.local"), register_club(c, "pk-b@rakeflow.local")
            p_a = seed_user(ca, "PLAYER", "JugadorA", PW)
            p_b = seed_user(cb, "PLAYER", "JugadorB", PW)              # misma persona, otro club, MISMA clave
            d_a = seed_user(ca, "DEALER", "DealerA", "OtraClave999")   # mismo número, OTRA clave
            q_a = seed_user(ca, "PLAYER", "OtroJugador", "ClaveQ1234", phone="573009990222")
            s_a = seed_user(ca, "CASHIER", "CajeroA", PW)              # misma clave, cuenta de STAFF
            h_pa = {"Authorization": f"Bearer {jwt_for(p_a, ca, 'player', [p_a, p_b])}"}
            h_q = {"Authorization": f"Bearer {jwt_for(q_a, ca, 'player')}"}
            h_d = {"Authorization": f"Bearer {jwt_for(d_a, ca, 'dealer')}"}
            check(True, f"jugador A={p_a} (club {ca}), B={p_b} (club {cb}), dealer={d_a}, otro={q_a}")

            print("\n[1] Activar")
            r = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": "mala"})
            check(r.status_code == 400 and r.json()["detail"]["code"] == "bad_password", "clave incorrecta → 400 bad_password")
            r = c.post(f"{BASE}/player/passkeys/register/options", headers=h_d, json={"password": "OtraClave999"})
            check(r.status_code == 403, f"dealer → 403 (got {r.status_code})")
            r = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": PW})
            check(r.status_code == 200, f"options → 200 (got {r.status_code}: {r.text[:100]})")
            opt = r.json()
            sel = opt["options"]["authenticatorSelection"]
            check(sel["residentKey"] == "required" and sel["userVerification"] == "required"
                  and sel["authenticatorAttachment"] == "platform", "pide huella del propio teléfono (platform + UV)")
            phone = SoftAuthenticator()
            r = c.post(f"{BASE}/player/passkeys/register/verify", headers=h_pa,
                       json={"challenge_id": opt["challenge_id"], "credential": phone.create(opt["options"])})
            check(r.status_code == 201, f"verify → 201 (got {r.status_code}: {r.text[:120]})")
            opens = json.loads(psql(f"SELECT opens FROM passkey_credentials WHERE credential_id='{b64(phone.cred_id)}'"))
            got = sorted(o["uid"] for o in opens)
            check(got == sorted([p_a, p_b]),
                  f"abre jugador A y B (misma clave), NO el dealer (otra clave) NI el cajero (staff): {got}")
            r = c.post(f"{BASE}/player/passkeys/register/verify", headers=h_pa,
                       json={"challenge_id": opt["challenge_id"], "credential": phone.create(opt["options"])})
            check(r.status_code == 400 and r.json()["detail"]["code"] == "challenge_expired", "reusar el desafío → 400")
            opt2 = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": PW}).json()
            check(len(opt2["options"]["excludeCredentials"]) == 1, "no duplica: excluye la huella ya activa")
            r = c.post(f"{BASE}/player/passkeys/register/verify", headers=h_pa,
                       json={"challenge_id": opt2["challenge_id"],
                             "credential": SoftAuthenticator().create(opt2["options"], origin="https://evil.example")})
            check(r.status_code == 400 and r.json()["detail"]["code"] == "verify_failed", "origen ajeno (phishing) → rechazado")
            lst = c.get(f"{BASE}/player/passkeys", headers=h_pa).json()["passkeys"]
            check(len(lst) == 1, "lista: 1 dispositivo")

            def login(auth, options=None, **kw):
                o = options or c.post(f"{BASE}/auth/passkey/options").json()
                cred = auth.get(o["options"], user_handle=f"rf-u{p_a}".encode(), **kw)
                return o, cred, c.post(f"{BASE}/auth/passkey/verify", json={"credential": cred})

            def forged_challenge(exp_delta, key=auth_utils.SECRET_KEY):
                body = os.urandom(16) + int(time.time() + exp_delta).to_bytes(8, "big")
                mac = hmac.new(key.encode(), b"rf-passkey-login|" + body, hashlib.sha256).digest()[:16]
                return {"options": {"challenge": b64(body + mac)}}

            print("\n[2] Entrar")
            n0 = psql("SELECT count(*) FROM passkey_challenges")
            o, cred, r = login(phone)
            check(r.status_code == 200 and r.json().get("multi_account") is True, "huella → selector multi-cuenta")
            check(int(psql("SELECT count(*) FROM passkey_challenges")) == int(n0) + 1,
                  "pedir el desafío de login no escribe en DB; solo la firma válida anota 1 fila")
            ids = sorted(a["user_id"] for a in r.json()["accounts"])
            check(ids == sorted([p_a, p_b]), f"ofrece A y B, no el dealer: {ids}")
            r2 = c.post(f"{BASE}/auth/select-account", json={"select_token": r.json()["select_token"], "user_id": p_a})
            check(r2.status_code == 200 and r2.json()["role"] == "player", "elegir cuenta → token de jugador")
            r = c.post(f"{BASE}/auth/passkey/verify", json={"credential": cred})
            check(r.status_code in (400, 401), f"reenviar la misma firma (replay) → rechazado ({r.status_code})")
            _, _, r = login(phone, options=forged_challenge(300, key="no-es-la-clave"))
            check(r.status_code == 400 and r.json()["detail"]["code"] == "challenge_expired",
                  "desafío inventado (firma HMAC falsa) → 400")
            _, _, r = login(phone, signer=ec.generate_private_key(ec.SECP256R1()))
            check(r.status_code == 401 and r.json()["detail"]["code"] == "verify_failed", "firma falsa → 401")
            _, _, r = login(phone, flags=0x01)
            check(r.status_code == 401, "sin verificación de usuario (sin huella) → 401")
            _, _, r = login(SoftAuthenticator())
            check(r.status_code == 401 and r.json()["detail"]["code"] == "passkey_unknown",
                  "credencial desconocida → 401 passkey_unknown")

            print("\n[3] Cambio de clave")
            psql(f"UPDATE users SET hashed_password='{new_hash('NuevaB1234')}' WHERE id={p_b};")
            _, _, r = login(phone)
            check(r.status_code == 200 and "access_token" in r.json() and not r.json().get("multi_account"),
                  "B cambió de clave → la huella entra directo solo a A")
            claims = jwt.decode(r.json()["access_token"], auth_utils.SECRET_KEY, algorithms=[auth_utils.ALGORITHM])
            check(claims["user_id"] == p_a and claims["uids"] == [p_a], f"token de A con uids=[A] (got {claims['uids']})")
            psql(f"UPDATE users SET hashed_password='{new_hash('NuevaA1234')}' WHERE id={p_a};")
            _, _, r = login(phone)
            check(r.status_code == 401 and r.json()["detail"]["code"] == "passkey_revoked", "todas cambiaron → passkey_revoked")
            check(psql(f"SELECT count(*) FROM passkey_credentials WHERE user_id={p_a}") == "0", "y la passkey se borró")

            print("\n[4] Quitar")
            h_pa = {"Authorization": f"Bearer {jwt_for(p_a, ca, 'player')}"}
            opt = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": "NuevaA1234"}).json()
            phone2 = SoftAuthenticator()
            pk_id = c.post(f"{BASE}/player/passkeys/register/verify", headers=h_pa,
                           json={"challenge_id": opt["challenge_id"], "credential": phone2.create(opt["options"])}).json()["id"]
            check(c.delete(f"{BASE}/player/passkeys/{pk_id}", headers=h_q).status_code == 404, "otro jugador no puede quitarla → 404")
            check(c.delete(f"{BASE}/player/passkeys/{pk_id}", headers=h_pa).status_code == 200, "el dueño la quita → 200")
            _, _, r = login(phone2)
            check(r.status_code == 401 and r.json()["detail"]["code"] == "passkey_unknown", "quitada → ya no entra")
            n_audit = int(psql(f"SELECT count(*) FROM audit_logs WHERE action IN ('PASSKEY_ADDED','PASSKEY_REMOVED') "
                               f"AND club_id={ca} AND created_at > now() - interval '5 minutes'"))
            check(n_audit >= 4, f"auditoría: activaciones y retiros registrados ({n_audit})")

            print("\n[5] Desafío vencido + borrado en cascada")
            _, _, r = login(phone2, options=forged_challenge(-60))
            check(r.status_code == 400 and r.json()["detail"]["code"] == "challenge_expired", "desafío vencido → 400")
            opt = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": "NuevaA1234"}).json()
            c.post(f"{BASE}/player/passkeys/register/verify", headers=h_pa,
                   json={"challenge_id": opt["challenge_id"], "credential": SoftAuthenticator().create(opt["options"])})
            check(psql(f"SELECT count(*) FROM passkey_credentials WHERE user_id={p_a}") == "1", "passkey activa antes de borrar")
            print("\n[6] Hallazgos de la revisión")
            opt_v = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": "NuevaA1234"}).json()
            r = c.post(f"{BASE}/player/passkeys/register/verify", headers=h_q,
                       json={"challenge_id": opt_v["challenge_id"], "credential": SoftAuthenticator().create(opt_v["options"])})
            check(r.status_code == 400, "otro jugador manda MI challenge_id → 400")
            r = c.post(f"{BASE}/player/passkeys/register/verify", headers=h_pa,
                       json={"challenge_id": opt_v["challenge_id"], "credential": SoftAuthenticator().create(opt_v["options"])})
            check(r.status_code == 201, "…y mi desafío sigue sirviendo (no lo quemó)")
            psql(f"UPDATE users SET hashed_password='{new_hash('NuevaA1234')}' WHERE id={p_b};")
            h_pb = {"Authorization": f"Bearer {jwt_for(p_b, cb, 'player', [p_a, p_b])}"}
            lst = c.get(f"{BASE}/player/passkeys", headers=h_pb).json()["passkeys"]
            check(len(lst) == 2, f"desde la cuenta B de la misma sesión se ven las huellas de A ({len(lst)})")
            check(c.delete(f"{BASE}/player/passkeys/{lst[0]['id']}", headers=h_pb).status_code == 200,
                  "…y se pueden quitar (multi-cuenta)")

            log = psql(f"SELECT a.club_id, u.id FROM audit_logs a JOIN users u ON u.id={p_a} "
                       f"WHERE a.action='PASSKEY_REMOVED' AND a.entity_id={lst[0]['id']}")
            check(log == f"{ca}\t{p_a}", f"quitarla desde B se audita en el club de la huella (A), no en B: {log!r}")
            check(psql(f"SELECT count(*) FROM audit_logs WHERE club_id IN ({ca},{cb}) AND (action LIKE 'PASSKEY%' OR meta::text LIKE '%passkey%') "
                       "AND meta::text LIKE '%accounts%'") == "0",
                  "la auditoría no revela que el jugador tiene cuentas en otros clubes")

            print("\n[6b] Clave cambiada en una sola cuenta + reset de acceso")
            psql(f"UPDATE users SET hashed_password='{new_hash('SoloA12345')}' WHERE id={p_a};")
            h_pa = {"Authorization": f"Bearer {jwt_for(p_a, ca, 'player')}"}
            r = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": "SoloA12345"})
            check(r.status_code == 200 and r.json()["options"].get("excludeCredentials", []) == [],
                  "la huella vieja no impide volver a activarla con la clave nueva")
            r = c.post(f"{BASE}/player/passkeys/register/verify", headers=h_pa,
                       json={"challenge_id": r.json()["challenge_id"],
                             "credential": SoftAuthenticator().create(r.json()["options"])})
            check(r.status_code == 201, "y queda activa")
            c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": "SoloA12345"})
            check(psql(f"SELECT count(*) FROM passkey_challenges WHERE user_id={p_a}") == "1", "queda un desafío pendiente")
            psql(f"INSERT INTO players (club_id, name, phone, user_id) VALUES ({ca}, '{TAG}Ficha', '{PHONE}', {p_a});")
            ficha = psql(f"SELECT id FROM players WHERE user_id={p_a}")
            owner = c.post(f"{BASE}/auth/login", json={"username": "pk-a@rakeflow.local", "password": "OwnerPass123"}).json()
            r = c.post(f"{BASE}/players/{ficha}/reset-access", json={},
                       headers={"Authorization": f"Bearer {owner['access_token']}"})
            check(r.status_code == 201, f"el club resetea el acceso del jugador (got {r.status_code}: {r.text[:100]})")
            check(psql(f"SELECT count(*) FROM passkey_credentials WHERE user_id={p_a}") == "0",
                  "el reset borra las huellas del dueño anterior")
            check(psql(f"SELECT count(*) FROM passkey_challenges WHERE user_id={p_a}") == "0", "…y sus desafíos pendientes")
            psql(f"UPDATE users SET hashed_password='{new_hash('NuevaA1234')}' WHERE id={p_a};")
            h_pa = {"Authorization": f"Bearer {jwt_for(p_a, ca, 'player')}"}

            print("\n[6c] Qué huellas ve y quita cada sesión")

            def options(h, pw="NuevaA1234"):
                r = c.post(f"{BASE}/player/passkeys/register/options", headers=h, json={"password": pw})
                check(r.status_code == 200, "desafío para activar") if r.status_code != 200 else None
                return r.json()

            def verify(h, opt, auth, **kw):
                return c.post(f"{BASE}/player/passkeys/register/verify", headers=h,
                              json={"challenge_id": opt["challenge_id"], "credential": auth.create(opt["options"], **kw)})

            def enroll(h):
                auth = SoftAuthenticator()
                auth.id = verify(h, options(h), auth).json()["id"]
                return auth

            def ids_de(h):
                return [p["id"] for p in c.get(f"{BASE}/player/passkeys", headers=h).json()["passkeys"]]

            psql(f"UPDATE users SET hashed_password='{new_hash('NuevaA1234')}' WHERE id={p_b};")
            psql("DELETE FROM passkey_credentials;")
            h_ab = {"Authorization": f"Bearer {jwt_for(p_a, ca, 'player', [p_a, p_b])}"}
            h_solo_b = {"Authorization": f"Bearer {jwt_for(p_b, cb, 'player')}"}
            ph = enroll(h_ab)
            psql(f"UPDATE users SET is_active=false WHERE id={p_a};")
            check(ids_de(h_solo_b) == [ph.id], "A desactivada: desde B se ve la huella de A que abre B")
            _, _, r = login(ph)
            check(r.status_code == 200 and "access_token" in r.json(), "…que sigue abriendo B")
            check(c.delete(f"{BASE}/player/passkeys/{ph.id}", headers=h_solo_b).status_code == 200, "…y desde B se puede quitar")
            _, _, r = login(ph)
            check(r.status_code == 401 and r.json()["detail"]["code"] == "passkey_unknown", "…y deja de abrir B")
            psql(f"UPDATE users SET is_active=true WHERE id={p_a};")

            h_vieja = {"Authorization": f"Bearer {jwt_for(p_b, cb, 'player', [p_a, p_b])}"}
            psql(f"UPDATE users SET hashed_password='{new_hash('DuenoNuevo1')}' WHERE id={p_a};")
            h_nuevo = {"Authorization": f"Bearer {jwt_for(p_a, ca, 'player')}"}
            opt = options(h_nuevo, "DuenoNuevo1")
            nueva = verify(h_nuevo, opt, SoftAuthenticator()).json()["id"]
            check(ids_de(h_vieja) == [], "una sesión anterior al cambio de dueño no ve la huella del dueño nuevo")
            check(c.delete(f"{BASE}/player/passkeys/{nueva}", headers=h_vieja).status_code == 404, "…ni la puede quitar")
            check(ids_de(h_nuevo) == [nueva], "el dueño nuevo sí la ve")

            print("\n[6d] Datos malformados, simultáneos y topes: nunca un 500")
            psql(f"DELETE FROM passkey_credentials; UPDATE users SET hashed_password='{new_hash('NuevaA1234')}' WHERE id={p_a};")
            h_pa = {"Authorization": f"Bearer {jwt_for(p_a, ca, 'player')}"}
            for t in ("internal", 5, {"a": 1}, ["internal\x00"], [None, "x" * 5000]):
                r = verify(h_pa, options(h_pa), SoftAuthenticator(), transports=t)
                check(r.status_code == 201, f"transports {str(t)[:20]!r} → se ignora lo que no sirve (got {r.status_code})")
            largo = SoftAuthenticator()
            largo.cred_id = os.urandom(3000)
            check(verify(h_pa, options(h_pa), largo).status_code == 400, "id de 3.000 bytes → 400")
            r = verify(h_pa, options(h_pa), SoftAuthenticator(), cose=cbor2.dumps([]))
            check(r.status_code == 400, f"llave con formato raro → 400 (got {r.status_code})")
            r = c.post(f"{BASE}/player/passkeys/register/verify", headers=h_pa, json={"challenge_id": 2**31, "credential": {}})
            check(r.status_code == 422, f"challenge_id enorme → 422 (got {r.status_code})")
            r = c.delete(f"{BASE}/player/passkeys/{2**31}", headers=h_pa)
            check(r.status_code == 422, f"id enorme al quitar → 422 (got {r.status_code})")
            js = {**h_pa, "content-type": "application/json"}
            r = c.post(f"{BASE}/player/passkeys/register/options", headers=js, content=b'{"password":"\\ud800"}')
            check(r.status_code in (400, 422), f"clave con texto inválido → 4xx (got {r.status_code})")
            r = c.post(f"{BASE}/auth/passkey/verify", headers=js, content=b'{"credential":{"rawId":"\\ud800","response":{}}}')
            check(r.status_code in (400, 422), f"rawId con texto inválido → 4xx (got {r.status_code})")
            login_o = c.post(f"{BASE}/auth/passkey/options").json()
            cred = SoftAuthenticator().get(login_o["options"])
            cred["rawId"] = "\ud800"
            r = c.post(f"{BASE}/auth/passkey/verify", headers=js, content=json.dumps({"credential": cred}).encode())
            check(r.status_code in (400, 422), f"rawId inválido con desafío bueno → 4xx (got {r.status_code})")

            psql("DELETE FROM passkey_credentials;")
            retos = [options(h_pa) for _ in range(12)]
            with ThreadPoolExecutor(12) as ex:
                st = list(ex.map(lambda o: verify(h_pa, o, SoftAuthenticator()).status_code, retos))
            check(sorted(st) == [201] * 10 + [400] * 2, f"12 activaciones a la vez: el tope de 10 vale ({sorted(st)})")
            psql("DELETE FROM passkey_credentials;")
            misma, retos = SoftAuthenticator(), [options(h_pa) for _ in range(6)]
            with ThreadPoolExecutor(6) as ex:
                st = list(ex.map(lambda o: verify(h_pa, o, misma).status_code, retos))
            check(set(st) == {201} and psql("SELECT count(*) FROM passkey_credentials") == "1",
                  f"la misma huella 6 veces a la vez queda una sola ({st})")
            vistos = set()
            for _ in range(8):
                psql("DELETE FROM passkey_credentials;")
                ph = enroll(h_pa)
                cred = ph.get(c.post(f"{BASE}/auth/passkey/options").json()["options"])
                with ThreadPoolExecutor(3) as ex:
                    f1 = ex.submit(c.post, f"{BASE}/auth/passkey/verify", json={"credential": cred})
                    f2 = ex.submit(c.delete, f"{BASE}/player/passkeys/{ph.id}", headers=h_pa)
                    f3 = ex.submit(c.delete, f"{BASE}/player/passkeys/{ph.id}", headers=h_pa)
                    vistos |= {f1.result().status_code, f2.result().status_code, f3.result().status_code}
            check(vistos <= {200, 401, 404}, f"quitarla mientras se usa: sin errores ({sorted(vistos)})")

            h_pa["X-Real-IP"] = "10.0.0.2"  # cupo por IP aparte: acá se cuentan claves, no pedidos
            print("\n[6e] Cuenta desactivada y contador de claves malas")
            ph = enroll(h_pa)
            psql(f"UPDATE users SET is_active=false WHERE id IN ({p_a},{p_b});")
            _, _, r = login(ph)
            check(r.status_code == 401 and r.json()["detail"]["code"] == "account_inactive",
                  f"desactivada: lo dice, no habla de la clave ({r.text[:120]})")
            psql(f"UPDATE users SET is_active=true WHERE id IN ({p_a},{p_b});")
            _, _, r = login(ph)
            check(r.status_code == 200, "al reactivarla la huella vuelve a servir")
            for pw in ["mala"] * 9 + ["NuevaA1234"] + ["mala"] * 9:
                r = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": pw})
            r = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": "NuevaA1234"})
            check(r.status_code == 200, "acertar la clave reinicia el contador de fallos")
            check(psql("SELECT count(*) FROM audit_logs WHERE action='LOGIN_SUCCESS' AND meta::text LIKE '%passkey_id%'") == "0",
                  "el ingreso no anota qué huella se usó")

            print("\n[7] Freno de claves malas (compartido con el login)")
            for _ in range(10):
                r = c.post(f"{BASE}/player/passkeys/register/options", headers=h_q, json={"password": "mala"})
            check(r.status_code == 400, "10 claves malas al activar → 400 cada una")
            r = c.post(f"{BASE}/player/passkeys/register/options", headers=h_q, json={"password": "ClaveQ1234"})
            check(r.status_code == 429 and r.json()["detail"]["code"] == "too_many_attempts",
                  f"la siguiente → 429 aunque la clave sea la buena (got {r.status_code})")
            r = c.post(f"{BASE}/auth/login", json={"username": "573009990222", "password": "ClaveQ1234"})
            check(r.status_code == 429, f"y el login de esa cuenta también queda frenado (got {r.status_code})")
            r = c.post(f"{BASE}/player/passkeys/register/options", headers=h_pa, json={"password": "NuevaA1234"})
            check(r.status_code == 200, "otro jugador no se ve afectado")

            cleanup_users()
            check(psql(f"SELECT count(*) FROM passkey_credentials WHERE user_id={p_a}") == "0",
                  "borrar el usuario borra sus passkeys (ON DELETE CASCADE)")
    finally:
        try:
            cleanup_users()
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    print(f"\n\033[92m\033[1m✓ TODO OK — {_passed} chequeos pasaron\033[0m")


if __name__ == "__main__":
    main()
