/* Vapi voice check-in (browser Web SDK, no phone numbers).
   Optional at runtime: if the public key / assistant id aren't configured, `configured` is false
   and the UI hides the button. The transcript shown on screen is exactly what is POSTed to
   /checkins/voice at call end. Stage B maps `state` onto the Chotu mascot.

   Reliability (Nov 28, from phone testing: "first call fails, second button flaky, calls drop"):
   - a FRESH client for every call; the old one is fully stopped and dropped first (a reused client
     after an error / ended call made the next start fail);
   - the SDK is preloaded when the screen opens, so the first tap doesn't wait for the download;
   - after the mic permission check a short pause before connecting (Android needs the mic released);
   - a call that fails while connecting is retried once automatically;
   - errors after the call is up don't kill it (only `call-end` ends a call);
   - the screen stays on during a call (Wake Lock): holding the phone to the ear turns the screen
     off and Android then pauses the app, which dropped calls;
   - the app's own sounds (Chotu TTS, the Taken chime) stay quiet during a call (window.__ssCallLive),
     so they never reach the microphone and confuse the call. */
import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import { toUrdu } from '../i18n/toUrdu';
import { getLang, t } from '../i18n/useT';
import { resolveVapiClass } from './vapiClass';

const PUBLIC_KEY = import.meta.env.VITE_VAPI_PUBLIC_KEY || '';
const ASSISTANT_ID = import.meta.env.VITE_VAPI_ASSISTANT_ID || '';
const MAX_TURNS = 60;
const MAX_CHARS = 6000;

export const vapiConfigured = Boolean(PUBLIC_KEY && ASSISTANT_ID);

const MIC_ERRORS = { NotAllowedError: 'mic.denied', NotFoundError: 'mic.missing', NotReadableError: 'mic.busy' };
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

let sdkPromise = null;
function loadSdk() {
  // CommonJS package: through Vite the class is at default.default (see vapiClass.js).
  sdkPromise = sdkPromise || import('@vapi-ai/web').then(resolveVapiClass);
  return sdkPromise;
}

function capTranscript(turns) {
  const out = [];
  let total = 0;
  for (const t of turns.slice(0, MAX_TURNS)) {
    const text = t.text.slice(0, 1000);
    total += text.length;
    if (total > MAX_CHARS) break;
    out.push({ role: t.role, text });
  }
  return out;
}

function setCallLive(on) {
  try {
    window.__ssCallLive = on;
  } catch {
    /* ignore */
  }
}

