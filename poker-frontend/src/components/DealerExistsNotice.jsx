import { useEffect, useRef } from 'react';
import { ExclamationTriangleIcon } from '@heroicons/react/24/outline';
import { useAuth } from '../context/AuthContext';
import { formatMoney } from '../utils/formatters';

/**
 * En la mesa se escribió como nuevo un dealer que ya existe con otras tarifas.
 * El turno arrancaría con las guardadas, así que se confirma antes.
 */
export default function DealerExistsNotice({ dealer, onUse, onBack }) {
  const { isOwner } = useAuth();  // solo el dueño ve Reglas en el menú
  const ref = useRef(null);
  const rates = `${formatMoney(dealer.hourly_rate_cop)}/h y ${dealer.rake_pct}%`;

  useEffect(() => { ref.current?.scrollIntoView({ block: 'center' }); }, []);

  return (
    <div ref={ref} role="alert" className="bg-amber-500/10 border border-amber-500/50 text-amber-200 p-4 rounded-xl text-sm space-y-3">
      <div className="flex items-center gap-3">
        <ExclamationTriangleIcon className="w-5 h-5 text-amber-500 shrink-0" />
        <span className="min-w-0 break-words">
          {dealer.name} ya existe con {rates} del rake.
          Las tarifas que escribiste no se guardaron.{' '}
          {isOwner ? 'Puedes cambiarlas en Reglas.' : 'Para cambiarlas, pídeselo al dueño.'}
        </span>
      </div>
      <div className="flex gap-2">
        <button
          type="button"
          onClick={onUse}
          className="flex-1 min-w-0 break-words bg-amber-600 hover:bg-amber-500 text-white font-bold py-2 px-2 rounded-lg text-xs uppercase"
        >
          Usar a {dealer.name} con {rates}
        </button>
        <button
          type="button"
          onClick={onBack}
          className="flex-1 bg-gray-700 hover:bg-gray-600 text-gray-200 font-bold py-2 rounded-lg text-xs uppercase"
        >
          Volver
        </button>
      </div>
    </div>
  );
}
