import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react';
import type { ChangeEvent, DragEvent } from 'react';
import { flushSync } from 'react-dom';
import qrcode from 'qrcode-generator';
import './app.css';
import { mountAmbientField } from './ambientField';
import {
  activatePrototypeTransfer,
  dismissPrototypeSender,
  getPrototypeReceiverExpiry,
  readPrototypeTransfer,
  SAMPLE_DURATION,
  SAMPLE_EXPIRY_PARAM,
} from './prototypeExpiry';

type Theme = 'light' | 'dark';
type ThemeControls = { theme: Theme; onToggleTheme: () => void };

const THEME_KEY = 'droplink-theme';
const SAMPLE_CODE = 'SAMPLE';

function initialTheme(): Theme {
  try {
    return localStorage.getItem(THEME_KEY) === 'light' ? 'light' : 'dark';
  } catch {
    return 'dark';
  }
}

type TransferMode = 'send' | 'receive';
type DeviceHint = 'pc' | 'phone' | 'unknown';

const DEVICE_QUERIES = [
  '(pointer: fine)',
  '(pointer: coarse) and (max-width: 720px)',
];

function getDeviceHint(): DeviceHint {
  if (/iPhone|iPod|Android.*Mobile|Windows Phone/i.test(navigator.userAgent)) {
    return 'phone';
  }
  if (window.matchMedia?.(DEVICE_QUERIES[0]).matches) return 'pc';
  if (window.matchMedia?.(DEVICE_QUERIES[1]).matches) return 'phone';
  return 'unknown';
}

function subscribeDeviceHint(onChange: () => void) {
  const queries = DEVICE_QUERIES.map((query) => window.matchMedia?.(query));
  queries.forEach((query) => query?.addEventListener('change', onChange));
  return () =>
    queries.forEach((query) => query?.removeEventListener('change', onChange));
}

function Icon({
  name,
}: {
  name: 'upload' | 'share' | 'download' | 'sun' | 'moon' | 'folder' | 'search';
}) {
  const paths = {
    upload: 'M6 3h8l4 4v14H6z M14 3v5h4M12 17v-6m-3 3 3-3 3 3',
    share:
      'M3 3h6v6H3z M15 3h6v6h-6z M3 15h6v6H3z M13 13h4v4h4v4h-4m4-8v1m-8 6v1',
    download: 'M12 3v12m-4-4 4 4 4-4M4 16v4h16v-4',
    sun: 'M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M19 5l-1.5 1.5m-11 11L5 19M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z',
    moon: 'M20 15A8 8 0 0 1 9 4a8 8 0 1 0 11 11Z',
    folder: 'M3 19V5h6l2 3h10v2M3 19l3-9h16l-3 9Z',
    search: 'M21 21l-5-5m2-5a7 7 0 1 1-14 0 7 7 0 0 1 14 0Z',
  };
  return (
    <svg
      viewBox="0 0 24 24"
      width="20"
      height="20"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={paths[name]} />
    </svg>
  );
}

function SocialIcon({ platform }: { platform: 'github' | 'linkedin' }) {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden="true"
    >
      {platform === 'github' ? (
        <path d="M12 2a10 10 0 0 0-3.16 19.49c.5.09.68-.22.68-.48v-1.86c-2.78.6-3.36-1.18-3.36-1.18-.46-1.16-1.11-1.47-1.11-1.47-.91-.62.07-.61.07-.61 1 .07 1.53 1.03 1.53 1.03.89 1.53 2.34 1.09 2.91.83.09-.65.35-1.09.63-1.34-2.22-.25-4.56-1.11-4.56-4.94 0-1.09.39-1.98 1.03-2.68-.1-.25-.45-1.27.1-2.64 0 0 .84-.27 2.75 1.02A9.6 9.6 0 0 1 12 6.83c.85 0 1.71.11 2.51.34 1.91-1.29 2.75-1.02 2.75-1.02.55 1.37.2 2.39.1 2.64.64.7 1.03 1.59 1.03 2.68 0 3.84-2.34 4.68-4.57 4.93.36.31.68.92.68 1.85v2.76c0 .26.18.58.69.48A10 10 0 0 0 12 2Z" />
      ) : (
        <path
          fillRule="evenodd"
          d="M4 3h16a1 1 0 0 1 1 1v16a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1Zm2.5 7v7.5h2.4V10Zm1.2-3.7a1.4 1.4 0 1 0 0 2.8 1.4 1.4 0 0 0 0-2.8Zm2.9 3.7v7.5H13v-4c0-1.1.6-1.6 1.3-1.6s1.2.5 1.2 1.6v4h2.4v-4.7c0-1.9-1.1-3-2.7-3-.9 0-1.7.4-2.2 1.1V10Z"
        />
      )}
    </svg>
  );
}

function AmbientField({ motionEnabled }: { motionEnabled: boolean }) {
  const field = useRef<HTMLDivElement>(null);
  const points = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    if (motionEnabled && field.current && points.current) {
      return mountAmbientField(field.current, points.current);
    }
  }, [motionEnabled]);

  return (
    <div className="ambient-field" ref={field} aria-hidden="true">
      <span className="ambient-particles" />
      <canvas className="ambient-points" ref={points} />
    </div>
  );
}

function DeviceHandoff() {
  return (
    <div className="hero-direction">
      <svg
        className="hero-devices"
        viewBox="0 0 258 64"
        fill="none"
        aria-hidden="true"
      >
        <rect
          className="device-screen device-pc"
          x="10"
          y="10"
          width="66"
          height="43"
          rx="4"
        />
        <path
          className="device-pc-line"
          d="M10 53 4 58v2h78v-2l-6-5M35 55h16"
        />
        <path className="handoff-forward" d="M102 25h57m-8-7 8 7-8 7" />
        <path className="handoff-return" d="M159 41h-57m8-7-8 7 8 7" />
        <rect
          className="device-screen device-phone"
          x="195"
          y="5"
          width="32"
          height="55"
          rx="5"
        />
        <path className="device-phone-line" d="M205 52h12" />
      </svg>
      <h1 aria-label="PC ⇄ PHONE">
        <span className="hero-pc">PC</span>{' '}
        <span className="hero-exchange" aria-hidden="true">
          ⇄
        </span>{' '}
        <span className="hero-phone">PHONE</span>
      </h1>
    </div>
  );
}

const MAX_FILES = 10;
const MAX_BYTES = 50 * 1024 * 1024;
const CODE_RE = /^[A-HJ-NP-Z2-9]{6}$/;
type Item = { file: File; key: string; name: string };
type Rejection = { id: string; name: string; reason: string };
type DemoState =
  | 'editing'
  | 'ready'
  | 'connected'
  | 'expiring'
  | 'expired'
  | 'deleted'
  | 'failed'
  | 'cancelled'
  | 'preview';

