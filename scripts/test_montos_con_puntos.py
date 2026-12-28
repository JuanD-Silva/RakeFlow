#!/usr/bin/env python3
"""Un monto escrito "200.000" no puede guardarse como 200. Sin base, sin backend y sin red.

Los campos type="number" leían "200.000" como 200 y "1.500.000" como 1,5, sin avisar. El
frontend no tiene corredor de pruebas; en vez de instalar uno, esto ejecuta con Node (sin
npm install) las MISMAS funciones que usan las pantallas, y revisa que los campos las usen.

Requisito: node. Uso: python scripts/test_montos_con_puntos.py
"""
import json
import pathlib
import re
import subprocess
import sys

SRC = pathlib.Path(__file__).resolve().parent.parent / "poker-frontend/src"
FUNCIONES = SRC / "utils/moneyInput.js"

# Lo que se escribe o se pega -> lo que se guarda. None = no se entiende: avisa y no guarda.
ESCRITO = {
    "200000": 200000, "200.000": 200000, "200,000": 200000, "1.500.000": 1500000, "1,500,000": 1500000,
    "$ 200.000 COP": 200000, "1 500 000": 1500000, "0200.000": 200000, "150.000.000": 150000000,
    # Hay clubes en monedas con centavos.
    "7.50": 7.5, "7,50": 7.5, "7.5": 7.5, "0.5": 0.5, "200.00": 200, "10000.55": 10000.55,
    "1.500,50": 1500.5, "1,500.50": 1500.5, "1.500.000,5": 1500000.5,
    "": 0, "0": 0,
    "200.": None, ".": None, ".5": None, "0.125": None, "1.5.0": None, "1.5000": None, "10000.555": None,
    "1500.000": None, "1.500.50": None, "1.500,000": None, "1.50.000": None, "1'500.000": None,
}
# Valor que ya estaba guardado -> lo que se ve al abrir. Sin tocarlo, se guarda idéntico.
GUARDADO = {7.5: "7.5", 200000: "200000", 350000.5: "350000.5", 10000.55: "10000.55",
            12.345: "12.35", 33333.333333: "33333.33", 0: "0"}

# Cambiar el primer dígito: lo que había, el dígito nuevo -> lo que se guarda.
PRIMER_DIGITO = [("200000", "3", 300000), ("1000000", "3", 3000000), ("105000", "2", 205000),
                 ("200.000", "3", 300000), ("1.500.000", "2", 2500000), ("10000.5", "2", 20000.5)]

# Archivo -> los valores de dinero que edita. Un campo nuevo de dinero se agrega acá.
CAMPOS = {
    "components/ConfigPanel.jsx": ["rule.value"],
    "pages/Setup.jsx": ["goal"],
    "components/StatsPanel.jsx": ["adjustAmount"],
    "components/DealerManager.jsx": ["draft.hourly_rate_cop", "draft.tournament_hourly_rate_cop"],
    "components/DealerShiftForm.jsx": ["declaredRake", "newRate"],
    "components/SessionDealerPayments.jsx": ["amount"],
    "components/DealerPaymentsTable.jsx": ["amount"],
}
# type="number" que siguen siendo correctos en esos archivos: no son dinero.
NO_ES_DINERO = {
    "components/ConfigPanel.jsx": ["rule.priority", "rule.value"],  # rule.value: solo como porcentaje
    "pages/Setup.jsx": ["partner.percentage"],
    "components/DealerManager.jsx": ["draft.rake_pct"],
    "components/DealerShiftForm.jsx": ["newPct"],
}

# Únicas conversiones con parseFloat o Number en esos archivos: porcentajes y montos que solo se muestran.
SIN_PARSEMONEY = {
    "components/ConfigPanel.jsx": ["r.value", "r.value", "e.target.value"],  # suma de %, regla PERCENTAGE y el orden
    "pages/Setup.jsx": ["curr.percentage", "p.percentage"],
    "components/DealerManager.jsx": ["draft.rake_pct"],
    "components/DealerShiftForm.jsx": ["newPct", "c.previous_declared", "c.declared_rake"],
}

JS = """
const { cleanMoneyText, moneyText, parseMoney } = await import(process.argv[1]);
const [escrito, guardado, primero] = JSON.parse(process.argv[2]);
const tecla = (texto) => [...texto].reduce((campo, c) => cleanMoneyText(campo + c), '');
console.log(JSON.stringify({
  pegado: escrito.map((t) => parseMoney(cleanMoneyText(t))),
  tecleado: escrito.map((t) => parseMoney(tecla(t))),
  primero: primero.map(([antes, d]) => {
    const borrado = cleanMoneyText(antes.slice(1));
    return parseMoney(cleanMoneyText(d + borrado));
  }),
  visto: guardado.map(moneyText),
  intacto: guardado.map(parseMoney),
}));
"""

fallas = []


def check(ok, texto):
    print(f"  {'✓' if ok else '✗'} {texto}")
    if not ok:
        fallas.append(texto)


for archivo, valores in CAMPOS.items():
    codigo = (SRC / archivo).read_text()
    en_dinero = re.findall(r"<MoneyField\s+value=\{([^}]+)\}", codigo)
    check(en_dinero == valores, f"{archivo}: campos de dinero {en_dinero} (se esperaba {valores})")
    # Cada <input> completo: hasta el "/>" que lo cierra.
    numericos = [re.search(r"value=\{([^}]+)\}", i)[1]
                 for i in re.findall(r"<input\b.*?/>", codigo, re.S) if 'type="number"' in i]
    esperado = NO_ES_DINERO.get(archivo, [])
    check(numericos == esperado, f"{archivo}: type=number solo en {esperado} (hay {numericos})")
    leidos = re.findall(r"parseMoney\(([\w.]+)\)", codigo)
    faltan = [v for v in valores if v.replace("rule.", "r.") not in leidos]
    otras = re.findall(r"\b(?:parseFloat|parseInt|Number)\(([\w.]+)\)", codigo)
    check(not faltan and otras == SIN_PARSEMONEY.get(archivo, []),
          f"{archivo}: el dinero se lee solo con parseMoney (faltan {faltan}; otras conversiones {otras})")

if FUNCIONES.exists():
    r = subprocess.run(["node", "--input-type=module", "-e", JS, FUNCIONES.as_uri(),
                        json.dumps([list(ESCRITO), list(GUARDADO), PRIMER_DIGITO])], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        sys.exit(r.stderr)
    dio = json.loads(r.stdout)  # NaN llega como null
    for (texto, esperado), pegado, tecleado in zip(ESCRITO.items(), dio["pegado"], dio["tecleado"], strict=True):
        check(pegado == tecleado == esperado, f"{texto!r} -> {pegado} (pegado), {tecleado} (tecla por tecla); esperado {esperado}")
    for (antes, digito, esperado), quedo in zip(PRIMER_DIGITO, dio["primero"], strict=True):
        check(quedo == esperado, f"{antes}: borrar el primer dígito y escribir {digito} -> {quedo}; esperado {esperado}")
    for (valor, esperado), visto, intacto in zip(GUARDADO.items(), dio["visto"], dio["intacto"], strict=True):
        check(visto == esperado and intacto == valor, f"guardado {valor}: se ve {visto!r} y sin tocarlo queda {intacto}")
else:
    check(False, f"existe {FUNCIONES.name}")

print(f"\n{'FALLA: ' + str(len(fallas)) if fallas else 'TODO OK'}")
sys.exit(1 if fallas else 0)
