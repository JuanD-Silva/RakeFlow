#!/usr/bin/env python3
"""Pruebas puras del nivelado de mesas de torneo (_compute_rebalance), regla
"mínimo 5 por mesa" (dic-2026). No toca DB ni red.

Uso: python scripts/test_rebalance_min5.py
"""
import pathlib
import sys
from collections import Counter

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.routers.tournaments import _compute_rebalance  # noqa: E402

_passed = 0
_next_pid = [1]


def pids(n):
    out = list(range(_next_pid[0], _next_pid[0] + n))
    _next_pid[0] += n
    return out


def mesas(*counts, cap=9):
    return [{"id": 100 + i, "table_number": i + 1, "max_seats": cap, "player_ids": pids(c)}
            for i, c in enumerate(counts)]


def final_counts(tables, plan, waiting=()):
    dest = {m["player_id"]: m["to_id"] for m in plan["moves"]}
    where = {}
    for t in tables:
        for pid in t["player_ids"]:
            where[pid] = dest.get(pid, t["id"])
    for pid in waiting:
        if pid in dest:
            where[pid] = dest[pid]
    c = Counter(where.values())
    return sorted((c.get(t["id"], 0) for t in tables if t["id"] not in plan["close_table_ids"]), reverse=True)


def check(cond, msg):
    global _passed
    if not cond:
        print(f"  ✗ {msg}")
        sys.exit(1)
    _passed += 1
    print(f"  ✓ {msg}")


def caso(nombre, tables, waiting=(), esperado=None, cierra=0, espera=0):
    plan = _compute_rebalance(tables, list(waiting))
    got = final_counts(tables, plan, waiting)
    check(got == esperado and len(plan["close_table_ids"]) == cierra
          and len(plan["still_waiting"]) == espera,
          f"{nombre}: {got} cierra={len(plan['close_table_ids'])} espera={len(plan['still_waiting'])}")


# El caso de Mambo: 2 mesas llenas + 3ª mesa vacía abierta a mano → 6/6/6.
caso("9/9 + reserva → 6/6/6", mesas(9, 9, 0), esperado=[6, 6, 6])
# Ya nivelado en 3: Nivelar NO vuelve a juntar en 2 (antes cerraba una).
caso("6/6/6 se mantiene", mesas(6, 6, 6), esperado=[6, 6, 6])
caso("16 en 3 → 6/5/5", mesas(6, 6, 4), esperado=[6, 5, 5])
caso("15 en 3 → 5/5/5", mesas(5, 5, 5), esperado=[5, 5, 5])
# Bajo el mínimo: se rompe la más chica.
caso("14 en 3 → 7/7", mesas(5, 5, 4), esperado=[7, 7], cierra=1)
caso("9 en 2 → 1 mesa de 9", mesas(5, 4), esperado=[9], cierra=1)
caso("10 en 2 → 5/5", mesas(9, 1), esperado=[5, 5])
# La reserva NO se usa si no alcanza para 5 en todas.
caso("12 en 2 + reserva → 6/6, reserva sin usar", mesas(6, 6, 0), esperado=[6, 6, 0])
# Llegada con mesas llenas y sin reserva → espera (no hay dónde).
w = pids(1)
caso("9/9 + 1 en espera, sin reserva", mesas(9, 9), waiting=w, esperado=[9, 9], espera=1)
w = pids(2)
caso("9/9 + 2 en espera + reserva → 7/7/6", mesas(9, 9, 0), waiting=w, esperado=[7, 7, 6])
# Arranque: sin mesas en uso, 7 en espera y 2 reservas → una sola mesa de 7.
w = pids(7)
caso("arranque 7 en espera → 1 mesa", mesas(0, 0), waiting=w, esperado=[7, 0])
# Cupos chicos: la regla de "faltan ≥2 lugares" sigue abriendo reservas.
w = pids(2)
caso("mesas de 4 llenas + 2 espera + reserva", mesas(4, 4, 0, cap=4), waiting=w, esperado=[4, 3, 3])

print(f"\n✓ TODO OK — {_passed} chequeos")
