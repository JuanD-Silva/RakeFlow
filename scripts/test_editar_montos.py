#!/usr/bin/env python3
"""E2E de EDITAR el monto de un movimiento. LOCAL, con datos inventados; no toca prod.

La edición guardaba cualquier número: un monto negativo invertía el movimiento y
subir un pago de jackpot no revisaba el saldo. Valida que:
  1. Ningún tipo de movimiento acepta negativos, NaN, infinito ni más de 2 decimales.
  2. Un rechazo no cambia monto, método, saldo ni auditoría, y trae un texto legible.
  3. Un pago de jackpot sube solo hasta donde alcanza el saldo; bajarlo siempre se puede.
  4. Ediciones simultáneas del jackpot tampoco superan el saldo.
  5. Lo que ya funcionaba sigue igual: 0, método, roles, otro club y mesa cerrada.

Requisitos: DATABASE_URL apuntando a una base local y SECRET_KEY.
Uso: python scripts/test_editar_montos.py
"""
import asyncio
import os
import pathlib
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

import asyncpg
import httpx
from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8029
BASE = f"http://127.0.0.1:{PORT}"

load_dotenv(ROOT / ".env")
DB_URL = os.environ["DATABASE_URL"].replace("+asyncpg", "").replace("postgres://", "postgresql://")
_url = urlsplit(DB_URL)
# Sin parámetros: ?host= podría desviar la conexión a otro servidor.
if _url.hostname not in ("localhost", "127.0.0.1") or _url.query:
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


def titulo(t):
    print(f"\n\033[1m{t}\033[0m")


class Club:
    """Un club inventado con su dueño, un jugador y una mesa abierta."""

    @classmethod
    async def crear(cls, con, nombre):
        self = cls()
        self.con = con
        nombre = f"{nombre} {os.urandom(4).hex()}"
        email = f"editar-{nombre.lower().replace(' ', '-')}@rakeflow.local"
        async with httpx.AsyncClient(base_url=BASE, timeout=30) as c:
            r = await c.post("/auth/register", json={
                "name": f"Club {nombre}", "email": email, "password": "TestPass1234", "accept_terms": True})
        assert r.status_code == 201, r.text
        self.id = await con.fetchval("SELECT id FROM clubs WHERE email=$1", email)
        self.uid = await con.fetchval("SELECT id FROM users WHERE club_id=$1", self.id)
        token = auth_utils.create_access_token(
            {"sub": f"u{self.uid}", "club_id": self.id, "user_id": self.uid, "role": "owner"})
        self.api = httpx.AsyncClient(base_url=BASE, timeout=30, headers={"Authorization": f"Bearer {token}"})
        self.jugador = (await self.api.post("/players/", json={"name": f"Jugador {nombre}"})).json()["id"]
        self.mesa = await self.abrir()
        return self

    async def abrir(self):
        r = await self.api.post("/sessions/", json={"name": "Mesa editar"})
        assert r.status_code in (200, 201), r.text
        return r.json()["id"]

    async def crear_tx(self, ruta, monto, **extra):
        r = await self.api.post(f"/transactions/{ruta}", json={
            "player_id": self.jugador, "amount": monto, "session_id": self.mesa, **extra})
        assert r.status_code == 200, f"{ruta}: {r.text}"
        return r.json()["id"]

    async def editar(self, tx, monto, metodo=None):
        """monto como texto se envía tal cual: NaN e Infinity no caben en un JSON normal."""
        cuerpo = '{"amount": %s%s}' % (monto, f', "method": "{metodo}"' if metodo else "")
        return await self.api.put(f"/transactions/{tx}", content=cuerpo,
                                  headers={"Content-Type": "application/json"})

    async def saldo(self):
        return (await self.api.get("/stats/jackpot-global")).json()["total_jackpot"]

    async def poner_saldo(self, monto):
        dif = monto - await self.saldo()
        if dif:
            r = await self.api.post("/stats/jackpot-adjust", json={"amount": dif, "reason": "prueba"})
            assert r.status_code == 200, r.text
        assert await self.saldo() == monto

    async def foto(self, tx):
        """(monto, método, ediciones auditadas) de un movimiento."""
        f = await self.con.fetchrow("SELECT amount, method FROM transactions WHERE id=$1", tx)
        n = await self.con.fetchval("SELECT count(*) FROM audit_logs WHERE club_id=$1 "
                                    "AND action='TRANSACTION_UPDATE' AND entity_id=$2", self.id, tx)
        return f["amount"], f["method"], n


