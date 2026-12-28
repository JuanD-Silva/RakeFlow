#!/usr/bin/env python3
"""E2E del reparto por porcentaje a socios. LOCAL, con datos inventados; no toca prod.

Los porcentajes conviven en dos formatos en distribution_rules.value:
  - 0-100: lo que guardan el asistente inicial y la pantalla de reglas.
  - fracción 0-1: la regla que creaba el registro (1.00 = 100 %) y seed_rules.py.
Un socio con 1 % o menos se confundía con una fracción y se llevaba todo.

Cada caso cierra una mesa y exige que el cierre Y el reparto semanal den lo mismo.

Requisitos: DATABASE_URL apuntando a una base local y SECRET_KEY.
Uso: python scripts/test_reparto_socios.py
"""
import asyncio
import os
import pathlib
import subprocess
import sys
import time
from urllib.parse import urlsplit

import asyncpg
import httpx
from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8017
BASE = f"http://127.0.0.1:{PORT}"
EMAIL = "reparto-socios@rakeflow.local"
PW = "TestPass1234"
RAKE = 1_000_000

load_dotenv(ROOT / ".env")
DB_URL = os.environ["DATABASE_URL"].replace("+asyncpg", "").replace("postgres://", "postgresql://")
if urlsplit(DB_URL).hostname not in ("localhost", "127.0.0.1"):
    sys.exit("Este script solo corre contra una base local.")

sys.path.insert(0, str(ROOT))
from app import auth_utils  # noqa: E402

_ok = 0
_fallas = []


def check(cond, m):
    global _ok
    if cond:
        _ok += 1
        print(f"  \033[92m✓\033[0m {m}")
    else:
        _fallas.append(m)
        print(f"  \033[91m✗ {m}\033[0m")


def sql(q, *args):
    async def run():
        con = await asyncpg.connect(DB_URL)
        try:
            return await con.fetch(q, *args)
        finally:
            await con.close()
    return asyncio.run(run())


def limpiar_mesas(club):
    sql("DELETE FROM financial_distributions WHERE session_id IN (SELECT id FROM sessions WHERE club_id=$1)", club)
    sql("DELETE FROM sessions WHERE club_id=$1", club)


def pct(nombre, valor, prioridad=2):
    return {"name": nombre, "rule_type": "PERCENTAGE", "value": valor, "priority": prioridad}


def caso(c, club, titulo, esperado, reglas=None, setup=None, meta=0):
    """esperado: {nombre: monto} para el cierre y para el reparto semanal."""
    print(f"\n\033[1m{titulo}\033[0m")
    limpiar_mesas(club)
    if reglas is not None:
        r = c.post("/config/distribution", json=reglas)
        assert r.status_code == 200, r.text
    if setup is not None:
        r = c.post("/config/initial-setup", json={
            "monthly_goal": meta,
            "partners": [{"name": n, "percentage": p} for n, p in setup]})
        assert r.status_code == 200, r.text

    r = c.post("/sessions/", json={"name": "Mesa reparto"})
    assert r.status_code in (200, 201), r.text
    r = c.post(f"/sessions/{r.json()['id']}/close", json={"declared_rake_cash": RAKE, "force_close": True})
    assert r.status_code == 200, r.text
    lineas = [(d["name"], d["amount"]) for d in r.json()["distributions"]]
    cierre = {n: round(m, 2) for n, m in lineas if m >= 0.01}
    check(cierre == esperado, f"cierre de mesa: {cierre} (esperado {esperado})")
    check(abs(sum(m for _, m in lineas) - RAKE) < 0.01, "el cierre reparte exactamente el rake")

    r = c.get("/stats/weekly-distribution", params={"start_date": "2020-01-01", "end_date": "2099-12-31"})
    assert r.status_code == 200 and "distribution" in r.json(), r.text
    dist = r.json()["distribution"]
    semanal = {d["name"]: d["total"] for d in dist}
    # El reporte trunca a pesos: se tolera 1 peso.
    check(semanal.keys() == esperado.keys() and all(abs(semanal[n] - m) <= 1 for n, m in esperado.items()),
          f"reparto semanal: {semanal}")
    suma = sum(d["percent"] for d in dist if d["type"] == "PARTNER")
    check(abs(suma - 100) < 0.01, f"los % mostrados en el reparto semanal suman 100 (dio {suma})")


