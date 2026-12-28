"""e2e: al cambiar la clave de una cuenta (reset del club o del dueño) se cierran
sus sesiones anteriores, y solo esas. Cubre jugador, dealer, personal y dueño, y
las sesiones abiertas antes de este control (token sin `marks`).
Requiere uvicorn en :8010, su misma SECRET_KEY y E2E_DATABASE_URL.
Correr: venv/bin/python scripts/e2e_sesion_tras_cambio_clave.py"""
import asyncio
import os
import sys
import time

import asyncpg
import httpx
from jose import jwt

BASE = "http://127.0.0.1:8010"
SECRET_KEY = os.environ["SECRET_KEY"]
DB = os.environ["E2E_DATABASE_URL"]
DIA = 86400
suffix = os.urandom(4).hex()
_n = int.from_bytes(os.urandom(4), "big") % 10**8
CLAVE, OTRA_CLAVE = "Primera12345", "Segunda12345"

passed = failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  FAIL: {name}")


def tel(i):
    return f"35{(_n + i) % 10**8:08d}"


def sql(query, *args):
    async def go():
        conn = await asyncpg.connect(DB)
        try:
            return await conn.fetchval(query, *args)
        finally:
            await conn.close()
    return asyncio.run(go())


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def claims(token):
    return jwt.decode(token, SECRET_KEY, algorithms=["HS256"])


def anterior(token, hace):
    """La misma sesión como se emitía antes de este control, abierta hace `hace` segundos."""
    c = {k: v for k, v in claims(token).items() if k != "marks"}
    c["exp"] = int(time.time()) - hace + 30 * DIA
    return jwt.encode(c, SECRET_KEY, algorithm="HS256")


def entrar(c, usuario, clave):
    r = c.post("/auth/login", data={"username": usuario, "password": clave})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def estado(c, ruta, token):
    return c.get(ruta, headers=auth(token)).status_code


def alta(c, h, tipo, phone):
    ficha = c.post(f"/{tipo}/", json={"name": "Inventado", "phone": phone, "club_id": 1}, headers=h).json()
    r = c.post(f"/{tipo}/{ficha['id']}/invite", json={"phone": phone}, headers=h)
    assert r.status_code == 201, r.text
    return ficha["id"], activar(c, tipo, phone, r.json()["code"], CLAVE)


def activar(c, tipo, phone, code, clave):
    r = c.post(f"/{tipo}/activate", json={"phone": phone, "code": code, "password": clave})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def jugador_y_dealer(c, h, tipo, ruta, phone):
    ficha, t1 = alta(c, h, tipo, phone)
    uid = claims(t1)["user_id"]
    t2 = entrar(c, phone, CLAVE)
    # La cuenta se invitó hace 10 días; dos sesiones sin marcas: una de hace 5
    # días (legítima) y otra anterior a esa invitación.
    sql("UPDATE users SET invitation_sent_at = now() at time zone 'utc' - interval '10 days' WHERE id=$1", uid)
    v5, v20 = anterior(t1, 5 * DIA), anterior(t1, 20 * DIA)
    check(f"{tipo}: sus dos sesiones abren", {estado(c, ruta, t) for t in (t1, t2)} == {200})
    check(f"{tipo}: publicar no cierra una sesión anterior legítima", estado(c, ruta, v5) == 200)
    check(f"{tipo}: sesión de antes de la última invitación → 401", estado(c, ruta, v20) == 401)

    r = c.post(f"/{tipo}/{ficha}/reset-access", json={"phone": phone}, headers=h)
    assert r.status_code == 201, r.text
    check(f"{tipo}: pendiente de activar → 401", estado(c, ruta, t1) == 401)
    nuevo = activar(c, tipo, phone, r.json()["code"], OTRA_CLAVE)
    check(f"{tipo}: quien activa queda adentro", estado(c, ruta, nuevo) == 200)
    check(f"{tipo}: las sesiones de antes del reset → 401",
          [estado(c, ruta, t) for t in (t1, t2, v5)] == [401] * 3)
    check(f"{tipo}: entrar con la clave nueva → 200", estado(c, ruta, entrar(c, phone, OTRA_CLAVE)) == 200)