function formatSize(bytes: number) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}
function safeName(value: string) {
  return value.normalize('NFC').replace(/[\u202A-\u202E\u2066-\u2069]/g, '␣');
}
function fileKey(file: File) {
  return `${file.name}\0${file.size}\0${file.lastModified}`;
}
function App() {
  const [theme, setTheme] = useState(initialTheme);
  function toggleTheme() {
    const nextTheme = theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.themeTransition = '';
    setTheme(nextTheme);
    try {
      localStorage.setItem(THEME_KEY, nextTheme);
    } catch {
      // The current theme still works without storage.
    }
  }
  const themeControls = { theme, onToggleTheme: toggleTheme };
  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);
  const path = window.location.pathname;
  const receiver = path === '/receive' || path.startsWith('/t/');
  const direct = path.startsWith('/t/');
  const [systemPrefersReducedMotion, setSystemPrefersReducedMotion] = useState(
    () =>
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches,
  );
  const [motionOverride, setMotionOverride] = useState<boolean | null>(null);
  const motionEnabled = motionOverride ?? !systemPrefersReducedMotion;

  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return;
    const preference = window.matchMedia('(prefers-reduced-motion: reduce)');
    const updatePreference = (event: MediaQueryListEvent) =>
      setSystemPrefersReducedMotion(event.matches);
    preference.addEventListener('change', updatePreference);
    return () => preference.removeEventListener('change', updatePreference);
  }, []);

  const toggleMotion = () => setMotionOverride(!motionEnabled);

  return receiver ? (
    <Receiver
      {...themeControls}
      directCode={direct ? path.split('/')[2]?.toUpperCase() : undefined}
      motionEnabled={motionEnabled}
      onToggleMotion={toggleMotion}
    />
  ) : (
    <Sender
      {...themeControls}
      motionEnabled={motionEnabled}
      onToggleMotion={toggleMotion}
    />
  );
}

function PrototypeFooter({
  motionEnabled,
  onToggleMotion,
}: {
  motionEnabled: boolean;
  onToggleMotion: () => void;
}) {
  return (
    <footer className="prototype-footer">
      <span>PROTOTYPE · SAMPLE DATA ON THIS SCREEN</span>
      {import.meta.env.DEV && (
        <button
          className="motion-toggle"
          type="button"
          aria-pressed={motionEnabled}
          onClick={onToggleMotion}
        >
          MOTION: {motionEnabled ? 'ON' : 'OFF'}
        </button>
      )}
    </footer>
  );
}

function Header({
  active,
  theme,
  onToggleTheme,
}: ThemeControls & { active: TransferMode }) {
  const exploreMenu = useRef<HTMLDivElement>(null);
  const exploreTrigger = useRef<HTMLButtonElement>(null);
  const [exploreOpen, setExploreOpen] = useState(false);
  const closeExploreMenu = () => setExploreOpen(false);
  useEffect(() => {
    function dismiss(event: PointerEvent) {
      if (
        event.target instanceof Node &&
        !exploreMenu.current?.contains(event.target)
      )
        setExploreOpen(false);
    }
    document.addEventListener('pointerdown', dismiss);
    return () => document.removeEventListener('pointerdown', dismiss);
  }, []);

  return (
    <header className="site-header">
      <div className="header page-width">
        <a className="brand" href="/send" aria-label="DropLink home">
          <span className="brand-mark" aria-hidden="true">
            ↗
          </span>
          droplink
        </a>
        <nav className="mode-nav" aria-label="Transfer mode">
          <a href="/send" aria-current={active === 'send' ? 'page' : undefined}>
            Send
          </a>
          <a
            href="/receive"
            aria-current={active === 'receive' ? 'page' : undefined}
          >
            Receive
          </a>
        </nav>
        <div className="header-actions">
          <div
            className="explore-menu"
            ref={exploreMenu}
            data-open={exploreOpen}
            onKeyDown={(event) => {
              if (event.key === 'Escape' && exploreOpen) {
                closeExploreMenu();
                exploreTrigger.current?.focus();
              }
            }}
          >
            <button
              type="button"
              className="explore-trigger"
              ref={exploreTrigger}
              aria-expanded={exploreOpen}
              aria-controls="explore-panel"
              onClick={() => setExploreOpen((open) => !open)}
            >
              Explore
              <svg
                width="14"
                height="14"
                viewBox="0 0 16 16"
                fill="none"
                aria-hidden="true"
              >
                <path
                  d="m4.5 6.5 3.5 3.5 3.5-3.5"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
            </button>
            <nav
              className="explore-panel"
              id="explore-panel"
              aria-label="Explore"
              inert={!exploreOpen}
            >
              <a
                href="https://github.com/iamsaintzeno"
                target="_blank"
                rel="noopener noreferrer"
                onClick={closeExploreMenu}
              >
                <SocialIcon platform="github" /> GitHub{' '}
                <span className="external-mark" aria-hidden="true">
                  ↗
                </span>
              </a>
              <a
                href="https://www.linkedin.com/in/rushikesh-surose-44a651391/"
                target="_blank"
                rel="noopener noreferrer"
                onClick={closeExploreMenu}
              >
                <SocialIcon platform="linkedin" /> LinkedIn{' '}
                <span className="external-mark" aria-hidden="true">
                  ↗
                </span>
              </a>
            </nav>
          </div>
          <button
            className="theme-toggle"
            onClick={onToggleTheme}
            aria-label={
              theme === 'dark'
                ? 'Switch to light theme'
                : 'Switch to dark theme'
            }
          >
            <Icon key={theme} name={theme === 'dark' ? 'sun' : 'moon'} />
          </button>
        </div>
      </div>
    </header>
  );
}
function Rail({
  onSelect,
  receiver = false,
}: {
  onSelect: (state: string) => void;
  receiver?: boolean;
}) {
  const states = receiver
    ? ['Entry', 'SAMPLE list', 'Not found', 'Expired']
    : [
        'Empty',
        'Selected',
        'Full',
        'Rejected',
        'Uploading preview',
        'Failed',
        'Cancelled',
        'Ready',
        'Connected',
        'Expiring',
        'Expired',
        'Deleted',
      ];
  return (
    <nav className="prototype-rail" aria-label="Prototype state controls">
      <span>PROTOTYPE · STATE ▸</span>
      {states.map((s) => (
        <button key={s} onClick={() => onSelect(s)}>
          {s}
        </button>
      ))}
    </nav>
  );
}

