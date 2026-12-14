import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { isCompactionBoundaryMessage, type TimelineMessage } from "./message-timeline";

/** 超过此条数后启用流式占位虚拟化，与 design.md §3.18 的 LIVE_TAIL_MESSAGES 对齐。 */
export const VIRTUAL_THRESHOLD = 120;

const INITIAL_TAIL_ROWS = 40;
const ROW_GAP = 20;
// .day-separator: margin 18px 0 6px + 12px 行高 + 20px flex gap = 56px。
const DAY_SEPARATOR_HEIGHT = 56;

export interface TimelineVirtualHandle {
  scrollToMessageId: (id: string, block?: "start" | "center") => boolean;
  ensureMounted: (id: string, viewportOffset?: number) => boolean;
  getOffsetTop: (id: string) => number | null;
}

interface VirtualMetrics { starts: Float64Array; ends: Float64Array; totalHeight: number }
interface WindowState { sessionId: string; firstId: string; count: number; start: number; end: number }
interface AlignTarget { id: string; block: "start" | "center"; offset?: number; jumping?: boolean }

function buildMetrics(messages: readonly TimelineMessage[], dayBreaks: ReadonlyMap<string, string>, heights: ReadonlyMap<string, number>): VirtualMetrics {
  const n = messages.length;
  const starts = new Float64Array(n);
  const ends = new Float64Array(n);
  let y = 0;
  for (let i = 0; i < n; i += 1) {
    const message = messages[i];
    const hasDay = dayBreaks.has(message.id);
    if (i > 0) {
      let gap = ROW_GAP;
      if (!hasDay) {
        const prev = messages[i - 1].body.kind;
        const curr = message.body.kind;
        if ((prev === "input" && curr === "output") || (prev === "output" && (curr === "output" || curr === "control"))) gap -= 12;
        else if ((prev === "output" || prev === "control") && curr === "input") gap += 12;
      }
      y += gap;
    }
    starts[i] = y;
    const est = message.body.kind === "input" ? 84 : message.body.kind === "control" || isCompactionBoundaryMessage(message) ? 64 : 140;
    y += (hasDay ? DAY_SEPARATOR_HEIGHT : 0) + (heights.get(message.id) ?? est);
    ends[i] = y;
  }
  return { starts, ends, totalHeight: y };
}

function lowerBound(length: number, advance: (index: number) => boolean): number {
  let low = 0, high = length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (advance(mid)) low = mid + 1;
    else high = mid;
  }
  return low;
}

function rangeFor(metrics: VirtualMetrics, relTop: number, viewport: number, overscan: number, nearBottom: boolean): [number, number] {
  const n = metrics.starts.length;
  const start = Math.max(0, Math.min(n - 1, lowerBound(n, (i) => metrics.ends[i] < relTop - overscan)));
  const end = nearBottom ? n : Math.max(start + 1, Math.min(n, lowerBound(n, (i) => metrics.starts[i] <= relTop + viewport + overscan)));
  return [start, end];
}

function alignInScroller(scroller: HTMLElement, element: HTMLElement, target: AlignTarget): void {
  const scrollerRect = scroller.getBoundingClientRect();
  const rect = element.getBoundingClientRect();
  const desired = target.offset ?? (target.block === "center"
    ? Math.max(0, (scrollerRect.height - Math.min(rect.height, scrollerRect.height)) / 2)
    : Math.max(0, (scroller.closest(".chat-main")?.querySelector<HTMLElement>(".conversation-heading")?.getBoundingClientRect().bottom ?? scrollerRect.top) - scrollerRect.top) + 8);
  const delta = rect.top - scrollerRect.top - desired;
  if (Math.abs(delta) > 0.5) scroller.scrollTop = Math.max(0, scroller.scrollTop + delta);
}

/** 从已挂载切片中挑首个落入可视区的锚点，供窗口滑动或前插后在绘制前零跳变对齐。 */
function captureVisiblePin(scroller: HTMLElement, messages: readonly TimelineMessage[], elements: ReadonlyMap<string, HTMLDivElement>, from: number, to: number) {
  const scrollerTop = scroller.getBoundingClientRect().top;
  let fallback: { id: string; top: number; index: number } | null = null;
  for (let i = Math.max(0, from); i < Math.min(messages.length, to); i += 1) {
    const id = messages[i].id;
    const el = elements.get(id);
    if (!el) continue;
    const rect = el.getBoundingClientRect();
    const hit = { id, top: rect.top - scrollerTop, index: i };
    if (!fallback) fallback = hit;
    if (rect.bottom > scrollerTop) return hit;
  }
  return fallback;
}

