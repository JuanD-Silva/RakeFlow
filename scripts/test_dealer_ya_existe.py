#!/usr/bin/env python3
"""Crear un dealer con el nombre de uno activo lo devuelve sin tocarlo Y LO AVISA (already_existed).

Antes la respuesta era idéntica a la de uno recién creado: la pantalla cerraba el formulario
y el club creía haber guardado unas tarifas que nunca se guardaron.
También fija lo que NO debe cambiar: el 201 (la mesa vuelve a crear en cada reintento y el
front anterior depende de él), el aislamiento entre clubes y el dealer inactivo o con otras
mayúsculas, que sigue creando uno nuevo.

LOCAL, no toca prod. Requisitos: Docker Postgres :5433 con el esquema al día.
Uso: python scripts/test_dealer_ya_existe.py
"""
import os
import pathlib
import subprocess
import sys
import time

import httpx

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8037
BASE = f"http://127.0.0.1:{PORT}"
DATABASE_URL = "postgresql://poker_admin:secure_password@localhost:5433/poker_treasury_db"
os.environ["DATABASE_URL"] = DATABASE_URL  # nunca la de un .env
os.environ.setdefault("SECRET_KEY", "solo-para-pruebas")

sys.path.insert(0, str(ROOT))
from app import auth_utils  # noqa: E402

SUF = os.urandom(4).hex()
ANA = f"Ana {SUF}"
GUARDADAS = {"hourly_rate_cop": 20000, "rake_pct": 5, "tournament_hourly_rate_cop": 15000}
ESCRITAS = {"hourly_rate_cop": 25000, "rake_pct": 10, "tournament_hourly_rate_cop": 30000}
fallas = 0


def check(cond, m):
    global fallas
    fallas += not cond
    print(f"  {'✓' if cond else '✗'} {m}")


def psql(sql):
    r = subprocess.run(["docker", "exec", "-i", "poker_db", "psql", "-U", "poker_admin", "-d", "poker_treasury_db",
                        "-tAc", sql], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def tarifas(d):
    return {k: d[k] for k in GUARDADAS}


def club(c, tag):
    email = f"yaexiste-{tag}-{SUF}@test.local"
    r = c.post("/auth/register", json={"name": f"Club {tag}", "email": email, "password": "Prueba12345", "accept_terms": True})
    assert r.status_code == 201, r.text
    cid = int(psql(f"SELECT id FROM clubs WHERE email='{email}'"))
    h = {rol: usuario(cid, tag, rol) for rol in ("owner", "manager", "cashier", "dealer", "player")}
    r = c.post("/payments/start-trial", headers=h["owner"], json={})
    assert r.status_code == 200, r.text
    return cid, h


def usuario(cid, tag, rol):
    email = f"yaexiste-{tag}-{rol}-{SUF}@test.local"
    uid = psql("INSERT INTO users (club_id, name, email, role, is_active, hashed_password) "
               f"VALUES ({cid}, '{rol}', '{email}', '{rol.upper()}', true, 'x') RETURNING id").splitlines()[0]
    token = auth_utils.create_access_token({"sub": email, "club_id": cid, "user_id": int(uid), "role": rol})
    return {"Authorization": f"Bearer {token}"}


def pruebas(c):
    c1, h1 = club(c, "a")
    _, h2 = club(c, "b")

    print("\n[1] Dealer nuevo")
    r = c.post("/dealers/", headers=h1["owner"], json={"name": ANA, **GUARDADAS})
    ana = r.json()
    check(r.status_code == 201 and tarifas(ana) == GUARDADAS, "se crea con lo escrito")
    check(ana.get("already_existed") is False, "already_existed = false")
    auditoria = f"SELECT count(*) FROM audit_logs WHERE club_id={c1} AND action LIKE 'DEALER_%'"
    antes = psql(auditoria)

    print("\n[2] El mismo nombre con otras tarifas")
    for rol in ("owner", "manager", "cashier"):
        r = c.post("/dealers/", headers=h1[rol], json={"name": f" {ANA} ", **ESCRITAS})
        d = r.json()
        check(r.status_code == 201 and d["id"] == ana["id"], f"{rol}: 201 con el mismo dealer")
        check(d.get("already_existed") is True, f"{rol}: already_existed = true")
        check(tarifas(d) == GUARDADAS, f"{rol}: responde las tarifas guardadas, no las escritas")
        check(set(ana) <= set(d), f"{rol}: no falta ningún campo de la respuesta")
    filas = [d for d in c.get("/dealers/?include_inactive=true", headers=h1["owner"]).json() if d["name"] == ANA]
    check(len(filas) == 1 and tarifas(filas[0]) == GUARDADAS, "sigue habiendo una sola Ana, con sus tarifas")
    check(psql(auditoria) == antes, "sin creación ni edición en la auditoría")
    for rol in ("dealer", "player"):
        r = c.post("/dealers/", headers=h1[rol], json={"name": ANA})
        check(r.status_code == 403, f"{rol}: 403")
    r = c.patch(f"/dealers/{ana['id']}", headers=h1["cashier"], json={"hourly_rate_cop": 1})
    check(r.status_code == 403, "el cajero sigue sin poder editar tarifas")

    print("\n[3] Mesa: el turno usa las tarifas guardadas del dealer que se avisó")
    mesa = psql(f"INSERT INTO sessions (club_id, name, start_time, status) VALUES ({c1}, 'Mesa {SUF}', now(), 'OPEN') RETURNING id").splitlines()[0]
    r = c.post(f"/sessions/{mesa}/dealer-shifts/start", headers=h1["cashier"], json={"dealer_id": ana["id"]})
    check(r.status_code == 200, "el turno inicia")
    fila = psql(f"SELECT hourly_rate_cop, rake_pct FROM dealer_shifts WHERE session_id={mesa}")
    check([float(x) for x in fila.split("|")] == [20000, 5], f"turno con $20.000/h y 5% (dio {fila})")

    print("\n[4] Lo que sigue creando un dealer nuevo")
    r = c.post("/dealers/", headers=h2["owner"], json={"name": ANA, **ESCRITAS})
    d = r.json()
    check(r.status_code == 201 and d["id"] != ana["id"] and d.get("already_existed") is False
          and tarifas(d) == ESCRITAS, "otro club: crea la suya y no se entera de la ajena")
    r = c.post("/dealers/", headers=h1["owner"], json={"name": ANA.lower(), **ESCRITAS})
    check(r.json()["id"] != ana["id"] and r.json().get("already_existed") is False, "otras mayúsculas: crea uno nuevo")
    psql(f"UPDATE dealers SET is_active=false WHERE id={ana['id']}")
    r = c.post("/dealers/", headers=h1["owner"], json={"name": ANA, **ESCRITAS})
    d = r.json()
    check(d["id"] != ana["id"] and d.get("already_existed") is False and tarifas(d) == ESCRITAS,
          "si la existente está inactiva: crea una nueva con lo escrito")


def main():
    proc = subprocess.Popen([str(ROOT / "venv/bin/uvicorn"), "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
                            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        with httpx.Client(base_url=BASE, timeout=30) as c:
            for _ in range(50):
                try:
                    c.get("/")
                    break
                except httpx.TransportError:
                    time.sleep(0.5)
            else:
                sys.exit("el backend no levantó")
            pruebas(c)
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    print(f"\n{f'FALLA: {fallas}' if fallas else 'TODO OK'}")
    sys.exit(1 if fallas else 0)


if __name__ == "__main__":
    main()
