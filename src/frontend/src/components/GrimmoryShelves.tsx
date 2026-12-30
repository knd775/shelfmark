import { useRef, useState } from 'react';

import { useMountEffect } from '../hooks/useMountEffect';
import { withBasePath } from '../utils/basePath';
import { isRecord } from '../utils/objectHelpers';

interface ShelfSettings {
  enabled: boolean;
  linked?: boolean;
  username?: string;
  options?: { id: number; name: string }[];
  selected?: number[];
  waiting?: number;
  state?: string;
  challenge?: string;
  nonce?: string;
  url?: string;
}

function isShelfSettings(data: unknown): data is ShelfSettings {
  return (
    isRecord(data) &&
    typeof data.enabled === 'boolean' &&
    (data.url === undefined || (typeof data.url === 'string' && data.url.startsWith('https://'))) &&
    (data.options === undefined ||
      (Array.isArray(data.options) &&
        data.options.every(
          (s: unknown) => isRecord(s) && typeof s.name === 'string' && typeof s.id === 'number',
        ))) &&
    (data.selected === undefined ||
      (Array.isArray(data.selected) && data.selected.every(Number.isInteger)))
  );
}

export async function shelfRequest(action: string, selected?: number[]): Promise<ShelfSettings> {
  const response = await fetch(withBasePath('/api/grimmory/shelves'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Shelfmark': 'shelves' },
    body: JSON.stringify({ action, selected }),
  });
  if (!response.ok) throw new Error('Grimmory unavailable');
  const data: unknown = await response.json();
  if (!isShelfSettings(data)) throw new Error('Invalid shelf settings');
  return data;
}

const messages: Record<string, string> = {
  cancelled: 'Sign-in cancelled. Your account was not linked.',
  expired: 'Sign-in expired. Please try again.',
  'in-use':
    'This Grimmory account is already linked. Disconnect it in the other Shelfmark account first.',
  failed:
    'Could not verify your Grimmory sign-in. Start a new sign-in and use this browser throughout.',
};

export function GrimmoryShelves({ onClose, outcome }: { onClose: () => void; outcome: string }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [state, setState] = useState<ShelfSettings>();
  const [selected, setSelected] = useState<number[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [confirm, setConfirm] = useState(false);

  async function run(action: string) {
    setBusy(true);
    setError('');
    try {
      const result = await shelfRequest(action, selected);
      if (action === 'start') {
        if (!result.url) throw new Error('Sign-in unavailable');
        const form = document.createElement('form');
        form.method = 'post';
        form.action = result.url;
        for (const key of ['state', 'nonce', 'challenge'] as const) {
          const value = result[key];
          if (typeof value !== 'string') throw new Error('Invalid sign-in');
          const input = document.createElement('input');
          input.type = 'hidden';
          input.name = key;
          input.value = value;
          form.append(input);
        }
        document.body.append(form);
        form.submit();
        form.remove();
        return;
      }
      setState(result);
      setSelected((result.selected ?? []).filter((id) => result.options?.some((s) => s.id === id)));
      setConfirm(false);
      if (action === 'save') onClose();
    } catch {
      setError('Could not reach your shelves. Retry or disconnect and link again.');
    } finally {
      setBusy(false);
    }
  }

  useMountEffect(() => {
    dialog.current?.showModal();
    void run('load');
    if (Object.hasOwn(messages, outcome)) setError(messages[outcome]);
  });

  const primary = 'rounded-lg bg-emerald-700 px-4 py-2 font-medium text-white disabled:opacity-50';
  return (
    <dialog
      ref={dialog}
      onClose={onClose}
      aria-labelledby="shelf-title"
      className="m-auto max-h-[85dvh] w-[min(26rem,92vw)] overflow-y-auto rounded-xl bg-(--bg) p-6 text-sm text-(--text) shadow-xl backdrop:bg-black/50"
    >
      <div className="mb-4 flex items-center justify-between">
        <h2 id="shelf-title" className="text-lg font-semibold">
          Grimmory shelves
        </h2>
        <button type="button" aria-label="Close" className="px-2 text-xl" onClick={onClose}>
          ×
        </button>
      </div>
      <fieldset disabled={busy} className="space-y-4">
        {confirm && (
          <>
            <p>
              Disconnect Grimmory and cancel pending shelf assignments? Books already on your
              shelves will stay there.
            </p>
            <div className="flex justify-between">
              <button type="button" onClick={() => setConfirm(false)}>
                Cancel
              </button>
              <button type="button" className="text-red-500" onClick={() => void run('disconnect')}>
                Disconnect
              </button>
            </div>
          </>
        )}
        {!confirm && state?.linked && (
          <>
            <p>
              Add new imports requested by you to these private shelves for{' '}
              <strong>{state.username}</strong>. Leave all unchecked to turn this off.
            </p>
            {!state.options?.length && (
              <p>Create a private shelf in Grimmory, then reload this list.</p>
            )}
            {state.options?.map(({ id, name }) => (
              <label key={id} className="flex cursor-pointer items-center gap-3">
                <input
                  type="checkbox"
                  checked={selected.includes(id)}
                  className="size-4 accent-emerald-600"
                  onChange={(e) =>
                    setSelected(
                      e.target.checked
                        ? [...selected, id]
                        : selected.filter((value) => value !== id),
                    )
                  }
                />
                {name}
              </label>
            ))}
            {Boolean(state.waiting) && <p>Pending imports using this selection: {state.waiting}</p>}
            <div className="flex justify-between gap-4">
              <button type="button" onClick={() => void run('load')}>
                Reload
              </button>
              <button type="button" onClick={() => setConfirm(true)}>
                Disconnect
              </button>
              <button type="button" className={primary} onClick={() => void run('save')}>
                Save
              </button>
            </div>
          </>
        )}
        {!confirm && state && !state.linked && (
          <>
            <p>
              Automatically add new library imports to private shelves like Requested or Move.
              BookDrop items stay separate.
            </p>
            <p>
              Linking gives Shelfmark access to your Grimmory account and stores a renewable sign-in
              token on this server.
            </p>
            <button type="button" className={primary} onClick={() => void run('start')}>
              Link Grimmory
            </button>
          </>
        )}
        {busy && <p role="status">Contacting Grimmory…</p>}
        {error && <p role="alert">{error}</p>}
        {error && !confirm && !state && (
          <div className="flex justify-between">
            <button type="button" onClick={() => void run('load')}>
              Reload settings
            </button>
            <button type="button" onClick={() => setConfirm(true)}>
              Disconnect
            </button>
          </div>
        )}
      </fieldset>
    </dialog>
  );
}
