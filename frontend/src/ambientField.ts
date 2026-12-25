const CELL = 32;
const INFLUENCE = 98;
const MAX_OFFSET = 12;
const REST = 0.035;

type Spring = { offset: number; velocity: number };

function advance(spring: Spring, target: number, frameTime: number) {
  spring.velocity += (target - spring.offset) * 0.17 * frameTime;
  spring.velocity *= 0.71 ** frameTime;
  spring.offset += spring.velocity * frameTime;
  const moving =
    Math.abs(spring.offset - target) > REST || Math.abs(spring.velocity) > REST;
  if (!moving) {
    spring.offset = target;
    spring.velocity = 0;
  }
  return moving;
}

type Point = { x: number; y: number; dx: Spring; dy: Spring; size: Spring };

export function mountAmbientField(
  surface: HTMLElement,
  canvas: HTMLCanvasElement,
) {
  const host = surface.parentElement;
  if (
    !host ||
    typeof IntersectionObserver !== 'function' ||
    window.matchMedia('(prefers-reduced-motion: reduce)').matches
  )
    return;

  const finePointer = window.matchMedia('(hover: hover) and (pointer: fine)');
  const context = finePointer.matches ? canvas.getContext('2d') : null;
  if (context) canvas.dataset.spatial = '';
  let visible = false;
  let frame = 0;
  let previousTime = 0;
  let pointer: PointerEvent | null = null;
  let size = { width: 0, height: 0 };
  let colors: string[] = [];
  let groups: Point[][] = [[], []];

  function readColors() {
    const styles = getComputedStyle(surface);
    colors = ['--ambient-dot-a', '--ambient-dot-b'].map((name) =>
      styles.getPropertyValue(name).trim(),
    );
  }

  function createPoints() {
    if (!context) return;
    size = { width: surface.clientWidth, height: surface.clientHeight };
    const ratio = Math.min(window.devicePixelRatio || 1, 1.5);
    canvas.width = Math.round(size.width * ratio);
    canvas.height = Math.round(size.height * ratio);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    groups = [[], []];

    for (let y = 20; y < size.height; y += CELL) {
      for (let x = 20; x < size.width; x += CELL) {
        const row = Math.floor(y / CELL);
        const column = Math.floor(x / CELL);
        if ((row + column * 2) % 4 === 0) continue;
        groups[(row + column) % 3 === 0 ? 1 : 0].push({
          x,
          y,
          dx: { offset: 0, velocity: 0 },
          dy: { offset: 0, velocity: 0 },
          size: { offset: 0, velocity: 0 },
        });
      }
    }
    queueFrame();
  }

  function queueFrame() {
    if (context && visible && !document.hidden && !frame)
      frame = requestAnimationFrame(draw);
  }

  function draw(time: number) {
    frame = 0;
    if (!context) return;
    const frameTime = previousTime
      ? Math.min((time - previousTime) / 16.67, 1.5)
      : 1;
    previousTime = time;
    const bounds = pointer ? surface.getBoundingClientRect() : null;
    const px = pointer && bounds ? pointer.clientX - bounds.left : -INFLUENCE;
    const py = pointer && bounds ? pointer.clientY - bounds.top : -INFLUENCE;
    let moving = false;

    context.clearRect(0, 0, size.width, size.height);
    groups.forEach((points, index) => {
      context.fillStyle = colors[index];
      context.beginPath();
      for (const point of points) {
        const distance = Math.hypot(point.x - px, point.y - py);
        const weight = Math.max(0, 1 - distance / INFLUENCE) ** 2;
        const angle = Math.atan2(point.y - py, point.x - px);
        const movingX = advance(
          point.dx,
          Math.cos(angle) * weight * MAX_OFFSET,
          frameTime,
        );
        const movingY = advance(
          point.dy,
          Math.sin(angle) * weight * MAX_OFFSET,
          frameTime,
        );
        const resizing = advance(point.size, weight * 1.4, frameTime);
        moving ||= movingX || movingY || resizing;
        const x = point.x + point.dx.offset;
        const y = point.y + point.dy.offset;
        const radius = Math.max(0.6, 1.15 + point.size.offset);
        context.moveTo(x + radius, y);
        context.arc(x, y, radius, 0, 2 * Math.PI);
      }
      context.fill();
    });
    if (moving) queueFrame();
    else previousTime = 0;
  }

  function resetPointer() {
    pointer = null;
    canvas.removeAttribute('data-tracking');
    queueFrame();
  }

  function onPointerMove(event: PointerEvent) {
    if (
      !context ||
      !visible ||
      !finePointer.matches ||
      event.pointerType !== 'mouse'
    )
      return;
    pointer = event;
    canvas.dataset.tracking = '';
    queueFrame();
  }

  function syncVisibility() {
    const active = visible && !document.hidden;
    surface.toggleAttribute('data-active', active);
    if (active) {
      queueFrame();
    } else {
      cancelAnimationFrame(frame);
      frame = 0;
      previousTime = 0;
      resetPointer();
    }
  }

  const visibility = new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    syncVisibility();
  });
  visibility.observe(surface);
  const resize =
    typeof ResizeObserver === 'function'
      ? new ResizeObserver(createPoints)
      : undefined;
  if (context) {
    readColors();
    createPoints();
    resize?.observe(surface);
  }
  const theme = context
    ? new MutationObserver(() => {
        readColors();
        queueFrame();
      })
    : undefined;
  theme?.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['data-theme'],
  });
  document.addEventListener('visibilitychange', syncVisibility);
  host.addEventListener('pointermove', onPointerMove, { passive: true });
  host.addEventListener('pointerleave', resetPointer);

  return () => {
    visibility.disconnect();
    resize?.disconnect();
    theme?.disconnect();
    document.removeEventListener('visibilitychange', syncVisibility);
    host.removeEventListener('pointermove', onPointerMove);
    host.removeEventListener('pointerleave', resetPointer);
    cancelAnimationFrame(frame);
    canvas.removeAttribute('data-tracking');
    canvas.removeAttribute('data-spatial');
    canvas.width = 0;
    canvas.height = 0;
    surface.removeAttribute('data-active');
  };
}
