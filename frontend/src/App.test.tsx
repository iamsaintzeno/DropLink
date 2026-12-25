import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import App from './App';

function route(path: string) {
  window.history.pushState({}, '', path);
  return render(<App />);
}

afterEach(() => {
  cleanup();
  window.history.pushState({}, '', '/');
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    value: 1024,
  });
  localStorage.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('DropLink visual prototype', () => {
  it('defaults to dark without saving a preference before the user chooses', () => {
    route('/send');
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(localStorage.getItem('droplink-theme')).toBeNull();
  });

  it('restores an explicit light theme on another route', () => {
    const sender = route('/send');
    fireEvent.click(
      screen.getByRole('button', { name: 'Switch to light theme' }),
    );
    expect(localStorage.getItem('droplink-theme')).toBe('light');
    sender.unmount();

    route('/receive');
    expect(document.documentElement.dataset.theme).toBe('light');
    expect(
      screen.getByRole('button', { name: 'Switch to dark theme' }),
    ).toBeTruthy();
  });

  it('shows the sender and its prototype state rail', () => {
    route('/send');
    expect(screen.getByRole('heading', { name: 'PC ⇄ PHONE' })).toBeTruthy();
    expect(
      screen.getByText(/Up to 10 files · 50 MiB total · 2-hour expiry/),
    ).toBeTruthy();
    expect(
      screen.getByText(/Prototype · Files stay in this browser/),
    ).toBeTruthy();
    expect(
      screen.getByRole('heading', { name: 'How DropLink works' }),
    ).toBeTruthy();
    expect(
      screen.getByRole('navigation', { name: 'Prototype state controls' }),
    ).toBeTruthy();
    expect(
      screen.getByRole('navigation', { name: 'Transfer mode' }),
    ).toBeTruthy();
    expect(
      screen.getByRole('link', { name: 'Send' }).getAttribute('aria-current'),
    ).toBe('page');
    expect(
      screen.getByRole('link', { name: 'Receive' }).getAttribute('href'),
    ).toBe('/receive');
  });

  it('selects files and rejects empty files with a polite result', () => {
    route('/send');
    const picker = document.querySelector('input[type="file"]')!;
    const nonempty = new File(['hello'], 'notes.txt', { lastModified: 1 });
    const empty = new File([], 'empty.txt', { lastModified: 2 });
    fireEvent.change(picker, { target: { files: [nonempty, empty] } });
    expect(screen.getByText('notes.txt')).toBeTruthy();
    expect(screen.getByText('Empty file. Not added.')).toBeTruthy();
    expect(screen.getByRole('status').textContent).toContain(
      '1 file added. 1 not added',
    );
  });

  it('enforces the 10-file and 50 MiB aggregate sender limits', () => {
    route('/send');
    const picker = document.querySelector('input[type="file"]')!;
    const ten = Array.from(
      { length: 10 },
      (_, index) =>
        new File(['x'], `file-${index}.txt`, { lastModified: index }),
    );
    fireEvent.change(picker, {
      target: { files: [...ten, new File(['x'], 'eleventh.txt')] },
    });
    expect(screen.getByText('Link is full. 10 of 10 files.')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Clear files' }));
    const almostFull = new File(['x'], 'almost-full.bin');
    Object.defineProperty(almostFull, 'size', { value: 50 * 1024 * 1024 - 1 });
    const exactLimitByte = new File(['x'], 'last-byte.txt');
    const overLimitByte = new File(['x'], 'over-limit.txt');
    fireEvent.change(picker, {
      target: { files: [almostFull, exactLimitByte, overLimitByte] },
    });
    expect(
      screen.getAllByText(/Would exceed 50 MiB total/).length,
    ).toBeGreaterThan(0);
    expect(screen.getByText(/50 MiB · 0 B LEFT/)).toBeTruthy();
  });

  it('shows sample receiver for SAMPLE and a distinct simulated Not Found state', () => {
    route('/t/SAMPLE');
    expect(screen.getByText('sample-01.pdf')).toBeTruthy();
    expect(screen.getAllByText('SAMPLE · NOT LIVE').length).toBeGreaterThan(0);
    window.history.pushState({}, '', '/t/ABCDEF');
    render(<App />);
    expect(
      screen.getByRole('heading', { name: 'No transfer found.' }),
    ).toBeTruthy();
    expect(screen.getByText(/SIMULATED NOT FOUND/)).toBeTruthy();
  });

  it('shows active receive navigation and simulates valid codes without network calls', () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    route('/receive');
    expect(
      screen
        .getByRole('link', { name: 'Receive' })
        .getAttribute('aria-current'),
    ).toBe('page');
    const input = screen.getByRole('textbox', {
      name: 'Six-character transfer code',
    });
    fireEvent.change(input, { target: { value: 'ABCDEF' } });
    expect((input as HTMLInputElement).value).toBe('ABCDEF');
    expect(
      screen.getByRole('heading', { name: 'No transfer found.' }),
    ).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('keeps the actual code input focus in sync with the visible focus slot', () => {
    route('/receive');
    const input = screen.getByRole('textbox', {
      name: 'Six-character transfer code',
    });
    expect(document.activeElement).toBe(input);
    expect(input.parentElement?.querySelector('.focused')).toBeTruthy();
    fireEvent.blur(input);
    expect(input.parentElement?.querySelector('.focused')).toBeNull();
  });

  it('lets the motion control toggle the nonessential motion class', () => {
    route('/send');
    const shell = document.querySelector('.sender-shell')!;
    const toggle = screen.getByRole('button', { name: /MOTION:/ });
    const initialPressed = toggle.getAttribute('aria-pressed') === 'true';
    expect(shell.classList.contains('motion-disabled')).toBe(!initialPressed);
    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-pressed')).toBe(String(!initialPressed));
    expect(shell.classList.contains('motion-disabled')).toBe(initialPressed);
  });

  it('disables motion by default when the system requests reduced motion', () => {
    const originalMatchMedia = window.matchMedia;
    const addEventListener = vi.fn();
    const removeEventListener = vi.fn();
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: () => ({
        matches: true,
        addEventListener,
        removeEventListener,
      }),
    });

    try {
      const app = route('/send');
      expect(
        document
          .querySelector('.sender-shell')
          ?.classList.contains('motion-disabled'),
      ).toBe(true);
      expect(
        screen
          .getByRole('button', { name: /MOTION: OFF/ })
          .getAttribute('aria-pressed'),
      ).toBe('false');
      app.unmount();
      expect(removeEventListener).toHaveBeenCalledWith(
        'change',
        expect.any(Function),
      );
    } finally {
      Object.defineProperty(window, 'matchMedia', {
        configurable: true,
        value: originalMatchMedia,
      });
    }
  });

  it('keeps Send and Receive as explicit choices at narrow and wide widths', () => {
    for (const width of [390, 1440]) {
      Object.defineProperty(window, 'innerWidth', {
        configurable: true,
        value: width,
      });
      const sender = route('/send');
      expect(screen.getByRole('link', { name: 'Send' })).toBeTruthy();
      expect(screen.getByRole('link', { name: 'Receive' })).toBeTruthy();
      sender.unmount();

      const receiver = route('/receive');
      expect(screen.getByRole('link', { name: 'Send' })).toBeTruthy();
      expect(screen.getByRole('link', { name: 'Receive' })).toBeTruthy();
      receiver.unmount();
    }
  });

  it('opens the sample file list when SAMPLE is entered', () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    route('/receive');
    fireEvent.change(
      screen.getByRole('textbox', { name: 'Six-character transfer code' }),
      { target: { value: 'SAMPLE' } },
    );
    expect(screen.getByText('sample-01.pdf')).toBeTruthy();
    expect(screen.getAllByText('SAMPLE · NOT LIVE').length).toBeGreaterThan(0);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('keeps malformed code entry local and explains the required format', () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    route('/receive');
    const input = screen.getByRole('textbox', {
      name: 'Six-character transfer code',
    });
    fireEvent.change(input, { target: { value: 'ABCDE' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByRole('status').textContent).toBe(
      'Enter a valid six-character code.',
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('lists sample files and labels preview download actions as nonfunctional', () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    route('/t/SAMPLE');
    expect(screen.getByRole('main').querySelectorAll('li')).toHaveLength(4);
    fireEvent.click(
      screen.getByRole('button', { name: 'Download sample-01.pdf' }),
    );
    expect(screen.getByRole('status').textContent).toBe(
      'Not connected in this prototype.',
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('removes lookalike characters from code entry and explains the rule', () => {
    route('/receive');
    const input = screen.getByRole('textbox', {
      name: 'Six-character transfer code',
    });
    fireEvent.change(input, { target: { value: 'AB0DEF' } });
    expect((input as HTMLInputElement).value).toBe('ABDEF');
    expect(screen.getByRole('status').textContent).toBe(
      "0 isn't used in codes.",
    );
  });
});

describe('prototype transfer expiry', () => {
  const now = Date.UTC(2026, 0, 1);
  const expiry = now + 1100 + 120 * 60 * 1000;

  function activate() {
    vi.stubGlobal('scrollTo', vi.fn());
    vi.useFakeTimers({ now });
    const sender = route('/send');
    const picker = document.querySelector('input[type="file"]')!;
    fireEvent.change(picker, {
      target: { files: [new File(['x'], 'notes.txt')] },
    });
    fireEvent.click(
      screen.getByRole('button', { name: /create sample link/i }),
    );
    act(() => vi.advanceTimersByTime(1100));
    return sender;
  }

  it('starts the full two-hour countdown at activation', () => {
    activate();
    expect(screen.getByText('02:00:00')).toBeTruthy();
    expect(screen.getByText('120 min')).toBeTruthy();
  });

  it('keeps the sender and code-entry receiver on the same deadline after refresh', () => {
    const sender = activate();
    act(() => vi.advanceTimersByTime(60_000));
    expect(screen.getByText('01:59:00')).toBeTruthy();
    sender.unmount();

    const refreshedSender = route('/send');
    expect(screen.getByText('01:59:00')).toBeTruthy();
    refreshedSender.unmount();

    const receiver = route('/receive');
    fireEvent.change(
      screen.getByRole('textbox', { name: 'Six-character transfer code' }),
      {
        target: { value: 'SAMPLE' },
      },
    );
    expect(screen.getByText('01:59:00')).toBeTruthy();
    const sharedPath = window.location.pathname + window.location.search;
    receiver.unmount();

    act(() => vi.advanceTimersByTime(60_000));
    localStorage.clear();
    route(sharedPath);
    expect(screen.getByText('01:58:00')).toBeTruthy();
  });

  it('expires both views at the same absolute timestamp without renewing on reload', () => {
    const sender = activate();
    vi.setSystemTime(expiry - 1000);
    const receiver = route(`/t/SAMPLE?previewExpiresAt=${expiry}`);
    expect(screen.getByText('00:00:01')).toBeTruthy();
    act(() => vi.advanceTimersByTime(1000));
    expect(
      screen.getAllByRole('heading', { name: 'This link has closed.' }),
    ).toHaveLength(2);
    receiver.unmount();
    sender.unmount();

    route('/t/SAMPLE');
    expect(
      screen.getByRole('heading', { name: 'This link has closed.' }),
    ).toBeTruthy();
  });

  it('reopens the standalone example without starting a new timer', () => {
    vi.useFakeTimers({ now });
    const receiver = route('/t/SAMPLE');
    expect(screen.getByText('02:00:00')).toBeTruthy();
    receiver.unmount();
    act(() => vi.advanceTimersByTime(60_000));
    route('/t/SAMPLE');
    expect(screen.getByText('01:59:00')).toBeTruthy();
  });
});