function Sender({
  motionEnabled,
  onToggleMotion,
  ...themeControls
}: ThemeControls & {
  motionEnabled: boolean;
  onToggleMotion: () => void;
}) {
  const [files, setFiles] = useState<Item[]>([]);
  const [rejects, setRejects] = useState<Rejection[]>([]);
  const [restored] = useState(readPrototypeTransfer);
  const [expiresAt, setExpiresAt] = useState(
    restored?.showSender ? restored.expiresAt : 0,
  );
  const [state, setState] = useState<DemoState>(() => {
    if (!restored?.showSender) return 'editing';
    return restored.expiresAt > Date.now() ? 'ready' : 'expired';
  });
  const [drag, setDrag] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [notice, setNotice] = useState('');
  const input = useRef<HTMLInputElement>(null);
  const chooseButton = useRef<HTMLButtonElement>(null);
  const used = files.reduce((n, item) => n + item.file.size, 0);
  const locked = files.length >= MAX_FILES || used >= MAX_BYTES;
  const ready = [
    'ready',
    'connected',
    'expiring',
    'expired',
    'deleted',
  ].includes(state);

  useEffect(() => {
    document.title = '[Prototype] DropLink — Send';
  }, []);
  useEffect(() => {
    const over = (event: globalThis.DragEvent) => {
      if (event.dataTransfer?.types.includes('Files')) {
        event.preventDefault();
        setDrag(true);
      }
    };
    const leave = (event: globalThis.DragEvent) => {
      if (event.relatedTarget === null) setDrag(false);
    };
    const drop = (event: globalThis.DragEvent) => {
      if (event.dataTransfer?.types.includes('Files')) event.preventDefault();
      setDrag(false);
    };
    window.addEventListener('dragover', over);
    window.addEventListener('dragleave', leave);
    window.addEventListener('drop', drop);
    return () => {
      window.removeEventListener('dragover', over);
      window.removeEventListener('dragleave', leave);
      window.removeEventListener('drop', drop);
    };
  }, []);

  function addFiles(incoming: File[], folders: boolean[] = []) {
    const next = [...files];
    const batch: Rejection[] = [];
    let added = 0;
    incoming.forEach((file, index) => {
      let reason = '';
      if (
        folders[index] ||
        (
          file as File & { webkitRelativePath?: string }
        ).webkitRelativePath?.includes('/')
      )
        reason = "Folders aren't supported. Add the files inside.";
      else if (file.size === 0) reason = 'Empty file. Not added.';
      else if (next.some((item) => item.key === fileKey(file)))
        reason = 'Already in this transfer.';
      else if (next.length >= MAX_FILES)
        reason = 'Link is full. 10 of 10 files.';
      else if (file.size > MAX_BYTES) reason = 'Larger than 50 MiB. Not added.';
      else if (
        next.reduce((n, item) => n + item.file.size, 0) + file.size >
        MAX_BYTES
      )
        reason = `Would exceed 50 MiB total. ${formatSize(Math.max(0, MAX_BYTES - next.reduce((n, item) => n + item.file.size, 0)))} left.`;
      if (reason)
        batch.push({
          id: crypto.randomUUID(),
          name: safeName(file.name),
          reason,
        });
      else {
        next.push({ file, key: fileKey(file), name: safeName(file.name) });
        added++;
      }
    });
    setFiles(next);
    setRejects(batch);
    setExpanded(false);
    setState('editing');
    if (incoming.length)
      setNotice(
        `${added} file${added === 1 ? '' : 's'} added. ${batch.length} not added${batch.length ? `: ${batch.map((r) => r.reason).join(' ')}` : ''}`,
      );
  }
  function pickerChange(event: ChangeEvent<HTMLInputElement>) {
    addFiles(Array.from(event.target.files || []));
    event.target.value = '';
  }
  function stageDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDrag(false);
    const entries = Array.from(event.dataTransfer.items || [])
      .filter((item) => item.kind === 'file')
      .map((item) => item.webkitGetAsEntry?.());
    const folderFlags = entries.map((entry) => !!entry?.isDirectory);
    addFiles(Array.from(event.dataTransfer.files), folderFlags);
  }
  function remove(index: number) {
    const update = () => {
      flushSync(() => {
        setFiles((previous) => previous.filter((_, i) => i !== index));
        setState('editing');
      });
      const buttons = document.querySelectorAll<HTMLButtonElement>(
        '.manifest .remove-file',
      );
      (
        buttons[Math.min(index, buttons.length - 1)] ?? chooseButton.current
      )?.focus();
    };
    if (motionEnabled && document.startViewTransition) {
      document.startViewTransition(update);
    } else {
      update();
    }
  }

  useEffect(() => {
    if (state !== 'preview') return;
    const timer = window.setTimeout(() => {
      setExpiresAt(activatePrototypeTransfer());
      setState('ready');
    }, 1100);
    return () => window.clearTimeout(timer);
  }, [state]);

  function addSamples() {
    addFiles(
      Array.from(
        { length: 3 },
        (_, i) =>
          new File(
            ['DropLink prototype sample.'],
            'sample-' + (i + 1) + '.txt',
            { lastModified: 1 },
          ),
      ),
    );
  }

  function setRailState(value: string) {
    setNotice('');
    if (value === 'Selected') {
      setFiles(
        Array.from({ length: 3 }, (_, i) => {
          const file = new File(
            [new Uint8Array((i + 1) * 1024 * 1024)],
            `document-${i + 1}.pdf`,
            { lastModified: 1 },
          );
          return { file, key: fileKey(file), name: file.name };
        }),
      );
      setRejects([]);
      setState('editing');
    } else if (value === 'Full') {
      setFiles(
        Array.from({ length: 10 }, (_, i) => {
          const file = new File(
            [new Uint8Array(1024)],
            `sample-${String(i + 1).padStart(2, '0')}.pdf`,
            { lastModified: 2 },
          );
          return { file, key: fileKey(file), name: file.name };
        }),
      );
      setRejects([]);
      setState('editing');
    } else if (value === 'Rejected') {
      const file = new File([new Uint8Array(1024)], 'sample.pdf');
      setFiles([{ file, key: fileKey(file), name: file.name }]);
      setRejects([
        {
          id: crypto.randomUUID(),
          name: 'large-video.mov',
          reason: 'Larger than 50 MiB. Not added.',
        },
      ]);
      setState('editing');
    } else if (value === 'Empty') {
      setFiles([]);
      setRejects([]);
      setState('editing');
    } else if (
      value === 'Ready' ||
      value === 'Expiring' ||
      value === 'Connected'
    ) {
      if (value !== 'Connected' || expiresAt <= Date.now()) {
        setExpiresAt(
          activatePrototypeTransfer(
            value === 'Expiring' ? 240 : SAMPLE_DURATION,
          ),
        );
      }
      setState(
        value === 'Connected'
          ? 'connected'
          : value === 'Expiring'
            ? 'expiring'
            : 'ready',
      );
    } else {
      const states: Record<string, DemoState> = {
        'Uploading preview': 'preview',
        Cancelled: 'cancelled',
        Failed: 'failed',
        Expired: 'expired',
        Deleted: 'deleted',
      };
      setState(states[value] ?? 'editing');
    }
  }

  return (
    <div className={`sender-shell ${motionEnabled ? '' : 'motion-disabled'}`}>
      <div className="product-frame">
        <Header active="send" {...themeControls} />
        <main
          className={`send-layout page-width ${ready ? 'is-ready' : files.length ? 'has-files' : 'is-empty'}`}
        >
          <AmbientField motionEnabled={motionEnabled} />
          {ready ? (
            <ReadyView
              key={state}
              state={state}
              files={files}
              expiresAt={expiresAt}
              onExpire={() => setState('expired')}
              onDelete={() => {
                dismissPrototypeSender();
                setState('deleted');
              }}
              reset={() => {
                dismissPrototypeSender();
                setFiles([]);
                setRejects([]);
                setState('editing');
              }}
            />
          ) : (
            <>
              <div className="send-workspace">
                <div className="send-aside">
                  {files.length > 0 ? (
                    <>
                      <h1 className="compact-title">
                        <span className="hero-pc">PC</span>{' '}
                        <span className="hero-exchange">⇄</span>{' '}
                        <span className="hero-phone">PHONE</span>
                      </h1>
                      <Manifest
                        files={files}
                        remove={remove}
                        locked={state === 'preview'}
                        clear={() => {
                          setFiles([]);
                          setRejects([]);
                          setNotice('');
                          setState('editing');
                        }}
                        create={() => setState('preview')}
                      />
                    </>
                  ) : (
                    <div className="send-intro">
                      <DeviceHandoff />
                      <p>Send files. No account required.</p>
                      <ul className="spec-legend" aria-label="Transfer limits">
                        <li>10 files max</li>
                        <li>50 MiB total</li>
                        <li>2-hour access</li>
                      </ul>
                    </div>
                  )}
                </div>
                <section className="stage-column" aria-label="File selection">
                  <div
                    className={`stage ${drag && !locked && state !== 'preview' ? 'dragging' : ''}`}
                    onDragOver={(event) => {
                      if (event.dataTransfer.types.includes('Files'))
                        event.preventDefault();
                    }}
                    onDrop={state === 'preview' ? undefined : stageDrop}
                  >
                    <Capacity count={files.length} used={used} />
                    <div className="stage-drawing">
                      <div
                        className={`drop-copy ${state === 'preview' ? 'drop-copy-preview' : ''}`}
                      >
                        <h2>
                          {state === 'preview' ? (
                            'Preparing sample transfer'
                          ) : locked ? (
                            'Link is full'
                          ) : drag ? (
                            'Release to add files'
                          ) : files.length ? (
                            'Add more files'
                          ) : (
                            <>
                              <span className="desktop-copy">
                                Drop files here to send
                              </span>
                              <span className="mobile-copy">
                                Select files to send
                              </span>
                            </>
                          )}
                        </h2>
                        <p id="choose-note">
                          Up to 10 files · 50 MiB total · 2-hour expiry
                        </p>
                        <div className="stage-actions">
                          {state === 'preview' ? (
                            <button
                              className="outline-button"
                              onClick={() => setState('cancelled')}
                            >
                              Cancel preview
                            </button>
                          ) : (
                            <>
                              <button
                                className="primary-button choose"
                                ref={chooseButton}
                                aria-describedby="choose-note"
                                aria-disabled={locked}
                                onClick={() =>
                                  locked
                                    ? setNotice(
                                        'Link is full. Remove a file to add another.',
                                      )
                                    : input.current?.click()
                                }
                              >
                                <Icon name="folder" />{' '}
                                {files.length
                                  ? 'Choose more files'
                                  : 'Choose files'}
                              </button>
                              {import.meta.env.DEV && !files.length && (
                                <button
                                  className="text-button sample-action"
                                  onClick={addSamples}
                                >
                                  <span aria-hidden="true">＋</span> Add sample
                                  files
                                </button>
                              )}
                            </>
                          )}
                        </div>
                      </div>
                      <p className="local-note">
                        Prototype · Files stay in this browser.
                      </p>
                    </div>
                    <input
                      ref={input}
                      type="file"
                      multiple
                      hidden
                      onChange={pickerChange}
                    />
                  </div>
                  {state === 'preview' && (
                    <p className="state-preview" role="status">
                      Upload preview · No files are uploaded.
                    </p>
                  )}
                  {state === 'cancelled' && (
                    <p className="state-preview" role="status">
                      Sample transfer cancelled. Your files are still selected.
                    </p>
                  )}
                  {state === 'failed' && (
                    <p className="state-preview is-error" role="status">
                      Sample error · Couldn’t create the link. Try again. Your
                      files are still selected.
                    </p>
                  )}
                  {rejects.length > 0 && (
                    <div className="rejection-tray">
                      <div className="tray-head">
                        <strong>Not added · {rejects.length}</strong>
                        <button
                          className="text-button"
                          onClick={() => setRejects([])}
                        >
                          Dismiss all
                        </button>
                      </div>
                      {rejects
                        .slice(0, expanded ? undefined : 5)
                        .map((item) => (
                          <div className="rejection-row" key={item.id}>
                            <div>
                              <strong title={item.name}>{item.name}</strong>
                              <span>{item.reason}</span>
                            </div>
                            <button
                              className="icon-button"
                              aria-label={`Dismiss ${item.name}`}
                              onClick={() =>
                                setRejects((current) =>
                                  current.filter(
                                    (rejection) => rejection.id !== item.id,
                                  ),
                                )
                              }
                            >
                              ×
                            </button>
                          </div>
                        ))}
                      {rejects.length > 5 && (
                        <button
                          className="text-button"
                          onClick={() => setExpanded(!expanded)}
                        >
                          {expanded
                            ? 'Show less'
                            : `+${rejects.length - 5} more`}
                        </button>
                      )}
                    </div>
                  )}
                  {notice && (
                    <p className="inline-notice" role="status">
                      {notice}
                    </p>
                  )}
                </section>
              </div>
            </>
          )}
        </main>
        <LandingDetails mode="send" motionEnabled={motionEnabled} />
        <PrototypeFooter
          motionEnabled={motionEnabled}
          onToggleMotion={onToggleMotion}
        />
      </div>
      {import.meta.env.DEV && <Rail onSelect={setRailState} />}
    </div>
  );
}