with httpx.Client(base_url=BASE, timeout=30, trust_env=False) as c:
    correo = f"sesion_{suffix}@test.local"
    r = c.post("/auth/register", json={"name": "Club Inventado", "email": correo,
                                       "password": CLAVE, "accept_terms": True})
    assert r.status_code == 201, r.text
    club = r.json()["club_id"]
    dueno = entrar(c, correo, CLAVE)
    h = auth(dueno)

    # --- 1 y 2. Jugador y dealer: el club resetea el acceso ---
    jugador_y_dealer(c, h, "players", "/player/my-profile", tel(1))
    jugador_y_dealer(c, h, "dealers", "/dealer/my-shift", tel(2))

    # --- 3. Personal: acepta la invitación ---
    correo_caja = f"caja_{suffix}@test.local"
    r = c.post("/users/invite", json={"email": correo_caja, "name": "Caja", "role": "cashier"}, headers=h)
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    invitacion = sql("SELECT invitation_token FROM users WHERE id=$1", uid)
    r = c.post("/users/accept-invitation", json={"token": invitacion, "name": "Caja", "password": CLAVE})
    assert r.status_code == 200, r.text
    caja = r.json()["access_token"]
    check("personal: recién aceptada la invitación → 200", estado(c, "/auth/me", caja) == 200)
    # Hoy ninguna pantalla cambia la clave del personal: se cambia en la base.
    sql("UPDATE users SET hashed_password = (SELECT hashed_password FROM clubs WHERE id=$2) WHERE id=$1", uid, club)
    check("personal: si su clave cambia → 401", estado(c, "/auth/me", caja) == 401)
    caja = entrar(c, correo_caja, CLAVE)

    # --- 4. Dueño: restablece su clave por correo ---
    otra = entrar(c, correo, CLAVE)
    v5 = anterior(dueno, 5 * DIA)
    check("dueño: publicar no cierra una sesión anterior legítima", estado(c, "/auth/me", v5) == 200)
    sql("UPDATE clubs SET password_reset_token=$2, password_reset_expires=now() at time zone 'utc' "
        "+ interval '1 hour' WHERE id=$1", club, suffix)
    r = c.post("/auth/reset-password", json={"token": suffix, "new_password": OTRA_CLAVE}, headers=h)
    check("dueño: restablecer la clave → 200", r.status_code == 200)
    check("dueño: las sesiones de antes del cambio → 401",
          [estado(c, "/auth/me", t) for t in (dueno, otra, v5)] == [401] * 3)
    nueva = entrar(c, correo, OTRA_CLAVE)
    check("dueño: entrar con la clave nueva → 200", estado(c, "/auth/me", nueva) == 200)
    sql("UPDATE audit_logs SET created_at = created_at - interval '3 days' "
        "WHERE club_id=$1 AND action='PASSWORD_RESET'", club)
    check("dueño: sesión sin marcas posterior al cambio → 200",
          estado(c, "/auth/me", anterior(nueva, 1 * DIA)) == 200)
    check("...y la anterior al cambio → 401", estado(c, "/auth/me", anterior(nueva, 5 * DIA)) == 401)
    check("el cambio del dueño no saca al personal", estado(c, "/auth/me", caja) == 200)
    r = c.patch(f"/users/{uid}", json={"role": "owner"}, headers=auth(nueva))
    assert r.status_code == 200, r.text
    sql("UPDATE users SET invitation_sent_at = now() at time zone 'utc' - interval '10 days' WHERE id=$1", uid)
    check("...ni a otro dueño del club con sesión anterior",
          estado(c, "/auth/me", anterior(caja, 5 * DIA)) == 200)

    # --- 5. Un token con marcas, pero sin la de su propia cuenta, no abre ---
    ajeno = {**claims(nueva), "marks": {"999999": "x"}}
    check("sin la marca de su cuenta → 401",
          estado(c, "/auth/me", jwt.encode(ajeno, SECRET_KEY, algorithm="HS256")) == 401)

print(f"\ne2e sesión tras cambio de clave: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