async def rechaza(club, tx, monto, texto, nombre, metodo=None):
    antes, saldo = await club.foto(tx), await club.saldo()
    r = await club.editar(tx, monto, metodo)
    try:
        detalle = r.json().get("detail")
    except ValueError:
        detalle = r.text
    check(r.status_code == 400 and detalle == texto, f"{nombre} a {monto}: {r.status_code} {detalle}")
    igual = await club.foto(tx) == antes and await club.saldo() == saldo
    check(igual, f"{nombre} a {monto}: no cambia nada")
    if not igual:  # para que una falla no arrastre a los chequeos siguientes
        await club.con.execute("UPDATE transactions SET amount=$2, method=$3 WHERE id=$1", tx, antes[0], antes[1])


async def esperando(con, n):
    """Espera a que haya n conexiones detenidas por un bloqueo (o sigue a los 3 s)."""
    for _ in range(100):
        if await con.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                              "AND wait_event_type='Lock'") >= n:
            return
        await asyncio.sleep(0.03)
    raise AssertionError(f"no se detuvieron {n} operaciones: la prueba no logró la simultaneidad")


async def a_la_vez(con, *peticiones):
    """Retiene las escrituras hasta que todas las ediciones están adentro (las lecturas
    siguen) y las suelta juntas. Lanzadas de a una: el turno se toma en ese orden."""
    freno = await asyncpg.connect(DB_URL)
    try:
        tx = freno.transaction()
        await tx.start()
        await freno.execute("LOCK TABLE transactions IN EXCLUSIVE MODE")
        tareas = []
        try:
            for p in peticiones:
                tareas.append(asyncio.create_task(p))
                await esperando(con, len(tareas))
        finally:
            await tx.rollback()
        return await asyncio.gather(*tareas)
    finally:
        await freno.close()


NEGATIVO = "El monto no puede ser negativo. Si el movimiento sobra, elimínalo."
INVALIDO = "Escribe un monto válido."
DECIMALES = "El monto admite máximo 2 decimales."
SIN_SALDO = "Fondos insuficientes en el Jackpot. Puedes dejar este pago igual o bajarlo, pero no subirlo."


def tope(texto):
    return f"Fondos insuficientes en el Jackpot. Este pago puede subir máximo hasta ${texto}."