function LandingDetails({
  mode,
  motionEnabled,
}: {
  mode: TransferMode;
  motionEnabled: boolean;
}) {
  const section = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (
      !motionEnabled ||
      typeof IntersectionObserver !== 'function' ||
      !section.current
    )
      return;
    const targets =
      section.current.querySelectorAll<HTMLElement>('[data-reveal]');
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          entry.target.setAttribute('data-reveal', 'shown');
          observer.unobserve(entry.target);
        }
      },
      { threshold: 0.14 },
    );
    targets.forEach((target) => {
      target.dataset.reveal = 'pending';
      observer.observe(target);
    });
    return () => {
      observer.disconnect();
      targets.forEach((target) => {
        target.dataset.reveal = '';
      });
    };
  }, [motionEnabled]);
  const [activeStep, setActiveStep] = useState<number | null>(null);
  const steps = [
    { title: 'Upload', description: 'Select the files you want to send.' },
    {
      title: 'Share',
      description: 'Show the transfer code or QR on the sending device.',
    },
    {
      title: 'Receive',
      description: 'Open the transfer and download the files.',
    },
  ];
  return (
    <div className="landing-details page-width" ref={section}>
      <section
        className="workflow"
        aria-labelledby="workflow-title"
        aria-describedby="workflow-note"
      >
        <div className="workflow-heading" data-reveal="">
          <h2 id="workflow-title">How DropLink works</h2>
          <p id="workflow-note">Try the steps with an example file.</p>
        </div>
        <ol>
          {steps.map(({ title, description }, index) => (
            <li key={title} data-reveal="">
              <button
                type="button"
                className="workflow-card"
                aria-pressed={activeStep === index}
                aria-label={title}
                aria-describedby={`workflow-description-${index}`}
                onClick={() => setActiveStep(index)}
              >
                <span className="workflow-title">
                  {title}
                  <span className="workflow-arrow" aria-hidden="true">
                    ↗
                  </span>
                </span>
                <span
                  className={`workflow-preview workflow-preview-${index + 1}`}
                  aria-hidden="true"
                >
                  {index === 0 && (
                    <span className="demo-file">
                      <Icon name="upload" />
                      <span>
                        Notes.pdf
                        <small>
                          {activeStep === 0 ? 'Selected' : 'PDF · 24 KiB'}
                        </small>
                      </span>
                      <span className="demo-select">
                        {activeStep === 0 ? '✓' : '+'}
                      </span>
                    </span>
                  )}
                  {index === 1 && (
                    <span className="demo-code">
                      <span className="demo-code-tiles">
                        {Array.from(
                          activeStep === 1 ? '7KM2PX' : '······',
                          (character, slot) => (
                            <span key={slot}>{character}</span>
                          ),
                        )}
                      </span>
                      <Icon name="share" />
                    </span>
                  )}
                  {index === 2 && (
                    <span className="demo-file demo-download">
                      <span>
                        Notes.pdf
                        <small>
                          {activeStep === 2
                            ? 'Example saved'
                            : 'Ready to download'}
                        </small>
                      </span>
                      <Icon name="download" />
                    </span>
                  )}
                </span>
                <span
                  className="workflow-description"
                  id={`workflow-description-${index}`}
                >
                  {description}
                </span>
              </button>
            </li>
          ))}
        </ol>
      </section>
      <TransferTrace mode={mode} />
      <GitHubSupport motionEnabled={motionEnabled} />
    </div>
  );
}

