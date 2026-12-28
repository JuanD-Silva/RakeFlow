import { useEffect, useRef, useState } from 'react';
import { FingerPrintIcon, XMarkIcon } from '@heroicons/react/24/outline';
import { passkeyService } from '../api/services';
import {
  createPasskey, identifyPasskey, isCancel, localPasskeys, passkeyAvailable, passkeyError,
} from '../utils/passkey';

// "Entra con tu huella o tu cara": ofrecimiento en el panel del jugador.
//
// Pasos: oferta → confirmar la clave (una vez: la huella abrirá lo mismo que
// esa clave) → tocar "Usar huella" → listo. El paso de la huella es un toque
// APARTE a propósito: iOS solo deja pedir la huella dentro de un toque, y si
// antes hay que esperar al servidor el permiso se pierde. Por eso las opciones
// se piden al confirmar la clave y la huella se pide en el toque siguiente.
//
// No aparece si: el dispositivo no tiene huella/cara, ya hay una de esta cuenta
// en este celular (la de otra persona no cuenta), o la persona dijo "Ahora no" hace menos de 30 días.
export default function PasskeyOffer({ mine, onChange }) {
  const [step, setStep] = useState('hidden'); // hidden | offer | password | ready | identify | done
  const [password, setPassword] = useState('');
  const [pending, setPending] = useState(null); // {challenge_id, options}
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  // Se decide UNA vez, al saber qué hay en este celular: después de "Quitar" no
  // se vuelve a ofrecer hasta la próxima visita.
  const decided = useRef(false);
  useEffect(() => {
    if (mine === null || decided.current) return;
    decided.current = true;
    if (mine.length || localPasskeys.dismissedRecently()) return;
    passkeyAvailable().then((ok) => { if (ok) setStep('offer'); });
  }, [mine]);

  useEffect(() => {
    if (step !== 'done') return undefined;
    const t = setTimeout(() => setStep('hidden'), 5000);
    return () => clearTimeout(t);
  }, [step]);

  if (step === 'hidden') return null;

  const dismiss = () => { localPasskeys.dismiss(); setStep('hidden'); };

  const confirmPassword = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError('');
    try {
      setPending(await passkeyService.registerOptions(password));
      setPassword('');
      setStep('ready');
    } catch (err) {
      setError(passkeyError(err, 'No pudimos confirmar tu clave. Intenta de nuevo.').message);
    } finally {
      setBusy(false);
    }
  };

  const finish = (credentialId) => {
    localPasskeys.add(credentialId);
    onChange();
    setStep('done');
  };

  // El celular ya tenía una huella de esta cuenta, pero se perdió la marca local:
  // hay que saber cuál es, para que "Quitar" no toque las de otros celulares.
  const recognize = async () => {
    setBusy(true);
    setError('');
    try {
      const { rp, excludeCredentials } = pending.options;
      finish(await identifyPasskey({ rpId: rp.id, candidates: excludeCredentials }));
    } catch {
      setStep('identify');
      setError('Este celular ya tenía tu huella. Toca el botón para reconocerla.');
    } finally {
      setBusy(false);
    }
  };

  const scanBiometric = async () => {
    setBusy(true);
    setError('');
    try {
      const credential = await createPasskey(pending.options);
      const res = await passkeyService.registerVerify(pending.challenge_id, credential);
      finish(res.credential_id);
    } catch (err) {
      if (err?.name === 'InvalidStateError') {
        await recognize();
      } else if (isCancel(err)) {
        setError('Se canceló. Toca el botón otra vez cuando estés listo.');
      } else {
        const { message } = passkeyError(err, 'No pudimos activar la huella. Intenta de nuevo.');
        setError(message);
        // Si el servidor respondió, el intento ya se gastó: se pide uno nuevo con la clave.
        if (err?.response) { setPending(null); setStep('password'); }
      }
    } finally {
      setBusy(false);
    }
  };

  if (step === 'done') {
    return (
      <div role="status" className="flex items-center gap-3 rounded-2xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 mb-4">
        <FingerPrintIcon className="w-7 h-7 text-emerald-400 shrink-0" aria-hidden="true" />
        <p className="flex-1 text-sm text-white leading-snug">
          <b>Listo.</b> La próxima vez entra con tu huella o tu cara, sin escribir la clave.
        </p>
      </div>
    );
  }

  return (
    <section aria-label="Entrar con huella o cara" className="rounded-2xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 mb-4">
      <div className="flex items-start gap-3">
        <FingerPrintIcon className="w-7 h-7 text-emerald-400 shrink-0 mt-0.5" aria-hidden="true" />
        <div className="flex-1 min-w-0">
          <p className="text-sm font-bold text-white leading-tight">Entra con tu huella o tu cara</p>
          <p className="text-[11px] text-emerald-200/80 leading-snug mt-0.5">
            {step === 'ready' || step === 'identify'
              ? 'Toca el botón y pon tu huella o mira la cámara.'
              : 'La próxima vez entras sin escribir la clave.'}
          </p>
        </div>
        {step !== 'ready' && step !== 'identify' && (
          <button onClick={dismiss} aria-label="Ahora no" className="rf-tap -mr-1 -mt-1 p-1.5 text-gray-400 hover:text-white">
            <XMarkIcon className="w-4 h-4" />
          </button>
        )}
      </div>

      {step === 'offer' && (
        <button onClick={() => setStep('password')} className="rf-tap mt-3 w-full rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-sm font-bold py-2.5">
          Activar
        </button>
      )}

      {step === 'password' && (
        <form onSubmit={confirmPassword} className="mt-3 space-y-2">
          <label htmlFor="passkey-password" className="block text-[11px] font-bold text-gray-300">
            Confirma tu clave para activarla
          </label>
          <div className="flex gap-2">
            <input
              id="passkey-password"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => { setPassword(e.target.value); setError(''); }}
              required
              autoFocus
              className="min-w-0 flex-1 rounded-xl border border-gray-700 bg-gray-900/70 px-3 py-2.5 text-base text-white focus:outline-none focus:border-emerald-500/60"
            />
            <button type="submit" disabled={busy || !password} className="rf-tap shrink-0 rounded-xl bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 text-white text-sm font-bold px-4">
              {busy ? '…' : 'Seguir'}
            </button>
          </div>
        </form>
      )}

      {(step === 'ready' || step === 'identify') && (
        <button onClick={step === 'ready' ? scanBiometric : recognize} disabled={busy} className="rf-tap mt-3 w-full flex items-center justify-center gap-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 disabled:opacity-60 text-white text-sm font-bold py-2.5">
          <FingerPrintIcon className="w-5 h-5" aria-hidden="true" />
          {busy ? 'Esperando al celular…' : step === 'ready' ? 'Usar huella o cara' : 'Reconocer mi huella'}
        </button>
      )}

      {error && <p role="alert" className="mt-2 text-[11px] text-red-300">{error}</p>}
    </section>
  );
}

// Pie del panel: dónde se ve (y se quita) la huella de ESTE celular.
export function PasskeyDeviceStatus({ mine, onRemove }) {
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState('');

  if (!mine?.length) return msg ? <p role="status" className="text-[11px] text-gray-500 mb-2">{msg}</p> : null;

  const remove = async () => {
    setBusy(true);
    setMsg('');
    try {
      await onRemove();
      setMsg('Quitamos la huella de este celular. Entras con tu clave.');
    } catch {
      setMsg('No pudimos quitar la huella. Intenta de nuevo.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
    <p className="text-[11px] text-gray-500 mb-2 flex items-center justify-center gap-1.5">
      <FingerPrintIcon className="w-3.5 h-3.5" aria-hidden="true" />
      Huella activa en este celular ·
      <button onClick={remove} disabled={busy} className="rf-tap font-bold text-gray-400 hover:text-white underline underline-offset-2 disabled:opacity-50">
        {busy ? 'Quitando…' : 'Quitar'}
      </button>
    </p>
    {msg && <p role="alert" className="text-[11px] text-red-300 mb-2">{msg}</p>}
    </>
  );
}
