import { useCallback, useEffect, useRef, useState } from 'react';

/** Poll one visible board resource. Superseded reads cannot overwrite a newer task or edit. */
export function useBoardResource<T>(fetcher: () => Promise<T>, paused: boolean) {
  const [data, setData] = useState<T>();
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const epoch = useRef(0);
  const inFlight = useRef(false);
  const read = useCallback(async (manual = false) => {
    if (!manual && (document.hidden || inFlight.current)) return;
    const request = ++epoch.current;
    inFlight.current = true;
    if (manual) setBusy(true);
    try {
      const next = await fetcher();
      if (request === epoch.current) {
        setData(next);
        setFailed(false);
      }
    } catch {
      if (request === epoch.current) setFailed(true);
    } finally {
      if (request === epoch.current) {
        inFlight.current = false;
        setBusy(false);
      }
    }
  }, [fetcher]);

  useEffect(() => {
    if (paused) return;
    const wake = () => { void read(); };
    wake();
    const timer = window.setInterval(wake, 5000);
    document.addEventListener('visibilitychange', wake);
    return () => {
      ++epoch.current;
      inFlight.current = false;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', wake);
    };
  }, [read, paused]);

  return { data, failed, busy, refresh: () => read(true) };
}