function TraceDeviceStatus({
  source,
  x,
  y,
  compact = false,
}: {
  source: boolean;
  x: number;
  y: number;
  compact?: boolean;
}) {
  return (
    <g transform={`translate(${x} ${y})`}>
      {source ? (
        <g className="trace-file">
          <rect
            x={compact ? -16 : -37.5}
            y="-16"
            width={compact ? 32 : 75}
            height="32"
            rx="5"
          />
          <path
            d={
              compact
                ? 'M-6-10h8l5 5v15H-6Zm8 0v6h5'
                : 'M-25-9h8l5 5V9h-13Zm8 0v6h5m8 0h27M-4 3h16'
            }
          />
        </g>
      ) : (
        <g className="trace-received">
          <circle r="16" />
          <path d="m-7 0 5 5 9-10" />
        </g>
      )}
    </g>
  );
}

function TransferTrace({ mode }: { mode: TransferMode }) {
  const device = useSyncExternalStore(subscribeDeviceHint, getDeviceHint);
  const neutral = device === 'unknown';
  const reverse =
    !neutral && (mode === 'send' ? device === 'phone' : device === 'pc');
  const from = reverse ? 'phone' : 'PC';
  const to = reverse ? 'PC' : 'phone';

  return (
    <section
      className={`transfer-trace ${neutral ? 'trace-neutral' : reverse ? 'trace-reverse' : 'trace-forward'}`}
      aria-labelledby="transfer-trace-title"
    >
      <figure className="trace-frame" data-reveal="">
        <figcaption>
          <h2 id="transfer-trace-title">
            {neutral ? 'Between devices' : `From ${from} to ${to}`}
          </h2>
          <p>
            {neutral
              ? 'Files can move in either direction.'
              : 'Follow an example file from selection to download.'}
          </p>
        </figcaption>
        <svg
          className="trace-diagram"
          viewBox="0 0 720 176"
          fill="none"
          aria-hidden="true"
        >
          <g className="trace-device trace-pc">
            <rect x="35" y="36" width="145" height="91" rx="8" />
            <path d="M35 127 22 138v4h171v-4l-13-11M95 135h26" />
            <path className="trace-screen-line" d="M52 56h110M52 113h110" />
            {!neutral && (
              <TraceDeviceStatus source={!reverse} x={107.5} y={84} />
            )}
          </g>
          <path className="trace-rail" d="M193 87H580" />
          {neutral ? (
            <path
              className="trace-arrow"
              d="M343 79h86m-5-5 5 5-5 5M429 95h-86m5-5-5 5 5 5"
            />
          ) : (
            <>
              <path
                className="trace-signal"
                d={reverse ? 'M580 87H193' : 'M193 87H580'}
                pathLength="1"
              />
              <circle
                className="trace-node"
                cx={reverse ? 558 : 212}
                cy="87"
                r="3"
              />
              <circle
                className="trace-node trace-midpoint"
                cx="386"
                cy="87"
                r="4"
              />
              <path
                className="trace-arrow trace-destination"
                d={reverse ? 'm213 81-6 6 6 6' : 'm557 81 6 6-6 6'}
              />
              <g className="trace-packet">
                <rect x="374" y="75" width="24" height="24" rx="6" />
                <path d="M382 81h7l4 4v8h-11Zm7 0v5h4" />
              </g>
            </>
          )}
          <g className="trace-device trace-phone">
            <rect x="581" y="19" width="72" height="132" rx="12" />
            <path className="trace-screen-line" d="M601 30h32m-26 108h20" />
            {!neutral && (
              <TraceDeviceStatus source={reverse} x={617} y={86} compact />
            )}
          </g>
        </svg>
        <div className="trace-steps" aria-label="Illustrated transfer stages">
          <span className="trace-label-send">
            {neutral ? '1. Select files' : `1. Select on ${from}`}
          </span>
          <span className="trace-label-share">2. Share code</span>
          <span className="trace-label-receive">
            {neutral ? '3. Open the transfer' : `3. Receive on ${to}`}
          </span>
        </div>
      </figure>
    </section>
  );
}

