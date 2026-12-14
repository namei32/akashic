import { createContext, useCallback, useContext, useSyncExternalStore } from "react";
import type { ModelAttempt, ReplyActivity } from "./message-timeline";

type ScheduleFrame = (callback: FrameRequestCallback) => number;
type CancelFrame = (handle: number) => void;

const scheduleBrowserFrame: ScheduleFrame = (callback) => globalThis.requestAnimationFrame(callback);
const cancelBrowserFrame: CancelFrame = (handle) => globalThis.cancelAnimationFrame(handle);
const noopUnsubscribe = () => {};

function sameAttempt(left: ModelAttempt | null | undefined, right: ModelAttempt | null | undefined): boolean {
  if ((left ?? null) === (right ?? null)) return true;
  if (!left || !right) return false;
  return left.attempt === right.attempt
    && left.limit === right.limit
    && left.failing_since === right.failing_since
    && left.last_failure === right.last_failure
    && left.detail === right.detail
    && left.next_attempt_at === right.next_attempt_at;
}

function sameActivityMeta(left: ReplyActivity, right: ReplyActivity): boolean {
  return left.handle === right.handle
    && left.session_id === right.session_id
    && left.source === right.source
    && left.active === right.active
    && Boolean(left.preview) === Boolean(right.preview)
    && left.preview?.message_id === right.preview?.message_id
    && (left.preview?.call_record_id ?? null) === (right.preview?.call_record_id ?? null)
    && (left.preview?.retry_status ?? "") === (right.preview?.retry_status ?? "")
    && sameAttempt(left.preview?.attempt, right.preview?.attempt);
}

/** 比较活动列表的结构字段：正文/思考/速率增量变化不改变结构，不触发顶层视图重渲染。 */
export function sameActivityStructure(
  previous: readonly ReplyActivity[],
  next: readonly ReplyActivity[],
): boolean {
  if (previous === next) return true;
  if (previous.length !== next.length) return false;
  for (let index = 0; index < previous.length; index += 1) {
    if (!sameActivityMeta(previous[index], next[index])) return false;
  }
  return true;
}

function sameActivityContent(left: ReplyActivity, right: ReplyActivity): boolean {
  if (left === right) return true;
  if (!sameActivityMeta(left, right)) return false;
  if (!left.preview || !right.preview) return true;
  return left.preview.text === right.preview.text
    && left.preview.thinking === right.preview.thinking
    && (left.preview.truncated ?? false) === (right.preview.truncated ?? false)
    && (left.preview.first_token_ms ?? null) === (right.preview.first_token_ms ?? null)
    && (left.preview.output_deltas ?? 0) === (right.preview.output_deltas ?? 0)
    && (left.preview.decode_ms ?? null) === (right.preview.decode_ms ?? null);
}

/** 隔离高频 reply.status 增量：纯草稿/遥测按 rAF 合并并只通知订阅叶节点，结构变化同步落盘。 */
export class ReplyActivityStore {
  private items: readonly ReplyActivity[] = [];
  private readonly byHandle = new Map<string, ReplyActivity>();
  private readonly handleListeners = new Map<string, Set<() => void>>();
  private readonly allListeners = new Set<() => void>();
  private readonly dirtyHandles = new Set<string>();
  private dirtyAll = false;
  private scheduledFrame: number | null = null;
  private readonly scheduleFrame: ScheduleFrame;
  private readonly cancelFrame: CancelFrame;

  constructor(
    scheduleFrame: ScheduleFrame = scheduleBrowserFrame,
    cancelFrame: CancelFrame = cancelBrowserFrame,
  ) {
    this.scheduleFrame = scheduleFrame;
    this.cancelFrame = cancelFrame;
  }

  read(handle: string, fallback: ReplyActivity): ReplyActivity {
    return this.byHandle.get(handle) ?? fallback;
  }

  readAll(): readonly ReplyActivity[] {
    return this.items;
  }

  subscribeHandle(handle: string, listener: () => void): () => void {
    const listeners = this.handleListeners.get(handle) ?? new Set();
    listeners.add(listener);
    this.handleListeners.set(handle, listeners);
    return () => {
      listeners.delete(listener);
      if (listeners.size === 0) this.handleListeners.delete(handle);
    };
  }

