// Montos escritos a mano. type="number" lee "200.000" como 200 y lo guarda sin avisar.
// Acá un separador con grupos de 3 dígitos es de miles, y uno final con 1 o 2 dígitos es
// decimal: hay clubes en monedas con centavos. Lo que no se entiende no se guarda.
const PLAIN = /^\d+([.,]\d{1,2})?$/;
const GROUPED = /^[1-9]\d{0,2}([.,])\d{3}(\1\d{3})*((?!\1)[.,]\d{1,2})?$/;

export const MONEY_ERROR = 'Monto no válido. Ejemplo: 200.000';
// Tope del backend por regla (schemas.DistributionRuleBase).
export const MAX_RULE_AMOUNT = 100000000;
export const MAX_RULE_ERROR = 'El máximo es $100.000.000';

// Monto del campo -> número. Vacío = 0; si no se entiende, NaN. Un valor que llegó del
// backend y nadie tocó sigue siendo número y se devuelve exacto.
export function parseMoney(value) {
  if (typeof value === 'number') return value;
  // Una regla nueva arranca en 0 y se escribe encima: "0200.000" es 200.000.
  const text = String(value ?? '').trim().replace(/^0+(?=\d)/, '');
  if (text === '') return 0;
  if (PLAIN.test(text)) return Number(text.replace(',', '.'));
  const grouped = text.match(GROUPED);
  if (!grouped) return NaN;
  const cents = grouped[3] || '';
  const whole = text.slice(0, text.length - cents.length).replace(/\D/g, '');
  return Number(whole + cents.replace(',', '.'));
}

// Lo que muestra el campo. Un guardado con 3 decimales o más se muestra con 2: "12.345"
// se leería como doce mil.
export function moneyText(value) {
  if (typeof value !== 'number') return value ?? '';
  const text = String(value);
  return /\.\d{3,}/.test(text) ? String(Number(value.toFixed(2))) : text;
}

// No quita los ceros de la izquierda: al cambiar el 2 de 200000 por un 3, el campo pasa por "00000".
export const cleanMoneyText = (text) => text.replace(/[^\d.,]/g, '');
