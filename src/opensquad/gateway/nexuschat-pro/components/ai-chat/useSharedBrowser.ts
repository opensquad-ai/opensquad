import { useEffect, useRef, useState, type RefObject } from 'react';
import { browserAPI, type BrowserInput, type SharedBrowserFrame } from '../../services/api';

type Frame = SharedBrowserFrame & { src?: string };
type Transfer = 'take' | 'release';
type Channel = {
  control: (op: Transfer) => void;
  refresh: () => void;
  send: (event: BrowserInput, documentId: string, frameId?: string) => void;
};

const panelId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)))
  .map((v) => v.toString(16).padStart(2, '0')).join('');

/** Serialize polling, input and handoff so a slow poll cannot replace a newer frame.
 * A lost response is followed by a read, never an automatic repeat of the click.
 */
export function useSharedBrowser(agent: string, session: string, host: RefObject<HTMLDivElement | null>) {
  const [frame, setFrame] = useState<Frame>({ ok: false });
  const [problem, setProblem] = useState('');
  const [changing, setChanging] = useState(false);
  const [sending, setSending] = useState(false);
  const channel = useRef<Channel | null>(null);

  useEffect(() => {
    if (!agent) return;
    let alive = true;
    let open = false;
    let inFlight = false;
    let pending: Transfer | null = null;
    let busy = false;
    let owner = '';
    let sequence = 0;
    let timer: number | undefined;
    let current: Frame = { ok: false };
    let failures = 0;
    let force = false;
    const queue: Array<{ event: BrowserInput; documentId: string; frameId?: string }> = [];
    const visible = () => {
      if (document.hidden || !host.current?.isConnected) return false;
      if (host.current.closest('[aria-hidden="true"], [hidden], .hidden')) return false;
      for (let el: HTMLElement | null = host.current; el; el = el.parentElement) {
        if (el.style.display === 'none') return false;
      }
      return true;
    };
    const schedule = (ms: number) => {
      window.clearTimeout(timer);
      if (alive && !inFlight && (visible() || pending || queue.length)) timer = window.setTimeout(pump, ms);
    };
    const detach = () => {
      if (owner) void browserAPI.control(agent, session, owner, 'detach').catch(() => {});
    };
    const update = (data: SharedBrowserFrame) => {
      if (data.session_id && data.session_id !== session) throw new Error('wrong_session');
      const src = data.jpeg ? 'data:image/jpeg;base64,' + data.jpeg
        : data.png ? 'data:image/png;base64,' + data.png : data.unchanged ? current.src : undefined;
      if (queue.length && (!data.control?.mine || current.document_id !== data.document_id)) {
        queue.length = 0;
        setProblem(data.control?.mine ? 'stale_document' : 'lost_control');
      }
      current = { ...data, src };
      if (!data.control?.mine) owner = '';
      setFrame(current);
    };

    async function pump() {
      if (!alive || inFlight || (!visible() && !pending && !queue.length)) return;
      inFlight = true;
      window.clearTimeout(timer);
      let phase = 'poll';
      try {
        if (!open) {
          phase = 'open';
          const result = await browserAPI.open(agent, session, true);
          if (!alive) return;
          if (!result.ok) {
            const reason = result.error || '';
            if (/no module named .*playwright/i.test(reason)) throw new Error('missingBinding');
            if (/access (is )?denied|permission denied|eacces/i.test(reason)) throw new Error('accessDenied');
            if (/executable doesn't exist|playwright install/i.test(reason)) throw new Error('missingChromium');
            throw new Error('startFailed');
          }
          open = true;
        }
        if (queue.length && current.control?.mine) {
          phase = 'input';
          const { documentId, frameId, event } = queue.shift()!;
          const events = [event];
          // Combine consecutive committed text/key events. A click or navigation is
          // always a boundary and every batch retains the user's original document.
          const typing = (e: BrowserInput) => e.kind === 'text' || (e.kind === 'key' && e.key !== 'Enter');
          if (typing(event)) {
            while (events.length < 32 && queue[0]?.documentId === documentId && typing(queue[0].event)) {
              events.push(queue.shift()!.event);
            }
          }
          const data = await browserAPI.input(agent, session, owner, ++sequence, documentId, frameId, events);
          if (!alive) return;
          if (!data.ok) throw new Error(data.code || 'inputFailed');
          if (!data.refresh) {
            // A user may type before the click response arrives. Only rebase
            // queued typing onto the focus we just established, never a pointer.
            if (data.document_id === documentId &&
                (event.kind === 'click' || (event.kind === 'key' && event.key === 'Tab'))) {
              for (const item of queue) {
                if (item.documentId !== documentId || !typing(item.event)) break;
                item.frameId = data.frame_id;
              }
            }
            setProblem('');
            update(data);
            failures = 0;
            return;
          }
          force = true;
        } else if (pending) {
          phase = 'control';
          const op = pending;
          pending = null;
          if (op === 'take') owner ||= panelId();
          const result = await browserAPI.control(agent, session, owner, op);
          if (!alive) {
            if (op === 'take' && result.ok) detach();
            return;
          }
          if (!result.ok) throw new Error(result.code || 'actionFailed');
          if (op === 'release') owner = '';
          current = { ...result };
          // Control receipts carry no page data. Keep the last read-only
          // view until the first owned frame is ready. On release discard
          // the private frame immediately, even if the next poll fails.
          if (op === 'release') setFrame(current);
          setProblem('');
          force = true;
        }
        phase = 'poll';
        const known = force ? undefined : current.frame_id;
        force = false;
        const data = owner || known
          ? await browserAPI.frame(agent, session, known, owner || undefined)
          : await browserAPI.frame(agent, session);
        if (!alive) return;
        if (!data.ok) throw new Error('disconnected');
        update(data);
        if (failures) setProblem('');
        failures = 0;
      } catch (error) {
        if (!alive) return;
        queue.length = 0;
        pending = null;
        const code = error instanceof Error ? error.message : '';
        const specific = ['occupied', 'busy', 'stale_document', 'stale_target', 'stale_tab', 'invalid_url', 'lost_control', 'duplicate'];
        if (phase === 'poll' || phase === 'open') {
          failures++;
          if (failures >= 2) open = false;
          const known = ['missingBinding', 'missingChromium', 'accessDenied'].includes(code);
          setProblem(phase === 'open' ? (known ? code : 'startFailed') : 'disconnected');
          setFrame({ ...current, ok: false });
        } else {
          setProblem(specific.includes(code) ? code : phase === 'input' ? 'inputFailed' : 'actionFailed');
          force = true;
        }
      } finally {
        inFlight = false;
        if (alive) {
          if (!pending) {
            busy = false;
            setChanging(false);
          }
          if (!queue.length) setSending(false);
          const delay = failures ? Math.min(5000, 600 * 2 ** failures) : current.control?.mine ? 230 : 600;
          schedule(pending || queue.length || force ? 0 : delay);
        }
      }
    }

    function refresh() {
      force = true;
      if (!inFlight) void pump();
    }

    channel.current = {
      refresh,
      control(op) {
        if (busy) return;
        pending = op;
        busy = true;
        setChanging(true);
        void pump();
      },
      send(event, documentId, frameId) {
        if (busy || failures || !current.control?.mine || !documentId || documentId !== current.document_id) return;
        // A click or wheel carries its own position. Drop a superseded hover
        // so its screenshot cannot delay the gesture that followed it.
        if (queue.at(-1)?.event.kind === 'move') queue.pop();
        const prev = queue.at(-1);
        if (prev?.documentId === documentId && prev.event.kind === 'wheel' && event.kind === 'wheel') {
          prev.event.dx += event.dx;
          prev.event.dy += event.dy;
        } else {
          queue.push({ event, documentId, frameId });
        }
        if (event.kind !== 'move') setSending(true);
        if (!inFlight && (queue.length === 1 || event.kind !== 'move')) {
          schedule(event.kind === 'move' ? 45 : event.kind === 'text' ? 18 : 0);
        }
      },
    };
    let wasVisible = visible();
    const visibility = () => {
      const shown = visible();
      if (shown === wasVisible) return;
      wasVisible = shown;
      // Stop heartbeats while hidden. The agent stays paused until an explicit
      // handback. After the server lease lapses another panel can take over.
      if (shown) refresh();
      else if (!pending && !queue.length) window.clearTimeout(timer);
    };
    const observer = new MutationObserver(visibility);
    for (let node: HTMLElement | null = host.current; node; node = node.parentElement) {
      observer.observe(node, { attributes: true, attributeFilter: ['aria-hidden', 'hidden', 'class', 'style'] });
    }
    document.addEventListener('visibilitychange', visibility);
    window.addEventListener('pagehide', detach);
    void pump();
    return () => {
      alive = false;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', visibility);
      window.removeEventListener('pagehide', detach);
      observer.disconnect();
      channel.current = null;
      detach();
    };
  }, [agent, session, host]);

  return {
    frame, problem, changing, sending,
    refresh: () => channel.current?.refresh(),
    control: (op: Transfer) => channel.current?.control(op),
    send: (event: BrowserInput) => channel.current?.send(event, frame.document_id || '', frame.frame_id),
  };
}