  subscribeAll(listener: () => void): () => void {
    this.allListeners.add(listener);
    return () => { this.allListeners.delete(listener); };
  }

  /** 写入最新活动快照；返回是否发生结构变化（需要同步到 React 顶层状态）。 */
  publish(next: readonly ReplyActivity[]): boolean {
    const structural = !sameActivityStructure(this.items, next);
    if (!structural && next.length === 0 && this.items.length === 0) return false;

    const changedHandles: string[] = [];
    const nextHandles = new Set<string>();
    const retained: ReplyActivity[] = [];
    for (const item of next) {
      nextHandles.add(item.handle);
      const previous = this.byHandle.get(item.handle);
      if (previous && sameActivityContent(previous, item)) {
        retained.push(previous);
      } else {
        retained.push(item);
        changedHandles.push(item.handle);
      }
    }
    for (const handle of this.byHandle.keys()) {
      if (!nextHandles.has(handle)) changedHandles.push(handle);
    }
    if (!structural && changedHandles.length === 0) return false;

    this.byHandle.clear();
    for (const item of retained) this.byHandle.set(item.handle, item);
    this.items = retained;

    if (structural) {
      const notifyHandles = new Set(this.dirtyHandles);
      for (const handle of changedHandles) notifyHandles.add(handle);
      this.cancelScheduledFrame();
      this.dirtyHandles.clear();
      this.dirtyAll = false;
      this.notify(notifyHandles, true);
      return true;
    }

    for (const handle of changedHandles) this.dirtyHandles.add(handle);
    this.dirtyAll = true;
    if (this.scheduledFrame === null) {
      this.scheduledFrame = this.scheduleFrame(() => this.flush());
    }
    return false;
  }

  clear(): void {
    this.cancelScheduledFrame();
    this.dirtyHandles.clear();
    this.dirtyAll = false;
    if (this.items.length === 0 && this.byHandle.size === 0) return;
    const removed = new Set(this.byHandle.keys());
    this.byHandle.clear();
    this.items = [];
    this.notify(removed, true);
  }

  private flush(): void {
    this.scheduledFrame = null;
    const handles = new Set(this.dirtyHandles);
    const notifyAll = this.dirtyAll;
    this.dirtyHandles.clear();
    this.dirtyAll = false;
    this.notify(handles, notifyAll);
  }

  private cancelScheduledFrame(): void {
    if (this.scheduledFrame === null) return;
    this.cancelFrame(this.scheduledFrame);
    this.scheduledFrame = null;
  }

  private notify(handles: ReadonlySet<string>, notifyAll: boolean): void {
    for (const handle of handles) {
      const listeners = this.handleListeners.get(handle);
      if (!listeners) continue;
      for (const listener of [...listeners]) listener();
    }
    if (notifyAll) {
      for (const listener of [...this.allListeners]) listener();
    }
  }
}

export const ReplyActivityStoreContext = createContext<ReplyActivityStore | null>(null);

/** 订阅单个正在生成的回复活动，仅让对应气泡随 rAF 更新。 */
export function useLiveReplyActivity(handle: string, fallback: ReplyActivity): ReplyActivity {
  const store = useContext(ReplyActivityStoreContext);
  const subscribe = useCallback(
    (listener: () => void) => (store ? store.subscribeHandle(handle, listener) : noopUnsubscribe),
    [handle, store],
  );
  const getSnapshot = useCallback(
    () => (store ? store.read(handle, fallback) : fallback),
    [fallback, handle, store],
  );
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

/** 订阅完整实时活动列表，供自动滚动等非渲染叶节点读取最新草稿长度。 */
export function useLiveReplyActivities(fallback: readonly ReplyActivity[]): readonly ReplyActivity[] {
  const store = useContext(ReplyActivityStoreContext);
  const subscribe = useCallback(
    (listener: () => void) => (store ? store.subscribeAll(listener) : noopUnsubscribe),
    [store],
  );
  const getSnapshot = useCallback(
    () => (store ? store.readAll() : fallback),
    [fallback, store],
  );
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}
