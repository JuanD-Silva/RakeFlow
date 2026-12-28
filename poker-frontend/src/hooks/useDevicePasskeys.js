import { useCallback, useEffect, useState } from 'react';
import { passkeyService } from '../api/services';
import { localPasskeys } from '../utils/passkey';

async function loadMine() {
  const here = localPasskeys.ids();
  if (!here.length) return [];
  const { passkeys = [] } = await passkeyService.list();
  return passkeys.filter((p) => here.includes(p.credential_id));
}

// Huellas de ESTE celular que abren la cuenta de quien está adentro. El celular
// sabe cuáles tiene; el servidor, cuáles son suyas y siguen activas.
// `mine`: null = todavía no se sabe (cargando o sin red); [] = ninguna.
export function useDevicePasskeys() {
  const [mine, setMine] = useState(null);

  const refresh = useCallback(() => {
    loadMine().then(setMine, () => { /* sin respuesta no se afirma nada */ });
  }, []);

  useEffect(() => { refresh(); }, [refresh]);

  // Quita solo las de este celular. Lanza si el servidor no confirma.
  const remove = useCallback(async () => {
    for (const p of mine || []) {
      try {
        await passkeyService.remove(p.id);
      } catch (err) {
        if (err?.response?.status !== 404) throw err; // 404: ya no estaba activa
      }
      localPasskeys.remove(p.credential_id);
    }
    setMine([]);
  }, [mine]);

  return { mine, refresh, remove };
}