const GITHUB_PUNCHLINE = 'exactly when it expires.';
const GITHUB_COPY =
  "She didn't choose you. At least choose to star us on GitHub.";

function GitHubSupport({ motionEnabled }: { motionEnabled: boolean }) {
  const card = useRef<HTMLDivElement>(null);
  const played = useRef(false);

  useEffect(() => {
    const element = card.current;
    if (
      !element ||
      played.current ||
      !motionEnabled ||
      typeof IntersectionObserver !== 'function'
    )
      return;

    function finish() {
      played.current = true;
      element?.removeAttribute('data-support-motion');
      observer.disconnect();
    }

    const observer = new IntersectionObserver(
      ([entry]) => {
        if (
          entry.intersectionRatio >= 0.22 &&
          !played.current &&
          !document.hidden
        ) {
          played.current = true;
          element.dataset.supportMotion = 'playing';
        } else if (played.current && !entry.isIntersecting) {
          finish();
        }
      },
      { threshold: [0, 0.22] },
    );

    function onAnimationEnd(event: AnimationEvent) {
      if (event.animationName === 'github-sweep') finish();
    }

    function onVisibilityChange() {
      if (document.hidden && played.current) finish();
    }

    element.dataset.supportMotion = 'waiting';
    observer.observe(element);
    element.addEventListener('focusin', finish);
    element.addEventListener('animationend', onAnimationEnd);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      observer.disconnect();
      element.removeAttribute('data-support-motion');
      element.removeEventListener('focusin', finish);
      element.removeEventListener('animationend', onAnimationEnd);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [motionEnabled]);

  return (
    <section className="github-support" aria-label="Support DropLink">
      <div className="github-support-card" ref={card}>
        <h2 className="github-support-headline">
          Unlike your situationship, DropLink tells you{' '}
          <span className="github-punchline">{GITHUB_PUNCHLINE}</span>
        </h2>
        <p className="github-support-copy">{GITHUB_COPY}</p>
        <a
          className="primary-button github-star"
          href="https://github.com/iamsaintzeno/DropLink"
          target="_blank"
          rel="noopener noreferrer"
        >
          <svg
            className="github-star-icon"
            width="18"
            height="18"
            viewBox="0 0 24 24"
            aria-hidden="true"
          >
            <path d="m12 2.8 2.8 5.75 6.35.93-4.6 4.47 1.09 6.32L12 17.28l-5.64 2.99 1.09-6.32-4.6-4.47 6.35-.93L12 2.8Z" />
          </svg>
          Star us on GitHub
          <span className="github-shimmer" aria-hidden="true" />
        </a>
      </div>
    </section>
  );
}

function Capacity({ count, used }: { count: number; used: number }) {
  const full = count === MAX_FILES || used === MAX_BYTES;
  return (
    <div className="capacity-strip" aria-label="Transfer capacity">
      <div className="slot-meter">
        <span>
          {count} of {MAX_FILES} file slots used{full && ' · Full'}
        </span>
        <span className="slot-dots" aria-hidden="true">
          {Array.from({ length: MAX_FILES }, (_, index) => (
            <i key={index} className={index < count ? 'filled' : ''} />
          ))}
        </span>
      </div>
      <div className="side-dimension" aria-hidden="true">
        <div className="side-track">
          <i style={{ transform: `scaleY(${used / MAX_BYTES})` }} />
        </div>
        {Array.from({ length: 11 }, (_, index) => (
          <span key={index} style={{ top: `${index * 10}%` }}>
            {index * 5}
          </span>
        ))}
        <b>MiB</b>
      </div>
    </div>
  );
}

function Manifest({
  files,
  remove,
  locked,
  clear,
  create,
}: {
  files: Item[];
  remove: (i: number) => void;
  locked: boolean;
  clear?: () => void;
  create?: () => void;
}) {
  const used = files.reduce((total, item) => total + item.file.size, 0);
  return (
    <section
      className={create ? 'manifest manifest-editable' : 'manifest'}
      aria-label="Selected file manifest"
    >
      <div className="manifest-heading">
        <h2>File manifest</h2>
        <span>
          {String(files.length).padStart(2, '0')} / {MAX_FILES}
        </span>
      </div>
      <ol className="manifest-slots">
        {files.map((item, index) => {
          const ext = item.name.includes('.')
            ? item.name.split('.').pop()!.toUpperCase()
            : '—';
          return (
            <li key={item.key}>
              <span className="row-index">
                {String(index + 1).padStart(2, '0')}
              </span>
              <span className="file-name" title={item.name}>
                {item.name}
              </span>
              <span className="extension" aria-hidden="true">
                {ext}
              </span>
              <span className="file-size">{formatSize(item.file.size)}</span>
              {!locked && (
                <button
                  className="remove-file icon-button"
                  aria-label={`Remove ${item.name}`}
                  onClick={() => remove(index)}
                >
                  ×
                </button>
              )}
            </li>
          );
        })}
        {create &&
          Array.from({ length: MAX_FILES - files.length }, (_, index) => (
            <li className="empty-slot" key={index} aria-hidden="true" />
          ))}
      </ol>
      <div className="gauge">
        <div className="gauge-track" aria-hidden="true">
          <i style={{ transform: `scaleX(${used / MAX_BYTES})` }} />
        </div>
        <span>
          {formatSize(used)} / 50 MiB · {formatSize(MAX_BYTES - used)} LEFT
        </span>
      </div>
      {!locked && (
        <div className="manifest-actions">
          <button
            className="primary-button"
            disabled={!files.length}
            onClick={create}
          >
            CREATE SAMPLE LINK
          </button>
          {files.length > 0 && (
            <button className="text-button" onClick={clear}>
              Clear files
            </button>
          )}
        </div>
      )}
    </section>
  );
}

function formatCountdown(seconds: number) {
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  return [hours, minutes, seconds % 60]
    .map((part) => String(part).padStart(2, '0'))
    .join(':');
}

function useSampleCountdown(expiresAt: number) {
  const remaining = () =>
    Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000));
  const [seconds, setSeconds] = useState(remaining);
  useEffect(() => {
    let timer: number | undefined;
    function schedule(remainingMs: number) {
      if (remainingMs > 0 && !document.hidden) {
        timer = window.setTimeout(tick, remainingMs % 1000 || 1000);
      }
    }
    function tick() {
      window.clearTimeout(timer);
      const remainingMs = expiresAt - Date.now();
      setSeconds(Math.max(0, Math.ceil(remainingMs / 1000)));
      schedule(remainingMs);
    }
    schedule(expiresAt - Date.now());
    document.addEventListener('visibilitychange', tick);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [expiresAt]);
  return seconds;
}

