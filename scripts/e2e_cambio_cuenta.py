"""e2e del cambio entre cuentas: solo ofrece y abre cuentas que siguen vigentes
(activas y con la misma clave con la que se abrió la sesión), y no cierra las
sesiones que ya estaban abiertas.
Requiere uvicorn en :8010 y su misma SECRET_KEY.
Correr: venv/bin/python scripts/e2e_cambio_cuenta.py"""
import os
import sys
from datetime import datetime, timedelta

import httpx
from jose import jwt

BASE = "http://127.0.0.1:8010"
SECRET_KEY = os.environ["SECRET_KEY"]
suffix = os.urandom(4).hex()
_n = int.from_bytes(os.urandom(4), "big") % 10**8
PHONE = f"34{_n:08d}"                  # la persona con tres cuentas
PHONE2 = f"34{(_n + 1) % 10**8:08d}"   # otra persona
CLAVE, OTRA_CLAVE = "Primera12345", "Segunda12345"

passed = failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print(f"  FAIL: {name}")


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def claims(token):
    return jwt.decode(token, SECRET_KEY, algorithms=["HS256"])


def nuevo_club(c, tag):
    email = f"cambio_{tag}_{suffix}@test.local"
    r = c.post("/auth/register", json={"name": f"Club {tag}", "email": email,
                                       "password": "Staff12345", "accept_terms": True})
    assert r.status_code == 201, r.text
    r = c.post("/auth/login", data={"username": email, "password": "Staff12345"})
    return auth(r.json()["access_token"])


def activar(c, tipo, phone, code, clave):
    r = c.post(f"/{tipo}/activate", json={"phone": phone, "code": code, "password": clave})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def alta(c, h, tipo, phone, clave, nombre):
    """Crea la ficha, la invita y la activa. tipo: players | dealers."""
    ficha = c.post(f"/{tipo}/", json={"name": nombre, "phone": phone, "club_id": 1}, headers=h).json()
    r = c.post(f"/{tipo}/{ficha['id']}/invite", json={"phone": phone}, headers=h)
    assert r.status_code == 201, r.text
    return ficha["id"], activar(c, tipo, phone, r.json()["code"], clave)


def resetear(c, h, tipo, ficha_id, phone):
    r = c.post(f"/{tipo}/{ficha_id}/reset-access", json={"phone": phone}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["code"]


def cambiar(c, token, user_id):
    return c.post("/auth/switch-account", json={"user_id": user_id}, headers=auth(token))


def listadas(c, token):
    r = c.get("/auth/my-accounts", headers=auth(token))
    return {a["user_id"] for a in r.json()["accounts"]} if r.status_code == 200 else None


def entrar(c, phone, clave):
    return c.post("/auth/login", data={"username": phone, "password": clave}).json()


with httpx.Client(base_url=BASE, timeout=30, trust_env=False) as c:
    hA, hB = nuevo_club(c, "a"), nuevo_club(c, "b")
    _, t = alta(c, hA, "players", PHONE, CLAVE, "Persona")
    uA = claims(t)["user_id"]
    dealer_id, t = alta(c, hA, "dealers", PHONE, CLAVE, "Persona")
    uD = claims(t)["user_id"]
    jugador_b, tB = alta(c, hB, "players", PHONE, CLAVE, "Persona")
    uB = claims(tB)["user_id"]

    # --- 1. Lo legítimo sigue igual ---
    d = entrar(c, PHONE, CLAVE)
    r = c.post("/auth/select-account", json={"select_token": d["select_token"], "user_id": uA})
    check("elegir cuenta al entrar → 200", r.status_code == 200)
    tA = r.json()["access_token"]
    check("lista las 3 cuentas", listadas(c, tA) == {uA, uD, uB})
    check("cambiar a dealer → 200", cambiar(c, tA, uD).status_code == 200)
    r = cambiar(c, tA, uB)
    check("cambiar al otro club → 200", r.status_code == 200)
    check("...y volver → 200", cambiar(c, r.json()["access_token"], uA).status_code == 200)
    check("recién activada la cuenta también cambia → 200", cambiar(c, tB, uA).status_code == 200)
    check("cuenta fuera de la sesión → 403", cambiar(c, tA, 999999).status_code == 403)

    # --- 2. La cuenta B se resetea y queda con otro número y otra clave ---
    d_previo = entrar(c, PHONE, CLAVE)   # selección a medias, de antes del cambio
    code = resetear(c, hB, "players", jugador_b, PHONE2)
    check("cuenta sin clave (pendiente): no se abre", cambiar(c, tA, uB).status_code == 401)
    activar(c, "players", PHONE2, code, OTRA_CLAVE)
    check("cuenta que cambió: no se abre", cambiar(c, tA, uB).status_code == 401)
    check("...ni se lista", listadas(c, tA) == {uA, uD})
    r = c.post("/auth/select-account", json={"select_token": d_previo["select_token"], "user_id": uB})
    check("...ni con una selección a medias", r.status_code == 401)
    check("una sesión no se renueva si su cuenta cambió", cambiar(c, tB, uB).status_code == 401)

    r = cambiar(c, tA, uD)
    check("las que no cambiaron siguen abriendo → 200", r.status_code == 200)
    tD = r.json()["access_token"]
    check("el token nuevo no arrastra la que cambió", uB not in claims(tD)["uids"])
    check("...ni la abre", cambiar(c, tD, uB).status_code in (401, 403))

    # --- 3. Misma clave escrita otra vez: también pide entrar de nuevo ---
    code = resetear(c, hA, "dealers", dealer_id, PHONE)
    activar(c, "dealers", PHONE, code, CLAVE)
    check("clave reescrita: no se abre con la sesión anterior", cambiar(c, tA, uD).status_code == 401)
    d = entrar(c, PHONE, CLAVE)
    check("al entrar de nuevo vuelven a salir juntas",
          {a["user_id"] for a in d.get("accounts", [])} == {uA, uD})
    r = c.post("/auth/select-account", json={"select_token": d["select_token"], "user_id": uA})
    tA2 = r.json()["access_token"]
    check("...y se puede cambiar → 200", cambiar(c, tA2, uD).status_code == 200)

    # --- 4. Cuenta desactivada ---
    c.delete(f"/dealers/{dealer_id}", headers=hA)
    check("desactivada: no se abre", cambiar(c, tA2, uD).status_code == 401)
    check("...ni se lista", listadas(c, tA2) == {uA})

    # --- 5. Sesiones anteriores a este control (token sin `marks`) ---
    viejo = {k: v for k, v in claims(tA2).items() if k != "marks"}
    viejo.update(uids=[uA, uB], exp=datetime.utcnow() + timedelta(days=30))  # recién emitida
    t_viejo = jwt.encode(viejo, SECRET_KEY, algorithm="HS256")
    check("la sesión anterior sigue abierta",
          c.get("/player/my-profile", headers=auth(t_viejo)).status_code == 200)
    check("...solo ve su propia cuenta", listadas(c, t_viejo) == {uA})
    check("...y para cambiar debe entrar de nuevo", cambiar(c, t_viejo, uB).status_code == 401)
    check("...tampoco se renueva sola", cambiar(c, t_viejo, uA).status_code == 401)

print(f"\ne2e cambio de cuenta: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