export function useVapiCall({ onSaved } = {}) {
  const vapiRef = useRef(null);
  const callIdRef = useRef(null);
  const transcriptRef = useRef([]);
  const wakeRef = useRef(null);
  const startedRef = useRef(false); // call-start seen for the current call
  const busyRef = useRef(false); // a start is in progress
  const [state, setState] = useState('idle'); // idle | connecting | listening | thinking | speaking | saving | error
  const [transcript, setTranscript] = useState([]);
  const [assistantLine, setAssistantLine] = useState('');
  const [error, setError] = useState(null);
  const [live, setLive] = useState(false);
  const onSavedRef = useRef(onSaved);
  useEffect(() => {
    onSavedRef.current = onSaved;
  }, [onSaved]);

  // Preload the SDK as soon as the check-in screen opens.
  useEffect(() => {
    if (vapiConfigured) loadSdk().catch(() => {});
  }, []);

  const keepAwake = useCallback(async (on) => {
    try {
      if (on && !wakeRef.current && navigator.wakeLock) wakeRef.current = await navigator.wakeLock.request('screen');
      if (!on && wakeRef.current) {
        await wakeRef.current.release();
        wakeRef.current = null;
      }
    } catch {
      /* not supported / not allowed: the call still works */
    }
  }, []);

  const dropClient = useCallback(async () => {
    const old = vapiRef.current;
    vapiRef.current = null;
    if (!old) return;
    try {
      old.removeAllListeners();
    } catch {
      /* ignore */
    }
    try {
      await old.stop();
    } catch {
      /* already stopped */
    }
  }, []);

  const save = useCallback(async () => {
    const turns = capTranscript(transcriptRef.current);
    if (!turns.some((t) => t.role === 'elder')) {
      setState('idle');
      return;
    }
    setState('saving');
    try {
      const saved = await api('/checkins/voice', {
        method: 'POST',
        // Vapi's transcriber writes spoken Urdu in Hindi (Devanagari) script. Always store it in Urdu
        // script, whatever the UI language; English words (Latin letters) pass through unchanged.
        json: {
          transcript: turns.map((x) => ({ ...x, text: toUrdu(x.text) })),
          vapi_call_id: callIdRef.current,
          lang: getLang(),
        },
        timeoutMs: 60000,
      });
      onSavedRef.current?.(saved);
      setState('idle');
    } catch (e) {
      setError(e.message);
      setState('error');
    }
  }, []);

  const endedCleanly = useCallback(() => {
    setLive(false);
    setCallLive(false);
    keepAwake(false);
    dropClient();
  }, [dropClient, keepAwake]);

  const makeClient = useCallback(async () => {
    await dropClient();
    const Vapi = await loadSdk();
    // avoidEval keeps the WebRTC layer compatible with our strict CSP (no 'unsafe-eval').
    const vapi = new Vapi(PUBLIC_KEY, undefined, { avoidEval: true });
    vapi.on('call-start', () => {
      startedRef.current = true;
      setError(null);
      setLive(true);
      setCallLive(true);
      keepAwake(true);
      setState('listening');
    });
    vapi.on('speech-start', () => setState('speaking'));
    vapi.on('speech-end', () => setState('listening'));
    vapi.on('message', (m) => {
      if (m?.type !== 'transcript' || typeof m.transcript !== 'string') return;
      const role = m.role === 'assistant' ? 'ai' : 'elder';
      if (role === 'ai') setAssistantLine(m.transcript);
      if (m.transcriptType !== 'final') return;
      transcriptRef.current = [...transcriptRef.current, { role, text: m.transcript }];
      setTranscript(transcriptRef.current);
      if (role === 'elder') setState((s) => (s === 'speaking' ? s : 'thinking'));
    });
    vapi.on('error', (e) => {
      // Type/message only, for debugging; never keys or tokens.
      console.error('vapi error:', e?.type || e?.error?.type || 'unknown', e?.error?.message || e?.message || '');
      // Once the call is up, a passing error (network blip) must not end it: call-end decides.
      if (startedRef.current) return;
      setError(t('vapi.dropped'));
      setState('error');
      endedCleanly();
    });
    vapi.on('call-end', () => {
      endedCleanly();
      save();
    });
    vapiRef.current = vapi;
    return vapi;
  }, [dropClient, endedCleanly, keepAwake, save]);

  const start = useCallback(async () => {
    if (!vapiConfigured || busyRef.current) return;
    busyRef.current = true;
    setError(null);
    transcriptRef.current = [];
    setTranscript([]);
    setAssistantLine('');
    setState('connecting');
    startedRef.current = false;
    // Mic preflight so permission problems get a clear message.
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      stream.getTracks().forEach((tr) => tr.stop());
    } catch (e) {
      setError(t(MIC_ERRORS[e?.name] || 'mic.failed'));
      setState('error');
      busyRef.current = false;
      return;
    }
    await wait(300); // let Android release the mic before the call takes it
    for (let attempt = 1; attempt <= 2; attempt += 1) {
      try {
        const vapi = await makeClient();
        const call = await vapi.start(ASSISTANT_ID);
        if (!call) throw new Error('no call returned');
        callIdRef.current = call?.id ? String(call.id).slice(0, 100) : null;
        if (callIdRef.current) {
          // Best effort: lets Chotu tools read this elder's own app record during the call.
          api('/vapi/bind-call', {
            method: 'POST',
            json: { vapi_call_id: callIdRef.current, assistant_id: ASSISTANT_ID },
            timeoutMs: 10000,
          }).catch(() => {});
        }
        busyRef.current = false;
        return;
      } catch (e) {
        console.error('vapi start failed:', attempt, e?.name || 'Error', e?.message || '');
        await dropClient();
        if (attempt === 2) {
          setError(t('vapi.failed'));
          setState('error');
        } else {
          setState('connecting'); // quietly try once more
          await wait(800);
        }
      }
    }
    busyRef.current = false;
  }, [dropClient, makeClient]);

  const stop = useCallback(async () => {
    try {
      await vapiRef.current?.stop();
    } catch {
      /* call-end handler saves */
    }
  }, []);

  useEffect(
    () => () => {
      setCallLive(false);
      keepAwake(false);
      dropClient();
    },
    [dropClient, keepAwake],
  );

  return { configured: vapiConfigured, state, live, transcript, assistantLine, error, start, stop };
}