function Countdown({ seconds }: { seconds: number }) {
  return (
    <div className={`expiry-ruler ${seconds <= 300 ? 'expiring' : ''}`}>
      <div className="ruler-scale" aria-hidden="true">
        <div className="expiry-track">
          <i
            style={{
              width: `${Math.min(seconds / SAMPLE_DURATION, 1) * 100}%`,
            }}
          />
        </div>
        <div className="expiry-labels">
          <span>0</span>
          <span>30</span>
          <span>60</span>
          <span>90</span>
          <span>120 min</span>
        </div>
      </div>
      <div className="ruler-time">
        <span>Expires in</span>
        <time>{formatCountdown(seconds)}</time>
      </div>
    </div>
  );
}

function ReadyView({
  state,
  files,
  expiresAt,
  reset,
  onExpire,
  onDelete,
}: {
  state: DemoState;
  files: Item[];
  expiresAt: number;
  reset: () => void;
  onExpire: () => void;
  onDelete: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => {
    heading.current?.focus({ preventScroll: true });
    const frame = window.requestAnimationFrame(() => window.scrollTo(0, 0));
    return () => window.cancelAnimationFrame(frame);
  }, []);
  const [copied, setCopied] = useState('');
  const expired = state === 'expired' || state === 'deleted';
  const seconds = useSampleCountdown(expired ? 0 : expiresAt);
  useEffect(() => {
    if (!expired && seconds === 0) onExpire();
  }, [expired, seconds, onExpire]);
  const receiverUrl = new URL(`/t/${SAMPLE_CODE}`, window.location.origin);
  receiverUrl.searchParams.set(SAMPLE_EXPIRY_PARAM, String(expiresAt));
  const sampleUrl = receiverUrl.href;
  const [qrImage] = useState(() => {
    if (expired) return undefined;
    const qr = qrcode(0, 'M');
    qr.addData(sampleUrl);
    qr.make();
    return qr.createDataURL(5, 20);
  });
  async function copy(what: 'code' | 'link') {
    try {
      await navigator.clipboard.writeText(
        what === 'code' ? SAMPLE_CODE : sampleUrl,
      );
      setCopied(
        what === 'code' ? 'Sample code copied.' : 'Sample link copied.',
      );
    } catch {
      setCopied('Clipboard unavailable in this browser.');
    }
  }

  if (expired) {
    return (
      <section className="terminal-state panel state-enter">
        <p className="eyebrow">Prototype · Sample state</p>
        <h1 ref={heading} tabIndex={-1}>
          {state === 'deleted'
            ? 'Transfer cancelled.'
            : 'This link has closed.'}
        </h1>
        <p>
          {state === 'deleted'
            ? 'The sample transfer was cancelled. No files were uploaded or deleted.'
            : 'The two-hour sample transfer window has ended.'}
        </p>
        <button className="primary-button" onClick={reset}>
          New transfer
        </button>
      </section>
    );
  }

  return (
    <section className="ready-screen state-enter">
      <div className="ready-top">
        <div>
          <p className="eyebrow">Sample · Not live</p>
          <h1 ref={heading} tabIndex={-1}>
            Share your transfer.
          </h1>
        </div>
        <button
          className="outline-button"
          onClick={() => dialog.current?.showModal()}
        >
          Cancel transfer
        </button>
      </div>
      <div className="handoff panel">
        {files.length > 0 && (
          <Manifest files={files} remove={() => undefined} locked />
        )}
        <div className="handoff-main">
          <div className="handoff-center">
            <div className="code-panel">
              <p className="eyebrow">
                {state === 'connected'
                  ? 'Simulated device connected'
                  : 'Sample transfer code'}
              </p>
              <div className="code-cells" role="group" aria-label={SAMPLE_CODE}>
                {Array.from(SAMPLE_CODE, (char, index) => (
                  <span
                    key={index}
                    aria-hidden="true"
                    style={{ animationDelay: `${index * 24}ms` }}
                  >
                    {char}
                  </span>
                ))}
              </div>
              <div className="copy-actions">
                <button
                  className="outline-button"
                  onClick={() => void copy('code')}
                >
                  Copy code
                </button>
                <button
                  className="outline-button"
                  onClick={() => void copy('link')}
                >
                  Copy link
                </button>
              </div>
              {copied && (
                <p className="inline-notice" role="status">
                  {copied}
                </p>
              )}
            </div>
            <span className="signal-line" aria-hidden="true" />
            <figure className="qr-frame">
              <img
                src={qrImage}
                width="165"
                height="165"
                alt="QR code for the sample receiver"
              />
              <figcaption>Scan to open the sample</figcaption>
            </figure>
          </div>
          <p className="local-note">
            The code and QR open a sample manifest. Files stay in this browser.
          </p>
        </div>
        <Countdown seconds={seconds} />
      </div>
      <dialog
        ref={dialog}
        className="delete-dialog"
        aria-labelledby="delete-title"
      >
        <p className="eyebrow">Sample · Not live</p>
        <h2 id="delete-title">Cancel this transfer?</h2>
        <p>
          This closes the sender preview. The sample receiver remains available
          for demonstration.
        </p>
        <div className="copy-actions">
          <button
            className="outline-button"
            autoFocus
            onClick={() => dialog.current?.close()}
          >
            Keep transfer
          </button>
          <button
            className="danger-button"
            onClick={() => {
              dialog.current?.close();
              onDelete();
            }}
          >
            Cancel transfer
          </button>
        </div>
      </dialog>
    </section>
  );
}

const sampleFiles = [
  'sample-01.pdf',
  'sample-02.jpg',
  'sample-03.zip',
  'sample-04.txt',
].map((name, i) => ({ name, size: (i + 1) * 352 * 1024 }));
function ReceiveCountdown({
  expiresAt,
  onExpire,
}: {
  expiresAt: number;
  onExpire: () => void;
}) {
  const seconds = useSampleCountdown(expiresAt);
  useEffect(() => {
    if (seconds === 0) onExpire();
  }, [seconds, onExpire]);
  return <Countdown seconds={seconds} />;
}

