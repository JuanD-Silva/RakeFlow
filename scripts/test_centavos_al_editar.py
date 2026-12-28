#!/usr/bin/env python3
"""Editar un monto con centavos no puede multiplicarlo. Sin base, sin backend y sin red.

La pantalla borraba el punto con la primera tecla: 10000.5 pasaba a 100005. El frontend no
tiene corredor de pruebas; en vez de instalar uno, esto ejecuta con Node (sin npm install)
la MISMA función que usa la pantalla, tecla por tecla. También revisa que el campo la use.

Requisito: node. Uso: python scripts/test_centavos_al_editar.py
"""
import json
import pathlib
import re
import subprocess
import sys

SRC = pathlib.Path(__file__).resolve().parent.parent / "poker-frontend/src"
PANTALLA = SRC / "components/TransactionManager.jsx"
FUNCION = SRC / "utils/amountInput.js"

# (qué hace la persona, monto guardado, textos que va produciendo el campo, resultado)
# "+x" escribe x al final; "<" borra el último carácter; lo demás reemplaza todo el texto.
CASOS = [
    ("tecla de más y borrarla", 10000.5, ["+0", "<"], "10000.5"),
    ("cambiar los centavos", 10000.5, ["<", "+7"], "10000.7"),
    ("quitar los centavos", 10000.5, ["<", "<"], "10000"),
    ("cambiar los pesos", 10000.5, ["0000.5", "20000.5"], "20000.5"),
    ("borrar solo el punto quita los centavos", 10000.5, ["100005"], "10000"),
    ("letra, coma o segundo punto no cambian nada", 10000.5, ["+a", "+,", "+."], "10000.5"),
    ("un tercer decimal no entra", 10000.25, ["+9"], "10000.25"),
    ("monto viejo con 3 decimales: cambiar los pesos", 10000.333, ["20000.333"], "20000.333"),
    ("monto viejo con 4 decimales: borrar uno", 10000.3333, ["<"], "10000.333"),
    ("reescribir con punto de miles", 10000.5, ["2", "+0", "+.", "+0", "+0", "+0"], "20000"),
    ("pegar encima con puntos de miles", 10000.5, ["15.000"], "15000"),
    ("pegar encima un millón", 10000.5, ["1.500.000"], "1500000"),
    ("seleccionar el final y escribir .000", 10000.5, ["10.", "+0", "+0", "+0"], "10000"),
    ("seleccionar casi todo y escribir .000", 10000.5, ["1.", "+0", "+0", "+0"], "1000"),
    ("vaciar", 10000.5, [""], ""),
    # Montos sin centavos: igual que siempre.
    ("entero: agregar un cero", 10000, ["+0"], "100000"),
    ("entero: punto de miles", 10000, ["2", "+0", "+.", "+0", "+0", "+0"], "20000"),
    ("entero: coma de miles", 10000, ["20,000"], "20000"),
    ("entero: letras y signo", 10000, ["-1e4x"], "14"),
]

JS = """
const { cleanEditedAmount } = await import(process.argv[1]);
const casos = JSON.parse(process.argv[2]);
console.log(JSON.stringify(casos.map(([, monto, pasos]) => pasos.reduce((prev, p) => {
  const v = String(prev);
  const next = p === '<' ? v.slice(0, -1) : p.startsWith('+') ? v + p.slice(1) : p;
  return cleanEditedAmount(next, prev);
}, monto))));
"""

fallas = []


def check(ok, texto):
    print(f"  {'✓' if ok else '✗'} {texto}")
    if not ok:
        fallas.append(texto)


campo = re.search(r"onChange=\{\(e\) => setEditAmount\((.*)\)\}", PANTALLA.read_text())
check(bool(campo) and campo[1] == "cleanEditedAmount(e.target.value, editAmount)",
      f"el campo de editar usa la función probada: {campo[1] if campo else 'no se encontró el campo'}")

if FUNCION.exists():
    r = subprocess.run(["node", "--input-type=module", "-e", JS, FUNCION.as_uri(), json.dumps(CASOS)],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        sys.exit(r.stderr)
    for (nombre, monto, _, esperado), dio in zip(CASOS, json.loads(r.stdout), strict=True):
        check(dio == esperado, f"{nombre}: {monto} -> {dio!r}" + ("" if dio == esperado else f", se esperaba {esperado!r}"))
else:
    check(False, f"existe {FUNCION.name}")

print(f"\n{'FALLA: ' + str(len(fallas)) if fallas else 'TODO OK'}")
sys.exit(1 if fallas else 0)
