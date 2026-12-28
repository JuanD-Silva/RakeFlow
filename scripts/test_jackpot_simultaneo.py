#!/usr/bin/env python3
"""E2E de pagos de jackpot SIMULTÁNEOS. LOCAL, con datos inventados; no toca prod.

Dos cajeros que pagaban a la vez veían el mismo saldo y pasaban los dos: el club
entregaba plata que el jackpot no tenía. Valida que:
  1. Los pagos simultáneos nunca superan el saldo (misma mesa, dos mesas, diez a la vez).
  2. El rechazado ve el saldo ya descontado y no deja transacción ni auditoría.
  3. Esperar turno no frena los buy-ins ni a otros clubes, y tiene un tope (409).
  4. Un retiro manual confirmado durante la espera se tiene en cuenta.
  5. Pagar y cerrar la mesa a la vez no produce bloqueos cruzados.

Para que la coincidencia no dependa de la suerte, el script bloquea por un momento
las escrituras en `transactions` (las lecturas siguen) hasta que todos los pagos
están adentro, y los suelta juntos.

Requisitos: DATABASE_URL apuntando a una base local y SECRET_KEY.
Uso: python scripts/test_jackpot_simultaneo.py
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
PORT = 8028
BASE = f"http://127.0.0.1:{PORT}"
PW = "TestPass1234"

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
        email = f"jackpot-{nombre.lower()}@rakeflow.local"
        async with httpx.AsyncClient(base_url=BASE, timeout=30) as c:
            r = await c.post("/auth/register", json={
                "name": f"Club {nombre}", "email": email, "password": PW, "accept_terms": True})
        if r.status_code not in (201, 400):  # 400 = ya existe de una corrida anterior
            sys.exit(f"register {r.status_code}: {r.text}")
        self.id = await con.fetchval("SELECT id FROM clubs WHERE email=$1", email)
        uid = await con.fetchval("SELECT id FROM users WHERE club_id=$1 AND role='OWNER' ORDER BY id LIMIT 1", self.id)
        token = auth_utils.create_access_token(
            {"sub": f"u{uid}", "club_id": self.id, "user_id": uid, "role": "owner"})
        self.api = httpx.AsyncClient(base_url=BASE, timeout=30, headers={"Authorization": f"Bearer {token}"},
                                     limits=httpx.Limits(max_connections=20))
        r = await self.api.post("/players/", json={"name": f"Jugador {nombre}"})
        assert r.status_code in (200, 201), r.text
        self.jugador = r.json()["id"]
        self.mesa = await self.abrir()
        return self

    async def abrir(self):
        r = await self.api.post("/sessions/", json={"name": "Mesa jackpot"})
        assert r.status_code in (200, 201), r.text
        return r.json()["id"]

    async def saldo(self):
        return (await self.api.get("/stats/jackpot-global")).json()["total_jackpot"]

    async def poner_saldo(self, monto):
        dif = monto - await self.saldo()
        if dif:
            r = await self.api.post("/stats/jackpot-adjust", json={"amount": dif, "reason": "prueba"})
            assert r.status_code == 200, r.text
        assert await self.saldo() == monto

    async def pagar(self, monto, mesa=None, jugador=None):
        return await self.api.post("/transactions/jackpot-payout", json={
            "player_id": jugador or self.jugador, "amount": monto, "session_id": mesa or self.mesa})

    async def registros(self):
        """(pagos, auditorías de pagos) del club."""
        return (
            await self.con.fetchval("SELECT count(*) FROM transactions t JOIN sessions s ON s.id=t.session_id "
                                    "WHERE s.club_id=$1 AND t.type='JACKPOT_PAYOUT'", self.id),
            await self.con.fetchval("SELECT count(*) FROM audit_logs WHERE club_id=$1 "
                                    "AND meta->>'type'='JACKPOT_PAYOUT'", self.id))


async def esperando(con, n):
    """Espera a que haya n conexiones del backend detenidas por un bloqueo."""
    for _ in range(100):
        if await con.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                              "AND wait_event_type='Lock'") >= n:
            return
        await asyncio.sleep(0.03)
    raise AssertionError(f"no se detuvieron {n} operaciones: la prueba no logró la simultaneidad")


async def a_la_vez(con, *peticiones):
    """Lanza los pagos y no deja escribir a ninguno hasta que todos están adentro."""
    freno = await asyncpg.connect(DB_URL)
    try:
        tx = freno.transaction()
        await tx.start()
        await freno.execute("LOCK TABLE transactions IN EXCLUSIVE MODE")
        tareas = [asyncio.create_task(p) for p in peticiones]
        try:
            await esperando(con, len(tareas))
        finally:
            await tx.rollback()
        return await asyncio.gather(*tareas)
    finally:
        await freno.close()


def codigos(rs):
    return sorted(r.status_code for r in rs)


async def pruebas(con):
    a = await Club.crear(con, "Uno")
    b = await Club.crear(con, "Dos")

    titulo("Dos pagos de $400.000 a la vez con $500.000")
    # El saldo entra como en la vida real: declarado en un cierre de caja.
    mesa = await a.abrir()
    r = await a.api.post(f"/sessions/{mesa}/close", json={
        "declared_rake_cash": 0, "declared_jackpot_cash": 500_000, "force_close": True})
    assert r.status_code == 200, r.text
    await a.poner_saldo(500_000)
    pagos, audit = await a.registros()
    rs = await a_la_vez(con, a.pagar(400_000), a.pagar(400_000))
    check(codigos(rs) == [200, 400], f"uno pasa y el otro no: {codigos(rs)}")
    check(await a.saldo() == 100_000, f"saldo final {await a.saldo()} (esperado 100000)")
    check(await a.registros() == (pagos + 1, audit + 1), "el rechazado no deja transacción ni auditoría")
    detalle = [r.json().get("detail") for r in rs if r.status_code == 400]
    check(detalle == ["Fondos insuficientes en el Jackpot. Disponible real: $100,000"],
          f"el cajero ve el saldo ya descontado: {detalle}")

    titulo("Lo mismo desde dos mesas del club")
    await a.poner_saldo(500_000)
    otra = await a.abrir()
    rs = await a_la_vez(con, a.pagar(400_000), a.pagar(400_000, mesa=otra))
    check(codigos(rs) == [200, 400], f"uno pasa y el otro no: {codigos(rs)}")
    check(await a.saldo() == 100_000, f"saldo final {await a.saldo()} (esperado 100000)")

    titulo("Dos pagos que sí alcanzan")
    await a.poner_saldo(500_000)
    rs = await a_la_vez(con, a.pagar(200_000), a.pagar(200_000))
    check(codigos(rs) == [200, 200], f"pasan los dos: {codigos(rs)}")
    check(await a.saldo() == 100_000, f"saldo final {await a.saldo()} (esperado 100000)")
    antes = [f["v"] for f in await con.fetch(
        "SELECT (meta->>'jackpot_balance_before')::numeric::int AS v FROM audit_logs WHERE club_id=$1 "
        "AND meta->>'type'='JACKPOT_PAYOUT' ORDER BY id DESC LIMIT 2", a.id)]
    check(sorted(antes) == [300_000, 500_000], f"la auditoría guarda el saldo que vio cada pago: {sorted(antes)}")

    titulo("Diez pagos de $100.000 a la vez con $500.000, sin freno artificial")
    await a.poner_saldo(500_000)
    inicio = time.monotonic()
    rs = await asyncio.gather(*(a.pagar(100_000) for _ in range(10)))
    seg = time.monotonic() - inicio
    check(codigos(rs) == [200] * 5 + [400] * 5, f"pasan exactamente cinco: {codigos(rs)}")
    check(await a.saldo() == 0, f"saldo final {await a.saldo()} (esperado 0)")
    check(seg < 5, f"todos responden en {seg:.2f} s")

    titulo("Un pago espera su turno: el resto sigue trabajando")
    await a.poner_saldo(500_000)
    await b.poner_saldo(500_000)
    freno = await asyncpg.connect(DB_URL)
    try:
        # Otra operación del club A en curso: un retiro manual todavía sin confirmar.
        tx = freno.transaction()
        await tx.start()
        await freno.execute("UPDATE clubs SET jackpot_adjustment = jackpot_adjustment - 400000 WHERE id=$1", a.id)
        espera = asyncio.create_task(a.pagar(200_000))
        await asyncio.sleep(0.5)
        check(not espera.done(), "el pago espera al retiro en curso")
        inicio = time.monotonic()
        r1 = await a.api.post("/transactions/buyin", json={
            "player_id": a.jugador, "amount": 50_000, "session_id": a.mesa})
        r2 = await b.pagar(100_000)
        seg = time.monotonic() - inicio
        check(r1.status_code == 200 and r2.status_code == 200 and seg < 2,
              f"buy-in del club y pago de otro club no esperan ({r1.status_code}, {r2.status_code}, {seg:.2f} s)")
        await tx.commit()
        r = await espera
        check(r.status_code == 400 and r.json()["detail"].endswith("$100,000"),
              f"al recibir turno ve el retiro ya confirmado: {r.status_code} {r.json().get('detail')}")

        # La operación no termina: el pago se rinde con un mensaje claro.
        await a.poner_saldo(500_000)
        previos = await a.registros()
        tx = freno.transaction()
        await tx.start()
        await freno.execute("UPDATE clubs SET jackpot_adjustment = jackpot_adjustment WHERE id=$1", a.id)
        inicio = time.monotonic()
        tarea = asyncio.create_task(a.pagar(200_000))
        await asyncio.wait([tarea], timeout=8)
        seg = time.monotonic() - inicio
        await tx.rollback()
        r = await tarea
        check(r.status_code == 409 and "intenta de nuevo" in r.text and seg < 6, f"se rinde a los {seg:.1f} s: {r.status_code} {r.text[:120]}")
        if r.status_code == 409:
            check(await a.registros() == previos and await a.saldo() == 500_000, "y no registra nada")
            r = await a.pagar(200_000)
            check(r.status_code == 200, "al reintentar, el pago pasa")
    finally:
        await freno.close()

    titulo("Pagar y cerrar la misma mesa a la vez (20 veces)")
    malos = []
    for i in range(20):
        await a.poner_saldo(500_000)
        mesa = await a.abrir()
        pago, cierre = await asyncio.gather(
            a.pagar(200_000, mesa=mesa),
            a.api.post(f"/sessions/{mesa}/close", json={
                "declared_rake_cash": 0, "declared_jackpot_cash": 100_000, "force_close": True}))
        saldo = await a.saldo()
        if cierre.status_code != 200 or (pago.status_code, saldo) not in ((200, 400_000), (400, 600_000)):
            malos.append((pago.status_code, cierre.status_code, saldo))
    check(not malos, f"sin errores y con el saldo exacto {malos or ''}")

    titulo("Un pago normal sigue igual")
    await a.poner_saldo(500_000)
    r = await a.pagar(500_000)
    check(r.status_code == 200 and float(r.json()["amount"]) == 500_000 and await a.saldo() == 0,
          "se puede pagar todo el saldo")
    r = await a.api.delete(f"/transactions/{r.json()['id']}")
    check(r.status_code == 200 and await a.saldo() == 500_000, "deshacer devuelve el saldo")
    r = await a.api.post("/stats/jackpot-adjust", json={"amount": -800_000, "reason": "prueba"})
    check(r.status_code == 200 and await a.saldo() == -300_000, "el dueño puede dejar el saldo en negativo")
    r = await a.pagar(50_000)
    check(r.status_code == 400 and await a.saldo() == -300_000, "con saldo negativo no se paga")
    await a.poner_saldo(500_000)
    r1, r2 = await a.pagar(1_000, jugador=b.jugador), await a.pagar(1_000, mesa=b.mesa)
    check((r1.status_code, r2.status_code) == (404, 404) and await a.saldo() == 500_000,
          "jugador o mesa de otro club: 404")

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
        for _ in range(40):
            time.sleep(0.5)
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