function Receiver({
  directCode,
  motionEnabled,
  onToggleMotion,
  ...themeControls
}: ThemeControls & {
  directCode?: string;
  motionEnabled: boolean;
  onToggleMotion: () => void;
}) {
  const [code, setCode] = useState(directCode || '');
  const [expiresAt, setExpiresAt] = useState(() =>
    directCode === SAMPLE_CODE
      ? getPrototypeReceiverExpiry(window.location.search)
      : 0,
  );
  const [screen, setScreen] = useState(() =>
    directCode === SAMPLE_CODE
      ? expiresAt > Date.now()
        ? 'list'
        : 'expired'
      : directCode && CODE_RE.test(directCode)
        ? 'not-found'
        : 'entry',
  );
  const [message, setMessage] = useState(
    directCode && directCode !== SAMPLE_CODE
      ? 'No active transfer for this code.'
      : '',
  );
  const [inputFocused, setInputFocused] = useState(true);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    document.title = '[Prototype] DropLink — Receive';
  }, []);
  function submit(value = code) {
    const normalized = value.toUpperCase();
    setCode(normalized);
    if (!CODE_RE.test(normalized)) {
      setMessage('Enter a valid six-character code.');
      return;
    }
    if (normalized === SAMPLE_CODE) {
      const deadline = getPrototypeReceiverExpiry();
      setExpiresAt(deadline);
      window.history.replaceState(
        null,
        '',
        `/t/${SAMPLE_CODE}?${SAMPLE_EXPIRY_PARAM}=${deadline}`,
      );
      setScreen(deadline > Date.now() ? 'list' : 'expired');
      setMessage('SAMPLE · NOT LIVE');
    } else {
      setScreen('not-found');
      setMessage('No active transfer for this code.');
    }
  }
  function rail(value: string) {
    setMessage('');
    if (value === 'Entry') {
      window.history.replaceState(null, '', '/receive');
      setCode('');
      setScreen('entry');
    } else if (value === 'SAMPLE list') {
      submit(SAMPLE_CODE);
    } else if (value === 'Expired') setScreen('expired');
    else {
      setCode('ABCDEF');
      setScreen('not-found');
      setMessage('No active transfer for this code.');
    }
  }
  const doSampleAction = () => setMessage('Not connected in this prototype.');
  return (
    <div className={`receiver-shell ${motionEnabled ? '' : 'motion-disabled'}`}>
      <Header active="receive" {...themeControls} />
      <div className="receiver-frame page-width">
        <AmbientField motionEnabled={motionEnabled} />
        {screen === 'entry' ? (
          <main className="receive-entry state-enter">
            <p className="eyebrow">Receive</p>
            <h1>Receive files.</h1>
            <p className="receive-copy">
              Enter the six-character code shown on the device that sent the
              files.
            </p>
            <div className="receive-form panel">
              <div className="code-label-row">
                <label className="code-label" htmlFor="transfer-code">
                  Six-character transfer code
                </label>
                {import.meta.env.DEV && (
                  <button
                    className="text-button sample-action"
                    onClick={() => submit(SAMPLE_CODE)}
                  >
                    Try sample
                  </button>
                )}
              </div>
              <div
                className="entry-cells"
                onClick={() => input.current?.focus()}
              >
                {Array.from({ length: 6 }, (_, i) => (
                  <span
                    key={i}
                    aria-hidden="true"
                    className={
                      inputFocused && i === Math.min(code.length, 5)
                        ? 'focused'
                        : ''
                    }
                  >
                    {code[i] || ''}
                  </span>
                ))}
                <input
                  ref={input}
                  id="transfer-code"
                  value={code}
                  spellCheck={false}
                  autoCapitalize="characters"
                  aria-describedby="receive-message"
                  autoFocus
                  autoComplete="one-time-code"
                  aria-label="Six-character transfer code"
                  onFocus={() => setInputFocused(true)}
                  onBlur={() => setInputFocused(false)}
                  onChange={(e) => {
                    const raw = e.target.value
                      .toUpperCase()
                      .replace(/[^A-Z0-9]/g, '');
                    const lookalike = raw.match(/[OI01]/);
                    const value = raw.replace(/[OI01]/g, '').slice(0, 6);
                    setCode(value);
                    setMessage(
                      lookalike ? `${lookalike[0]} isn't used in codes.` : '',
                    );
                    if (value.length === 6) submit(value);
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') submit();
                  }}
                />
              </div>
              <p className="receive-message" id="receive-message" role="status">
                {message ||
                  'Codes use letters and numbers, except O, 0, I and 1.'}
              </p>
              <button
                className="primary-button check-button"
                onClick={() => submit()}
              >
                <Icon name="search" /> Find transfer
              </button>
              <p className="local-note">
                Prototype · Codes are checked in this browser.
              </p>
            </div>
          </main>
        ) : screen === 'list' ? (
          <main className="receive-list panel state-enter">
            <h1>Files ready.</h1>
            <ReceiveCountdown
              key={expiresAt}
              expiresAt={expiresAt}
              onExpire={() => setScreen('expired')}
            />
            <div className="list-legend">
              {sampleFiles.length} FILES ·{' '}
              {formatSize(sampleFiles.reduce((n, f) => n + f.size, 0))}{' '}
              <span className="sample-tab">SAMPLE · NOT LIVE</span>
            </div>
            <ul>
              {sampleFiles.map((file, i) => (
                <li key={file.name}>
                  <span className="row-index">
                    {String(i + 1).padStart(2, '0')}
                  </span>
                  <span className="receive-file">
                    <strong>{file.name}</strong>
                    <small>{formatSize(file.size)}</small>
                  </span>
                  <button
                    className="download-button"
                    aria-label={`Download ${file.name}`}
                    onClick={doSampleAction}
                  >
                    ↓
                  </button>
                </li>
              ))}
            </ul>
            <p className="multi-download">
              SAMPLE PREVIEW · Downloads are not connected in this prototype.
            </p>
            {message && (
              <p className="receive-message" role="status">
                {message}
              </p>
            )}
            <div className="save-bar">
              <button onClick={doSampleAction}>
                {sampleFiles.length === 1 ? 'SAVE FILE' : 'SAVE ALL'}
              </button>
            </div>
          </main>
        ) : (
          <main className="receive-terminal panel state-enter">
            <p className="eyebrow">PROTOTYPE · SAMPLE DATA</p>
            <h1>
              {screen === 'expired'
                ? 'This link has closed.'
                : 'No transfer found.'}
            </h1>
            <p role="status">
              {screen === 'expired'
                ? 'Access expires 2 hours after a transfer becomes ready.'
                : `No active transfer for ${code || 'this code'}. This is a simulated result; no lookup request was sent.`}
            </p>
            <p className="prototype-tag">
              {screen === 'expired'
                ? 'PROTOTYPE · SAMPLE STATE'
                : 'PROTOTYPE · SIMULATED NOT FOUND'}
            </p>
            <button
              className="outline-button"
              onClick={() => {
                window.history.replaceState(null, '', '/receive');
                setMessage('');
                setScreen('entry');
                setCode('');
              }}
            >
              ENTER ANOTHER CODE
            </button>
          </main>
        )}
      </div>
      <LandingDetails mode="receive" motionEnabled={motionEnabled} />
      <PrototypeFooter
        motionEnabled={motionEnabled}
        onToggleMotion={onToggleMotion}
      />
      {import.meta.env.DEV && <Rail receiver onSelect={rail} />}
    </div>
  );
}

export default App;
