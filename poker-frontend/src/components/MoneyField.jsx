import { cleanMoneyText, moneyText } from '../utils/moneyInput';

// Campo para montos de dinero. Entrega el texto tal como se ve; al guardar se lee con parseMoney.
export default function MoneyField({ value, onChange, ...props }) {
  return (
    <input
      {...props}
      type="text"
      inputMode="decimal"
      value={moneyText(value)}
      onChange={(e) => onChange(cleanMoneyText(e.target.value))}
    />
  );
}