def main():
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        for _ in range(40):
            time.sleep(0.5)
            try:
                if httpx.get(f"{BASE}/", timeout=3).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
        else:
            sys.exit("el backend no levantó")

        r = httpx.post(f"{BASE}/auth/register", timeout=30, json={
            "name": "Club Reparto", "email": EMAIL, "password": PW, "accept_terms": True})
        if r.status_code not in (201, 400):
            sys.exit(f"register {r.status_code}: {r.text}")
        club = sql("SELECT id FROM clubs WHERE email=$1", EMAIL)[0]["id"]
        uid = sql("SELECT id FROM users WHERE club_id=$1 AND role='OWNER' ORDER BY id LIMIT 1", club)[0]["id"]
        token = auth_utils.create_access_token({"sub": f"u{uid}", "club_id": club, "user_id": uid, "role": "owner"})

        with httpx.Client(base_url=BASE, timeout=30, headers={"Authorization": f"Bearer {token}"}) as c:
            if r.status_code == 201:
                print("\n\033[1mClub recién registrado\033[0m")
                v = [x["value"] for x in c.get("/config/distribution").json() if x["rule_type"] == "PERCENTAGE"]
                check(v == [100.0], f"la regla inicial se guarda como 100, no como 1 (dio {v})")

            # --- Formato 0-100 ---
            caso(c, club, "1 % primero y 99 % después",
                 {"Socio: Ana": 10_000, "Socio: Beto": 990_000}, setup=[("Ana", 1), ("Beto", 99)])
            caso(c, club, "99 % primero y 1 % después",
                 {"Socio: Beto": 990_000, "Socio: Ana": 10_000}, setup=[("Beto", 99), ("Ana", 1)])
            caso(c, club, "0,5 % y 99,5 %",
                 {"Socio: Ana": 5_000, "Socio: Beto": 995_000}, setup=[("Ana", 0.5), ("Beto", 99.5)])
            caso(c, club, "Varios socios pequeños: 1 % + 1 % + 0,5 % + 97,5 %",
                 {"Socio: Ana": 10_000, "Socio: Beto": 10_000, "Socio: Caro": 5_000, "Socio: Dani": 975_000},
                 setup=[("Ana", 1), ("Beto", 1), ("Caro", 0.5), ("Dani", 97.5)])
            caso(c, club, "Un solo socio con 100 %",
                 {"Socio: Ana": 1_000_000}, setup=[("Ana", 100)])
            caso(c, club, "33,33 % + 33,33 % + 33,34 %",
                 {"Socio: Ana": 333_300, "Socio: Beto": 333_300, "Socio: Caro": 333_400},
                 setup=[("Ana", 33.33), ("Beto", 33.33), ("Caro", 33.34)])
            caso(c, club, "Meta de 200.000 y luego 1 % + 99 % del resto",
                 {"Meta Mensual (Fijos)": 200_000, "Socio: Ana": 8_000, "Socio: Beto": 792_000},
                 setup=[("Ana", 1), ("Beto", 99)], meta=200_000)

            # --- Formato antiguo (fracción): no puede cambiar de significado ---
            caso(c, club, "Antiguo: una sola regla 1.00 = 100 %",
                 {"Utilidad Socios": 1_000_000}, reglas=[pct("Utilidad Socios", 1.0)])
            caso(c, club, "Antiguo: cuatro reglas de 0.25",
                 {n: 250_000 for n in "ABCD"}, reglas=[pct(n, 0.25) for n in "ABCD"])
            caso(c, club, "Antiguo: 0.01 + 0.99",
                 {"A": 10_000, "B": 990_000}, reglas=[pct("A", 0.01), pct("B", 0.99)])

        limpiar_mesas(club)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    if _fallas:
        print(f"\n\033[91m✗ {len(_fallas)} de {_ok + len(_fallas)} chequeos fallaron\033[0m")
        sys.exit(1)
    print(f"\n\033[92m✓ TODO OK — {_ok} chequeos pasaron\033[0m")


if __name__ == "__main__":
    main()