export function useTimelineVirtualWindow({ messages, dayBreaks, disabled, scrollRef, contentRef, messageElementsRef, virtualRef }: {
  messages: readonly TimelineMessage[];
  dayBreaks: ReadonlyMap<string, string>;
  disabled: boolean;
  scrollRef: React.RefObject<HTMLElement | null>;
  contentRef: React.RefObject<HTMLElement | null>;
  messageElementsRef: React.RefObject<Map<string, HTMLDivElement>>;
  virtualRef?: React.RefObject<TimelineVirtualHandle | null>;
}) {
  const n = messages.length;
  const virtualized = !disabled && n > VIRTUAL_THRESHOLD;
  const firstId = messages[0]?.id ?? "";
  const sessionId = messages[0]?.session_id ?? "";
  const indexById = useMemo(() => new Map(messages.map((item, idx) => [item.id, idx])), [messages]);
  const topSpacerRef = useRef<HTMLDivElement | null>(null);
  const engine = useRef({
    heights: new Map<string, number>(),
    version: 0,
    cache: null as { messages: readonly TimelineMessage[]; dayBreaks: ReadonlyMap<string, string>; version: number; value: VirtualMetrics } | null,
    elToId: new WeakMap<Element, string>(),
    observer: null as ResizeObserver | null,
    width: 0,
    wasDisabled: disabled,
    align: null as AlignTarget | null,
    messages, dayBreaks, virtualized, start: 0, end: n, indexById,
  }).current;

  const [windowState, setWindowState] = useState<WindowState>(() => ({
    sessionId, firstId, count: n, start: virtualized ? Math.max(0, n - INITIAL_TAIL_ROWS) : 0, end: n,
  }));

  // 渲染期同步校正窗口：前插顺移 [start, end] 保住原首行，尾部追加贴尾续挂，避免闪跳。
  if (windowState.sessionId !== sessionId || windowState.firstId !== firstId || windowState.count !== n) {
    let nextStart = virtualized ? Math.max(0, n - INITIAL_TAIL_ROWS) : 0;
    let nextEnd = n;
    const pinRange = (from: number, to: number) => {
      if (!virtualized || !scrollRef.current || engine.align) return null;
      const pin = captureVisiblePin(scrollRef.current, messages, messageElementsRef.current, from, to);
      if (pin) engine.align = { id: pin.id, block: "start", offset: pin.top };
      return pin;
    };
    if (windowState.sessionId !== sessionId) {
      engine.heights.clear();
      engine.version += 1;
      engine.align = null;
    } else if (windowState.firstId !== firstId) {
      const delta = windowState.firstId ? (indexById.get(windowState.firstId) ?? -1) : -1;
      if (delta > 0) {
        const pin = pinRange(windowState.start + delta, Math.min(n - delta, windowState.end) + delta);
        const span = Math.max(INITIAL_TAIL_ROWS, Math.min(50, windowState.end - windowState.start));
        nextStart = virtualized ? (pin ? Math.max(0, Math.min(pin.index, Math.max(windowState.start + delta, pin.index - 8))) : windowState.start + delta) : 0;
        nextEnd = virtualized ? Math.min(n, Math.max(nextStart + span, (pin?.index ?? nextStart) + 1)) : n;
      } else engine.align = null;
    } else if (virtualized && n > windowState.count) {
      if (windowState.end >= windowState.count) {
        const trim = windowState.count <= VIRTUAL_THRESHOLD || n - windowState.start > 64;
        nextStart = trim ? Math.max(0, n - INITIAL_TAIL_ROWS) : windowState.start;
        if (trim && nextStart > windowState.start) pinRange(nextStart, windowState.count);
      } else { nextStart = windowState.start; nextEnd = windowState.end; }
    } else if (virtualized) {
      nextEnd = Math.min(windowState.end, n);
      nextStart = Math.min(windowState.start, Math.max(0, nextEnd - INITIAL_TAIL_ROWS));
    }
    setWindowState({ sessionId, firstId, count: n, start: nextStart, end: nextEnd });
  }

  const start = virtualized ? Math.max(0, Math.min(windowState.start, n)) : 0;
  const end = virtualized ? Math.max(start, Math.min(windowState.end, n)) : n;
  Object.assign(engine, { messages, dayBreaks, virtualized, start, end, indexById });

  const readMetrics = useCallback((): VirtualMetrics => {
    const { cache, messages: list, dayBreaks: breaks, version } = engine;
    if (cache && cache.messages === list && cache.dayBreaks === breaks && cache.version === version) return cache.value;
    const value = buildMetrics(list, breaks, engine.heights);
    engine.cache = { messages: list, dayBreaks: breaks, version, value };
    return value;
  }, [engine]);

  const readOrigin = useCallback((scroller: HTMLElement, m: VirtualMetrics): number => {
    const scrollerTop = scroller.getBoundingClientRect().top;
    if (topSpacerRef.current) return topSpacerRef.current.getBoundingClientRect().top - scrollerTop + scroller.scrollTop;
    const first = engine.messages[engine.start];
    const firstEl = first ? messageElementsRef.current.get(first.id) : undefined;
    return firstEl && first
      ? firstEl.getBoundingClientRect().top - scrollerTop + scroller.scrollTop - m.starts[engine.start] - (engine.dayBreaks.has(first.id) ? DAY_SEPARATOR_HEIGHT : 0)
      : 0;
  }, [engine, messageElementsRef]);

  const metrics = virtualized ? readMetrics() : null;
  const topSpacer = virtualized && metrics && start > 0 ? Math.max(0, Math.round(metrics.starts[start] - ROW_GAP)) : 0;
  const bottomSpacer = virtualized && metrics && end < n ? Math.max(0, Math.round(metrics.totalHeight - (end > 0 ? metrics.ends[end - 1] : 0) - ROW_GAP)) : 0;

  // 单一共享 ResizeObserver：只观测当前挂载行与内容列宽（design.md §3.18）。
  useEffect(() => {
    if (!virtualized || typeof ResizeObserver === "undefined") { engine.observer?.disconnect(); engine.observer = null; return; }
    const content = contentRef.current;
    const observer = new ResizeObserver((entries) => {
      let widthChanged = false, changed = false;
      for (const entry of entries) {
        if (entry.target === content) {
          const width = Math.round(entry.contentRect.width);
          if (engine.width > 0 && Math.abs(width - engine.width) > 1) widthChanged = true;
          engine.width = width;
          continue;
        }
        const id = engine.elToId.get(entry.target);
        const height = id ? Math.round(entry.borderBoxSize?.[0]?.blockSize ?? (entry.target as HTMLElement).offsetHeight) : 0;
        if (id && height > 0 && Math.abs((engine.heights.get(id) ?? -1) - height) > 0.5) { engine.heights.set(id, height); changed = true; }
      }
      if (widthChanged) {
        engine.heights.clear();
        for (const [id, el] of messageElementsRef.current) if (engine.indexById.has(id) && el.offsetHeight > 0) engine.heights.set(id, el.offsetHeight);
        changed = true;
      }
      if (changed) engine.version += 1;
    });
    engine.observer = observer;
    if (content) observer.observe(content);
    for (const [id, el] of messageElementsRef.current) if (engine.indexById.has(id)) { engine.elToId.set(el, id); observer.observe(el); }
    return () => { observer.disconnect(); if (engine.observer === observer) engine.observer = null; };
  }, [contentRef, engine, messageElementsRef, virtualized]);

  const bindRow = useCallback((id: string, element: HTMLDivElement | null) => {
    const prevEl = messageElementsRef.current.get(id);
    if (prevEl && prevEl !== element) engine.observer?.unobserve(prevEl);
    if (element) { messageElementsRef.current.set(id, element); engine.elToId.set(element, id); engine.observer?.observe(element); }
    else messageElementsRef.current.delete(id);
  }, [engine, messageElementsRef]);

  const syncFromScroll = useCallback(() => {
    const scroller = scrollRef.current;
    if (!scroller || !engine.virtualized || engine.messages.length === 0 || engine.align?.jumping) return;
    if (scroller.dataset.sessionSwitching && scroller.scrollTop <= 1) return;
    const m = readMetrics();
    const viewport = scroller.clientHeight || 800;
    const relTop = scroller.scrollTop - readOrigin(scroller, m);
    const nearBottom = m.totalHeight - (relTop + viewport) <= viewport * 2;
    const atBottom = scroller.scrollHeight - scroller.scrollTop - viewport <= 2;
    const [reqStart, reqEnd] = rangeFor(m, relTop, viewport, Math.max(250, viewport * 0.4), nearBottom);
    const len = engine.messages.length;
    if (engine.start <= reqStart && engine.end >= reqEnd && (!nearBottom || engine.end === len) && (engine.end - engine.start <= 64 || nearBottom)) return;
    const [nextStart, nextEnd] = rangeFor(m, relTop, viewport, Math.max(600, viewport * 1.1), nearBottom);
    if (nextStart === engine.start && nextEnd === engine.end) return;
    const overlapFrom = Math.max(engine.start, nextStart), overlapTo = Math.min(engine.end, nextEnd);
    if (overlapFrom < overlapTo && !atBottom) {
      const pin = captureVisiblePin(scroller, engine.messages, messageElementsRef.current, overlapFrom, overlapTo);
      if (pin) engine.align = { id: pin.id, block: "start", offset: pin.top };
    }
    setWindowState((prev) => ({ ...prev, start: nextStart, end: nextEnd }));
  }, [engine, messageElementsRef, readMetrics, readOrigin, scrollRef]);

  // 绘制前同步完成跳转定位、前插/顶缘行高漂移补偿与退出选择模式后的窗口重建。
  useLayoutEffect(() => {
    const recovered = engine.wasDisabled && !disabled;
    engine.wasDisabled = disabled;
    const scroller = scrollRef.current;
    if (!scroller || !virtualized) return;
    if (recovered) { syncFromScroll(); return; }
    const target = engine.align;
    if (!target) return;
    const el = messageElementsRef.current.get(target.id);
    if (el) { engine.align = null; alignInScroller(scroller, el, target); }
    else if (!target.jumping) engine.align = null;
  }, [disabled, end, engine, firstId, messageElementsRef, n, scrollRef, start, syncFromScroll, topSpacer, virtualized]);

  // 必要 effect：被动订阅滚动事件并合并到每帧一次，不触发同步布局（design.md §3.18）。
  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller || !virtualized) return;
    let frame = 0;
    const onScroll = () => { if (!frame) frame = window.requestAnimationFrame(() => { frame = 0; syncFromScroll(); }); };
    scroller.addEventListener("scroll", onScroll, { passive: true });
    return () => { window.cancelAnimationFrame(frame); scroller.removeEventListener("scroll", onScroll); };
  }, [scrollRef, syncFromScroll, virtualized]);

  const handle = useMemo<TimelineVirtualHandle>(() => {
    const jumpTo = (id: string, block: "start" | "center", offset?: number): boolean => {
      const idx = engine.indexById.get(id);
      if (idx === undefined) return false;
      const scroller = scrollRef.current;
      const mounted = messageElementsRef.current.get(id);
      if (!engine.virtualized || mounted) { if (scroller && mounted) alignInScroller(scroller, mounted, { id, block, offset }); return true; }
      const len = engine.messages.length;
      const nextStart = idx >= len - INITIAL_TAIL_ROWS ? Math.max(0, len - INITIAL_TAIL_ROWS) : Math.max(0, idx - Math.floor(INITIAL_TAIL_ROWS / 2));
      engine.align = { id, block, offset, jumping: true };
      setWindowState((prev) => ({ ...prev, start: nextStart, end: Math.min(len, nextStart + INITIAL_TAIL_ROWS) }));
      return true;
    };
    return {
      scrollToMessageId: (id, block = "center") => jumpTo(id, block),
      ensureMounted: (id, viewportOffset) => jumpTo(id, "start", viewportOffset),
      getOffsetTop: (id) => {
        const scroller = scrollRef.current;
        const idx = engine.indexById.get(id);
        if (!scroller || idx === undefined) return null;
        if (!engine.virtualized) {
          const el = messageElementsRef.current.get(id);
          return el ? el.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop : null;
        }
        const m = readMetrics();
        return readOrigin(scroller, m) + m.starts[idx] + (engine.dayBreaks.has(id) ? DAY_SEPARATOR_HEIGHT : 0);
      },
    };
  }, [engine, messageElementsRef, readMetrics, readOrigin, scrollRef]);

  useLayoutEffect(() => {
    if (!virtualRef) return;
    virtualRef.current = handle;
    return () => { if (virtualRef.current === handle) virtualRef.current = null; };
  }, [handle, virtualRef]);

  return { virtualized, start, end, topSpacer, bottomSpacer, topSpacerRef, bindRow, handle };
}