async def pruebas(con):
    a = await Club.crear(con, "Uno")
    b = await Club.crear(con, "Dos")
    await a.poner_saldo(1_000_000)
    await b.poner_saldo(5_000_000)

    titulo("Montos negativos, en cada tipo de movimiento")
    ids = {}
    for ruta in ("buyin", "cashout", "spend", "tip", "bonus", "jackpot-payout"):
        ids[ruta] = await a.crear_tx(ruta, 50_000)
        await rechaza(a, ids[ruta], -5000, NEGATIVO, ruta)
    compra = ids["buyin"]

    titulo("Números que no son un monto")
    for monto in ("NaN", "Infinity", "-Infinity", "1e400"):
        await rechaza(a, compra, monto, INVALIDO, "compra")
    await rechaza(a, ids["jackpot-payout"], "NaN", INVALIDO, "jackpot")
    await rechaza(a, compra, "10000.555", DECIMALES, "compra")

    titulo("Lo que ya funcionaba")
    r = await a.editar(compra, "10000.50")
    check(r.status_code == 200 and (await a.foto(compra))[0] == 10000.5, "acepta 2 decimales")
    r = await a.editar(compra, 80_000)
    meta = await con.fetchval("SELECT (meta->>'old_amount') || '>' || (meta->>'new_amount') FROM audit_logs "
                              "WHERE entity_id=$1 AND action='TRANSACTION_UPDATE' ORDER BY id DESC LIMIT 1", compra)
    check(r.status_code == 200 and meta == "10000.5>80000.0", f"una corrección normal queda auditada: {meta}")
    r = await a.editar(compra, 0)
    check(r.status_code == 200 and (await a.foto(compra))[0] == 0, "se puede dejar en 0, como hoy")
    digital = await a.crear_tx("buyin", 50_000, method="DIGITAL")
    r = await a.editar(digital, 60_000)
    check(r.status_code == 200 and (await a.foto(digital))[:2] == (60_000, "DIGITAL"), "sin método, conserva DIGITAL")
    await rechaza(a, digital, 70_000, "Método inválido: usa CASH o DIGITAL.", "compra con método raro", "CHEQUE")
    await con.execute("UPDATE transactions SET amount=-5000 WHERE id=$1", digital)
    await rechaza(a, digital, -5000, NEGATIVO, "un negativo viejo", "CASH")
    r = await a.editar(digital, 5000)
    check(r.status_code == 200, "un negativo viejo se puede corregir")

    titulo("Subir un pago de jackpot: saldo $200.000, pago de $100.000")
    pago = await a.crear_tx("jackpot-payout", 100_000)
    await a.poner_saldo(200_000)
    await rechaza(a, pago, 300_001, tope("300,000"), "jackpot")
    r = await a.editar(pago, 300_000)
    check(r.status_code == 200 and await a.saldo() == 0, f"sube justo hasta agotar el saldo: {await a.saldo()}")
    await rechaza(a, pago, 300_001, SIN_SALDO, "jackpot con saldo 0")
    r = await a.editar(pago, 100_000)
    check(r.status_code == 200 and await a.saldo() == 200_000, "bajarlo devuelve la diferencia")

    titulo("Con centavos: saldo $929.843, pago de $354.087,10")
    await a.poner_saldo(1_000_000)
    await a.editar(pago, 354_087.10)
    await a.poner_saldo(929_843)
    await rechaza(a, pago, 1_283_931, tope("1,283,930"), "jackpot")
    r = await a.editar(pago, 1_283_930.10)
    check(r.status_code == 200, f"sube hasta el máximo exacto: {r.status_code}")
    await a.editar(pago, 100_000)

    titulo("Con el saldo en negativo (-$50.000)")
    await a.poner_saldo(-50_000)
    await rechaza(a, pago, 100_001, SIN_SALDO, "jackpot")
    r = await a.editar(pago, 100_000, "DIGITAL")
    check(r.status_code == 200 and (await a.foto(pago))[:2] == (100_000, "DIGITAL"), "se puede cambiar solo el método")
    r = await a.editar(pago, 80_000)
    check(r.status_code == 200 and await a.saldo() == -30_000, f"se puede bajar: {await a.saldo()}")
    r = await a.editar(compra, 900_000)
    check(r.status_code == 200, "los demás movimientos no miran el saldo del jackpot")

    titulo("Dos pagos suben a la vez: saldo $100.000 y cada uno pide $100.000 más")
    otro = await a.crear_tx("buyin", 1)  # se siembra como pago para no depender del saldo
    await con.execute("UPDATE transactions SET type='JACKPOT_PAYOUT', amount=100000 WHERE id=$1", otro)
    await a.editar(pago, 0)
    await a.poner_saldo(200_000)
    await a.editar(pago, 100_000)
    rs = await a_la_vez(con, a.editar(pago, 200_000), a.editar(otro, 200_000))
    check(sorted(r.status_code for r in rs) == [200, 400], f"uno pasa y el otro no: {[r.status_code for r in rs]}")
    check(await a.saldo() == 0, f"saldo final {await a.saldo()} (esperado 0)")

    titulo("El mismo pago baja y sube a la vez")
    # Quien espera debe comparar contra el monto vigente al recibir turno.
    await a.editar(otro, 100_000)
    await a.editar(pago, 100_000)
    await a.poner_saldo(200_000)
    rs = await a_la_vez(con, a.editar(pago, 50_000), a.editar(pago, 320_000))
    check([r.status_code for r in rs] == [200, 400], f"baja y la subida se rechaza: {[r.status_code for r in rs]}")
    check(await a.saldo() == 250_000, f"saldo final {await a.saldo()} (esperado 250000)")

    titulo("La espera tiene tope y no frena otros movimientos")
    freno = await asyncpg.connect(DB_URL)
    try:
        tx = freno.transaction()
        await tx.start()
        await freno.execute("UPDATE clubs SET jackpot_adjustment = jackpot_adjustment WHERE id=$1", a.id)
        antes, inicio = await a.foto(pago), time.monotonic()
        tarea = asyncio.create_task(a.editar(pago, 60_000))
        await esperando(con, 1)
        r = await a.editar(compra, 70_000)
        check(r.status_code == 200 and time.monotonic() - inicio < 3, "editar una compra no espera")
        r = await tarea
        check(r.status_code == 409 and "intenta de nuevo" in r.text, f"se rinde con un aviso: {r.status_code}")
        await tx.rollback()
        check(await a.foto(pago) == antes, "y no cambia nada")

        # La mesa se cierra o el pago se borra mientras espera.
        for sql, codigo, nombre in (
            ("UPDATE sessions SET status='CLOSED' WHERE id=(SELECT session_id FROM transactions WHERE id=$1)", 400,
             "si la mesa se cerró durante la espera, no edita"),
            ("DELETE FROM transactions WHERE id=$1", 404, "si el pago se borró durante la espera, responde 404")):
            tx = freno.transaction()
            await tx.start()
            await freno.execute("UPDATE clubs SET jackpot_adjustment = jackpot_adjustment WHERE id=$1", a.id)
            tarea = asyncio.create_task(a.editar(otro, 90_000))
            await esperando(con, 1)
            await freno.execute(sql, otro)
            await tx.commit()
            r = await tarea
            check(r.status_code == codigo, f"{nombre}: {r.status_code}")
            await con.execute("UPDATE sessions SET status='OPEN' WHERE id=$1", a.mesa)
    finally:
        await freno.close()

    titulo("Roles, otro club y mesa cerrada")
    r = await b.editar(pago, 1000)
    inexistente = await b.editar(2_000_000_000, 1000)
    check(r.status_code == 404 and r.text == inexistente.text, f"movimiento de otro club: igual que uno que no existe ({r.status_code})")
    for rol, codigo in (("MANAGER", 200), ("CASHIER", 403), ("OWNER", 200)):
        await con.execute("UPDATE users SET role=$2::text::userrole WHERE id=$1", a.uid, rol)
        r = await a.editar(pago, 40_000)
        check(r.status_code == codigo, f"{rol}: {r.status_code}")
    r = await a.api.post(f"/sessions/{a.mesa}/close", json={
        "declared_rake_cash": 0, "declared_jackpot_cash": 0, "force_close": True})
    assert r.status_code == 200, r.text
    r = await a.editar(pago, 30_000)
    check(r.status_code == 400, f"mesa cerrada: {r.status_code}")

    await a.api.aclose()
    await b.api.aclose()


async def correr():
    con = await asyncpg.connect(DB_URL)
    try:
        await pruebas(con)
    finally:
        await con.close()


def main():
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", PORT)) == 0:
            sys.exit(f"El puerto {PORT} ya está en uso: no se prueba contra un backend ajeno.")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env={**os.environ, "RESEND_API_KEY": ""},  # sin correos reales
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        for _ in range(80):
            time.sleep(0.25)
            try:
                if httpx.get(f"{BASE}/", timeout=3).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
        else:
            sys.exit("el backend no levantó")
        asyncio.run(correr())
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
