// Limpia lo que se escribe al EDITAR un monto ya guardado. `prev` es el valor que
// tenía el campo y `next` el que quedó después de la tecla o el pegado.
//
// Solo respeta el punto decimal que el monto YA traía: quitarlo pegaba los centavos a
// los pesos (10000.5 pasaba a 100005). Un punto o coma nuevos se siguen ignorando,
// porque en Colombia "20.000" son veinte mil y no veinte.
export function cleanEditedAmount(next, prev) {
  const digits = next.replace(/\D/g, '');
  const before = String(prev);
  if (!before.includes('.')) return digits;

  const [prevInt, prevDec] = before.split('.');
  // No cambió ningún dígito: borraron el punto (se van los centavos) o sobra un símbolo.
  if (digits === before.replace(/\D/g, '')) return next.includes('.') ? before : prevInt;

  const [int, dec, extra] = next.split('.');
  if (dec === undefined || extra !== undefined) return digits;
  // Punto recién escrito sobre una selección (10000.5 -> "10."): es de miles, no decimal.
  if (dec === '' && int !== prevInt) return digits;
  if (/^\d{0,2}$/.test(dec) || prevDec.startsWith(dec)) return `${int.replace(/\D/g, '')}.${dec}`;
  // Un tercer decimal no entra; si cambió todo, pegaron un monto con puntos de miles.
  return int === prevInt ? before : digits;
}
