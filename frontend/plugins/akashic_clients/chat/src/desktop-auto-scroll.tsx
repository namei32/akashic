import { ArrowDown } from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { useStickToBottomContext } from "use-stick-to-bottom";

import type { ChatMessage } from "./chat-message";
import { MarqueeText } from "./marquee-text";
import type { StreamProjectionStore } from "./stream-projection";
import { isGeneratingChatStatus, type ChatStatus } from "./web-chat-status";
import { chatLayout, subscribeChatLayout } from "./chat-layout";
import type { ReplyActivity, TimelineMessage } from "./message-timeline";
import { useLiveReplyActivities } from "./reply-activity-store";
import { useExitPresence } from "./presence";
import type { TimelineVirtualHandle } from "./use-timeline-virtual-window";

// 每个滚动容器对应当前锚定回合的释放函数；点击「回到底部 / 还在生成」时解除锁定。
const turnAnchorReleasers = new WeakMap<HTMLElement, () => void>();

export function DesktopAutoScroll({
  sessionId,
  messages,
  status,
  streamStore,
  timelineMessages,
  replyActivities,
}: {
  sessionId: string;
  messages: ChatMessage[];
  status: ChatStatus;
  streamStore: StreamProjectionStore<ChatMessage>;
  timelineMessages: TimelineMessage[];
  replyActivities: ReplyActivity[];
}) {
  const { contentRef, escapedFromLock, isAtBottom, scrollRef, scrollToBottom, stopScroll } = useStickToBottomContext();
  const lastMessageCountRef = useRef(messages.length);
  const anchoredAnswerRef = useRef("");
  const turnAnchoredRef = useRef(false);
  const baselineLastMessage = messages.at(-1);
  const baselineLastMessageId = baselineLastMessage?.id;
  const subscribe = useCallback(
    (listener: () => void) => baselineLastMessageId
      ? streamStore.subscribe(baselineLastMessageId, listener)
      : () => {},
    [baselineLastMessageId, streamStore],
  );
  const getSnapshot = useCallback(
    () => baselineLastMessage
      ? streamStore.read(baselineLastMessage.id, baselineLastMessage)
      : undefined,
    [baselineLastMessage, streamStore],
  );
  const lastMessage = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const liveReplyActivities = useLiveReplyActivities(replyActivities);
  const lastBlock = lastMessage?.blocks.at(-1);
  const scrollKey = [
    messages.length,
    lastMessage?.id ?? "",
    lastMessage?.content.length ?? 0,
    lastMessage?.blocks.length ?? 0,
    lastBlock && lastBlock.kind !== "tool" ? lastBlock.content.length : "",
    timelineMessages.at(-1)?.id ?? "",
    ...liveReplyActivities.map((item) => `${item.handle}:${item.preview?.message_id}:${item.preview?.text.length}:${item.preview?.thinking.length}`),
  ].join(":");
  const lastMessageRole = lastMessage?.role;

  // 必要 effect：登记当前滚动容器的锚定释放函数（纯外部映射同步）
  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller) return;
    const release = () => {
      turnAnchoredRef.current = false;
      delete scroller.dataset.turnAnchored;
    };
    turnAnchorReleasers.set(scroller, release);
    return () => {
      if (turnAnchorReleasers.get(scroller) === release) turnAnchorReleasers.delete(scroller);
      delete scroller.dataset.turnAnchored;
    };
  }, [scrollRef]);

  // 必要 effect：新用户消息发出时把用户消息锚定在阅读区顶缘且后续不自动跟随；其余贴底状态下跟随到底部
  useEffect(() => {
    const hasNewUserMessage = messages.length > lastMessageCountRef.current && lastMessageRole === "user";
    lastMessageCountRef.current = messages.length;

    if (hasNewUserMessage) {
      const scroller = scrollRef.current;
      const content = contentRef.current;
      if (scroller && content) {
        scroller.closest(".chat-main")?.classList.remove("is-reading");
        holdTurnRoom(scroller, content);
        turnAnchoredRef.current = true;
        scroller.dataset.turnAnchored = "true";
        stopScroll();
        const start = latestTurnStart(scroller);
        if (start) {
          const key = start.dataset.messageId ?? "";
          if (key) anchoredAnswerRef.current = key;
          const targetTop = Math.max(0, scroller.scrollTop + offsetToReadingTop(scroller, start));
          if (Math.abs(targetTop - scroller.scrollTop) > 1) {
            const reduce = media("(prefers-reduced-motion: reduce)").matches;
            scroller.scrollTo({ top: targetTop, behavior: reduce ? "auto" : "smooth" });
          }
        }
      }
      return;
    }

    if (turnAnchoredRef.current || scrollRef.current?.dataset.sessionSwitching) return;

    if (isAtBottom && !escapedFromLock) {
      void scrollToBottom({ animation: "instant", ignoreEscapes: false });
    }
  }, [contentRef, escapedFromLock, isAtBottom, lastMessageRole, messages.length, scrollKey, scrollRef, status, scrollToBottom, stopScroll]);

  // 必要 effect：锚定回合期间阻止 use-stick-to-bottom 因平滑向下滚动重新锁回贴底跟随
  useLayoutEffect(() => {
    if (turnAnchoredRef.current && (isAtBottom || !escapedFromLock)) stopScroll();
  }, [escapedFromLock, isAtBottom, stopScroll]);

  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller) return;
    let timer = 0;
    const onScroll = () => {
      if (!turnAnchoredRef.current) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        timer = 0;
        if (turnAnchoredRef.current) stopScroll();
      }, 1);
    };
    scroller.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      window.clearTimeout(timer);
      scroller.removeEventListener("scroll", onScroll);
    };
  }, [scrollRef, stopScroll]);

  // 必要 effect：换会话或提问已全部移除时撤掉留白；首条消息获配 ID 不算换会话。
  const roomSessionRef = useRef(sessionId);
  useLayoutEffect(() => {
    const previous = roomSessionRef.current;
    roomSessionRef.current = sessionId;
    const content = contentRef.current;
    const scroller = scrollRef.current;
    if (previous && previous !== sessionId) {
      turnAnchoredRef.current = false;
      anchoredAnswerRef.current = "";
      if (scroller) delete scroller.dataset.turnAnchored;
    }
    if (content?.style.minHeight && ((previous && previous !== sessionId) || !latestTurnStart(content))) {
      content.style.minHeight = "";
    }
  }, [contentRef, scrollRef, sessionId, messages.length, timelineMessages.length, replyActivities.length]);

  // 必要 effect：视口尺寸、标题栏收放或上方折叠变化时实时校准留白，避免上方收起后底部留下大片无效空白
  useEffect(() => {
    const scroller = scrollRef.current;
    const content = contentRef.current;
    if (!scroller || !content) return;
    let frame = 0;
    const sync = () => {
      frame = 0;
      if (content.style.minHeight) holdTurnRoom(scroller, content);
    };
    const schedule = () => {
      if (content.style.minHeight && !frame) frame = window.requestAnimationFrame(sync);
    };
    const resizeObserver = new ResizeObserver(schedule);
    resizeObserver.observe(scroller);
    resizeObserver.observe(content);
    const contentMutation = new MutationObserver(schedule);
    contentMutation.observe(content, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["open", "aria-expanded", "data-state", "hidden", "class"],
    });
    const main = scroller.closest(".chat-main");
    const heading = main?.querySelector(".conversation-heading");
    content.addEventListener("transitionend", schedule);
    heading?.addEventListener("transitionend", schedule);
    return () => {
      window.cancelAnimationFrame(frame);
      resizeObserver.disconnect();
      contentMutation.disconnect();
      content.removeEventListener("transitionend", schedule);
      heading?.removeEventListener("transitionend", schedule);
    };
  }, [contentRef, scrollRef]);

  const generating = isGeneratingChatStatus(status);
  const followingRef = useRef(false);
  // 必要 effect：把贴底状态同步给滚动监听；用户已经读过回答开头后自己滚开，这条回答不再接管
  useEffect(() => {
    followingRef.current = isAtBottom && !escapedFromLock && !turnAnchoredRef.current;
    const scroller = scrollRef.current;
    const answer = scroller && generating && escapedFromLock ? currentAnswer(scroller) : undefined;
    if (scroller && answer && offsetToReadingTop(scroller, answer.element) <= 0) anchoredAnswerRef.current = answer.key;
  }, [escapedFromLock, generating, isAtBottom, scrollRef]);

  // 必要 effect：长回答在贴底跟随中把停靠点顶到阅读区顶缘时停下，读者从开头读起。
  // 正文由逐字动画长出、不经过 React 状态，只能在跟随产生的滚动里检查。
  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller || !generating) return;
    const onScroll = () => {
      if (turnAnchoredRef.current) return;
      const answer = anchorableAnswer(scroller, anchoredAnswerRef.current);
      if (!answer || !followingRef.current) return;
      anchoredAnswerRef.current = answer.key;
      stopScroll();
      scroller.scrollTop += answer.offset;
    };
    scroller.addEventListener("scroll", onScroll, { passive: true });
    return () => scroller.removeEventListener("scroll", onScroll);
  }, [generating, scrollRef, stopScroll]);

  return null;
}

// MediaQueryList 的 matches 是实时的；每个滚动帧重新 matchMedia 会重复解析查询，这里只建一次。
const mediaLists = new Map<string, MediaQueryList>();
function media(query: string): MediaQueryList {
  let list = mediaLists.get(query);
  if (!list) {
    list = window.matchMedia(query);
    mediaLists.set(query, list);
  }
  return list;
}

// 浮在滚动区上方的标题栏会遮住内容顶部；返回被遮挡的高度加 8px 呼吸。
// 窄屏收放标题栏有过渡动画，同步参考 CSS 的 --heading-cover 目标值，避免首帧读到过渡中高度。
function readingTopInset(scroller: HTMLElement): number {
  const main = scroller.closest(".chat-main");
  const heading = main?.querySelector<HTMLElement>(".conversation-heading");
  const geomCovered = heading ? heading.getBoundingClientRect().bottom - scroller.getBoundingClientRect().top : 0;
  const cssCovered = main && chatLayout().narrow && !main.classList.contains("is-empty") && !main.classList.contains("is-reading") ? 57 : 0;
  return Math.max(0, geomCovered, cssCovered) + 8;
}

// 元素顶部需要滚动多少才能停在阅读区顶缘。
function offsetToReadingTop(scroller: HTMLElement, element: HTMLElement): number {
  return element.getBoundingClientRect().top - scroller.getBoundingClientRect().top - readingTopInset(scroller);
}

// 跟随停在哪里：统一停在本轮提问，问题与回答开头同屏；仅在会话没有提问行时退回回答起点。
function currentAnswer(scroller: HTMLElement) {
  const element = latestTurnStart(scroller)
    ?? Array.from(scroller.querySelectorAll<HTMLElement>(".reply-activity, .web-message-anchor.streaming")).at(-1);
  const key = element?.dataset.messageId ?? element?.dataset.replyHandle ?? "";
  return element && key ? { element, key } : undefined;
}

// 正在生成的回答一旦把停靠点顶到阅读区顶缘，就返回它的身份与回退距离。
function anchorableAnswer(scroller: HTMLElement, anchored: string) {
  const answer = currentAnswer(scroller);
  if (!answer || answer.key === anchored) return null;
  const offset = offsetToReadingTop(scroller, answer.element);
  // 留白把提问停在顶缘时偏移是 0 到 1px 的小数，也算到达；否则要等写满后多跟一行再退回来。
  return offset <= 1 ? { key: answer.key, offset: Math.min(0, offset) } : null;
}

// 每一轮提问的锚点；"最新一轮"按钮与提问目录共用。
const TURN_START = ".web-message-anchor.timeline-input, .web-message-anchor.user";

function latestTurnStart(scroller: HTMLElement): HTMLElement | undefined {
  return Array.from(scroller.querySelectorAll<HTMLElement>(TURN_START)).at(-1);
}

function lastVisibleContentElement(content: HTMLElement): HTMLElement | null {
  for (let node = content.lastElementChild; node; node = node.previousElementSibling) {
    if (node instanceof HTMLElement && !node.hidden && node.getBoundingClientRect().height > 0) {
      return node;
    }
  }
  return null;
}

function readingBottomEdge(scroller: HTMLElement): number {
  const box = scroller.getBoundingClientRect();
  const composer = scroller.closest(".chat-main")?.querySelector<HTMLElement>(".composer-wrap")?.getBoundingClientRect();
  if (composer && composer.height > 0 && composer.top > box.top && composer.top < box.bottom) {
    return composer.top;
  }
  return box.bottom;
}

function hasUnseenContentBelow(scroller: HTMLElement, content: HTMLElement | null): boolean {
  const target = content ?? scroller.querySelector<HTMLElement>(".conversation-content");
  if (!target) return false;
  const last = lastVisibleContentElement(target);
  if (!last) return false;
  return last.getBoundingClientRect().bottom > readingBottomEdge(scroller) + 12;
}

// 新一轮提问先给回答留出一屏（参考 Claude Desktop 的 turn room）：内容区的最小高度刚好让提问停在阅读区顶缘。
// 回答在留白里长出，滚动高度不变，贴底跟随无事可做，屏幕不再随每一行上跳；写满后内容照常增高。
// 留白保留到下一轮提问或换会话：回答落定时撤掉会让滚动区变矮、整屏往下掉。
function holdTurnRoom(scroller: HTMLElement, content: HTMLElement): void {
  const start = latestTurnStart(scroller);
  if (!start) {
    content.style.minHeight = "";
    return;
  }
  // use-stick-to-bottom 停在离真正底部 1px 的位置，多留 1px 让提问正好落在顶缘。
  const room = Math.ceil(
    start.getBoundingClientRect().top - content.getBoundingClientRect().top
    - readingTopInset(scroller) + scroller.clientHeight + 1,
  );
  const next = room > 0 ? `${room}px` : "";
  if (content.style.minHeight !== next) content.style.minHeight = next;
}

/** 离开底部后的返回入口：生成中提示还在写；翻回历史时先回到最新一轮开头，再到底部。 */
export function ReadingReturnButton({ generating, latestTurnId, virtualRef }: { generating: boolean; latestTurnId?: string; virtualRef?: React.RefObject<TimelineVirtualHandle | null> }) {
  const { contentRef, isAtBottom, scrollRef, scrollToBottom, stopScroll } = useStickToBottomContext();
  const [{ latestBelow, unseenBelow, anchored }, setScrollState] = useState({
    latestBelow: false,
    unseenBelow: false,
    anchored: false,
  });

  // 必要 effect：订阅滚动与内容几何，判断最新一轮与真实内容是否还在可视区下方
  useEffect(() => {
    const scroller = scrollRef.current;
    const content = contentRef.current;
    if (!scroller) return;
    let frame = 0;
    const measure = () => {
      frame = 0;
      const start = latestTurnStart(scroller);
      const virtualOffset = latestTurnId && start?.dataset.messageId !== latestTurnId ? virtualRef?.current?.getOffsetTop(latestTurnId) : null;
      const nextLatestBelow = virtualOffset != null ? virtualOffset > scroller.scrollTop + scroller.clientHeight
        : Boolean(start && start.getBoundingClientRect().top > scroller.getBoundingClientRect().bottom);
      const nextUnseenBelow = hasUnseenContentBelow(scroller, content);
      const nextAnchored = Boolean(scroller.dataset.turnAnchored);
      setScrollState((current) =>
        current.latestBelow === nextLatestBelow
        && current.unseenBelow === nextUnseenBelow
        && current.anchored === nextAnchored
          ? current
          : { latestBelow: nextLatestBelow, unseenBelow: nextUnseenBelow, anchored: nextAnchored },
      );
    };
    const schedule = () => { if (!frame) frame = window.requestAnimationFrame(measure); };
    schedule();
    scroller.addEventListener("scroll", schedule, { passive: true });
    const resizeObserver = new ResizeObserver(schedule);
    resizeObserver.observe(scroller);
    if (content) resizeObserver.observe(content);
    const mutationObserver = content ? new MutationObserver(schedule) : null;
    // 流式逐字追加由 ResizeObserver(content) 在换行增高时跟进，不订阅 characterData 避免每字触发几何测量。
    mutationObserver?.observe(content!, { childList: true, subtree: true });
    return () => {
      scroller.removeEventListener("scroll", schedule);
      resizeObserver.disconnect();
      mutationObserver?.disconnect();
      window.cancelAnimationFrame(frame);
    };
  }, [contentRef, generating, latestTurnId, scrollRef, virtualRef]);

  const visible = !((isAtBottom && !anchored) || !unseenBelow);
  const presence = useExitPresence(visible, 180);
  const toTurnStart = latestBelow && !generating;
  const label = generating ? "还在生成" : toTurnStart ? "最新一轮" : "";
  const [lastSnap, setLastSnap] = useState({ generating, label });
  if (visible && (lastSnap.generating !== generating || lastSnap.label !== label)) {
    setLastSnap({ generating, label });
  }
  const shown = visible ? { generating, label } : lastSnap;
  if (!presence.present) return null;
  return <button type="button" className="desktop-scroll-return reading-return"
    data-state={visible ? "open" : "closed"}
    data-label={shown.label ? "true" : undefined}
    aria-hidden={!visible || undefined}
    tabIndex={visible ? undefined : -1}
    aria-label={shown.generating ? "还在生成，滚动到底部" : toTurnStart ? "回到最新一轮开头" : "滚动到底部"}
    onTransitionEnd={presence.onTransitionEnd}
    onClick={() => {
      if (!visible) return;
      const scroller = scrollRef.current;
      const start = scroller ? latestTurnStart(scroller) : undefined;
      if (toTurnStart && scroller && start && (!latestTurnId || start.dataset.messageId === latestTurnId)) {
        scroller.scrollTo({ top: scroller.scrollTop + offsetToReadingTop(scroller, start), behavior: "smooth" });
      } else if (toTurnStart && scroller && latestTurnId && virtualRef?.current?.scrollToMessageId(latestTurnId, "start")) {
        stopScroll();
        settleAtReadingTop(scroller, latestTurnId);
      } else {
        if (scroller) turnAnchorReleasers.get(scroller)?.();
        void scrollToBottom();
      }
    }}>
    {shown.generating ? <i className="reading-return__live" aria-hidden="true" /> : null}
    {shown.label ? <span>{shown.label}</span> : null}
    <ArrowDown size={16} aria-hidden="true" />
  </button>;
}

// 焦点在输入框时 PageUp/PageDown 翻对话（参考 Slack、Discord）：发送后焦点留在输入框，不必先点进消息区才能往回读。
// 草稿本身长到能滚动时仍交给输入框；一页是标题条与输入卡之间的可见高度，留 48px 重叠以便接着读。
export function ComposerPageKeys() {
  const { scrollRef, stopScroll } = useStickToBottomContext();

  // 必要 effect：输入框在 Conversation 之外，只能在 document 上接它的按键。
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.key !== "PageUp" && event.key !== "PageDown") || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      // 输入法组合中翻的是候选页（Safari 确认候选时还会补发 keyCode 229）；别处已处理的按键也不接管。
      if (event.isComposing || event.keyCode === 229 || event.defaultPrevented) return;
      const input = event.target;
      const scroller = scrollRef.current;
      if (!(input instanceof HTMLTextAreaElement) || !input.closest(".composer") || !scroller) return;
      if (input.scrollHeight > input.clientHeight + 1) return;
      event.preventDefault();
      const heading = scroller.closest(".chat-main")?.querySelector(".conversation-heading")?.getBoundingClientRect();
      const composer = input.closest(".composer-wrap")?.getBoundingClientRect();
      const frame = scroller.getBoundingClientRect();
      const top = Math.max(frame.top, heading?.bottom ?? frame.top);
      const bottom = Math.min(frame.bottom, composer && composer.height > 0 ? composer.top : frame.bottom);
      const page = Math.max(bottom - top - 48, 120);
      // 往回翻要先解除贴底跟随，否则生成中下一帧又被拉回底部。
      if (event.key === "PageUp") stopScroll();
      scroller.scrollBy({ top: event.key === "PageUp" ? -page : page, behavior: "smooth" });
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [scrollRef, stopScroll]);
  return null;
}

// 点开或收起折叠行（工具、思考、长提问等）时离开贴底跟随：贴底时内容一变高就被拉回底部，
// 刚点的那一行从指尖下往上跑，展开的内容还会被吸顶行盖住。离开后由「回到底部」按钮接回。
export function ToggleKeepsPlace() {
  const { scrollRef, stopScroll } = useStickToBottomContext();

  // 必要 effect：折叠行散在各条消息与插件里，只能在 document 捕获阶段统一接点击，赶在展开改变高度之前。
  useEffect(() => {
    const onClick = (event: MouseEvent) => {
      const scroller = scrollRef.current;
      // 只认真正的展开/收起控件：带 aria-haspopup 的是弹层入口（如回想按钮），
      // 点开只是往 body 挂一个浮层，消息区高度不变，不该让这一轮丢跟随。
      const target = event.target instanceof Element ? event.target.closest("[aria-expanded]:not([aria-haspopup]), summary") : null;
      if (scroller && target && scroller.contains(target)) stopScroll();
    };
    document.addEventListener("click", onClick, true);
    return () => document.removeEventListener("click", onClick, true);
  }, [scrollRef, stopScroll]);
  return null;
}

/** 窄屏阅读态：向下读时收起浮动标题栏，向上翻或回到顶部时放回。 */
export function NarrowReadingChrome() {
  const { scrollRef } = useStickToBottomContext();

  // 必要 effect：订阅滚动方向并切换 chat-main 的阅读态 class（纯 DOM 副作用，不触发渲染）
  useEffect(() => {
    const scroller = scrollRef.current;
    const main = scroller?.closest(".chat-main");
    if (!scroller || !main) return;
    let last = scroller.scrollTop;
    let touchedAt = Number.NEGATIVE_INFINITY;
    // 只认用户手势带来的滚动（含松手后的惯性）；贴底跟随、加载定位等程序滚动不收起标题栏。
    const onInput = () => { touchedAt = performance.now(); };
    const onScroll = () => {
      const top = scroller.scrollTop;
      const delta = top - last;
      last = top;
      if (!chatLayout().narrow || top < 64) main.classList.remove("is-reading");
      else if (performance.now() - touchedAt > 1200) return;
      else if (delta > 8) main.classList.add("is-reading");
      else if (delta < -8) main.classList.remove("is-reading");
    };
    // 轻点没有 touchmove，不会把随后到来的程序滚动误认为用户在下滑。
    const inputs = ["touchmove", "wheel"] as const;
    inputs.forEach((type) => scroller.addEventListener(type, onInput, { passive: true }));
    scroller.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      inputs.forEach((type) => scroller.removeEventListener(type, onInput));
      scroller.removeEventListener("scroll", onScroll);
      main.classList.remove("is-reading");
    };
  }, [scrollRef]);
  return null;
}

// 视口外的消息先按估算高度占位，靠近视口才换成完整内容；一次算好的目标会随之漂移。
// 瞬时跳到目标后逐帧复测并校正，连续两帧稳定或 12 帧后停止。
function settleAtReadingTop(scroller: HTMLElement, target: HTMLElement | string) {
  let frames = 0;
  let stable = 0;
  const step = () => {
    const anchor = typeof target === "string"
      ? scroller.querySelector<HTMLElement>(`.web-message-anchor[data-message-id="${CSS.escape(target)}"]`) : target;
    if (anchor) {
      const offset = offsetToReadingTop(scroller, anchor);
      if (Math.abs(offset) > 1) {
        scroller.scrollTop += offset;
        stable = 0;
      } else stable += 1;
    }
    frames += 1;
    if (stable < 2 && frames < 16 && (typeof target === "string" || target.isConnected)) window.requestAnimationFrame(step);
  };
  step();
}

export interface TurnRailItem { id: string; preview: string }
interface TurnSegment extends TurnRailItem { anchor?: HTMLElement }

// 提问目录只在右侧留白放得下刻度的宽屏指针设备上出现，与样式表同一条件（指针设备 + 聊天宽度至少 1200px）。
const TURN_RAIL_POINTER = "(hover: hover) and (pointer: fine)";

function subscribeTurnRailMedia(onChange: () => void): () => void {
  const list = media(TURN_RAIL_POINTER);
  list.addEventListener("change", onChange);
  const stopLayout = subscribeChatLayout(onChange);
  return () => { list.removeEventListener("change", onChange); stopLayout(); };
}

// 当前已载入的每一轮提问，按文档顺序；预览取气泡文字的第一行。
function turnSegments(scroller: HTMLElement): TurnSegment[] {
  return Array.from(scroller.querySelectorAll<HTMLElement>(TURN_START))
    .map((anchor) => ({
      id: anchor.dataset.messageId ?? "",
      preview: (anchor.querySelector(".user-bubble")?.textContent ?? "").trim().replace(/\s+/g, " ").slice(0, 80),
      anchor,
    }))
    .filter((segment) => segment.id && segment.preview);
}

// 读到哪一轮：贴底时是最后一轮；否则按虚拟偏移或已挂载锚点二分找越过阅读线的最后一轮提问。
function activeTurn(scroller: HTMLElement, segments: readonly TurnSegment[], virtual: TimelineVirtualHandle | null): string {
  if (!segments.length) return "";
  if (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 2) return segments.at(-1)?.id ?? "";
  const scrollerTop = scroller.getBoundingClientRect().top;
  const line = scroller.scrollTop + scroller.clientHeight / 3;
  let low = 0;
  let high = segments.length - 1;
  let found = 0;
  while (low <= high) {
    const middle = (low + high) >> 1;
    const segment = segments[middle];
    const virtualTop = virtual?.getOffsetTop(segment.id);
    const anchor = virtualTop == null ? (segment.anchor?.isConnected ? segment.anchor
      : scroller.querySelector<HTMLElement>(`.web-message-anchor[data-message-id="${CSS.escape(segment.id)}"]`)) : null;
    const top = virtualTop ?? (anchor ? anchor.getBoundingClientRect().top - scrollerTop + scroller.scrollTop : null);
    if (top !== null && top <= line) {
      found = middle;
      low = middle + 1;
    } else high = middle - 1;
  }
  return segments[found]?.id ?? "";
}

/** 宽屏右侧的提问目录：每轮一道刻度，悬停或聚焦展开为提问列表，点选停到那一轮开头。 */
export function TurnRail({ revision, turns, virtualRef }: { revision: string; turns?: readonly TurnRailItem[]; virtualRef?: React.RefObject<TimelineVirtualHandle | null> }) {
  const { scrollRef, stopScroll } = useStickToBottomContext();
  const [domSegments, setDomSegments] = useState<TurnSegment[]>([]);
  const [active, setActive] = useState("");
  const [open, setOpen] = useState(false);
  const closeTimer = useRef(0);
  const wide = useSyncExternalStore(subscribeTurnRailMedia, () => media(TURN_RAIL_POINTER).matches && chatLayout().wide);
  const segments: readonly TurnSegment[] = turns ?? domSegments;

  // 必要 effect：消息变化后从 DOM 取提问列表，并随滚动同步当前所在的一轮；窄屏与触屏不挂监听
  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller || !wide) return;
    let frame = 0;
    let current: readonly TurnSegment[] = turns ?? [];
    const sync = () => {
      frame = 0;
      setActive(activeTurn(scroller, current, virtualRef?.current ?? null));
    };
    const collect = window.requestAnimationFrame(() => {
      if (!turns) { current = turnSegments(scroller); setDomSegments([...current]); }
      sync();
    });
    const onScroll = () => { if (!frame) frame = window.requestAnimationFrame(sync); };
    scroller.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      window.cancelAnimationFrame(collect);
      window.cancelAnimationFrame(frame);
      scroller.removeEventListener("scroll", onScroll);
    };
  }, [revision, scrollRef, turns, virtualRef, wide]);
  useEffect(() => () => window.clearTimeout(closeTimer.current), []);
  const listRef = useRef<HTMLOListElement>(null);
  // 必要 effect：展开时把当前一轮滚进列表视野（长会话的列表超过 60vh）
  useEffect(() => {
    if (open) listRef.current?.querySelector("[aria-current]")?.scrollIntoView({ block: "nearest" });
  }, [open]);

  if (!wide || segments.length < 3) return null;
  const show = () => { window.clearTimeout(closeTimer.current); setOpen(true); };
  const hide = () => { window.clearTimeout(closeTimer.current); closeTimer.current = window.setTimeout(() => setOpen(false), 150); };
  const jump = (segment: TurnSegment) => {
    const scroller = scrollRef.current;
    if (!scroller) return;
    const anchor = segment.anchor?.isConnected ? segment.anchor
      : scroller.querySelector<HTMLElement>(`.web-message-anchor[data-message-id="${CSS.escape(segment.id)}"]`);
    // 离开贴底跟随，否则生成中的回答会把视图拉回底部。
    stopScroll();
    if (!anchor) virtualRef?.current?.scrollToMessageId(segment.id, "start");
    settleAtReadingTop(scroller, anchor ?? segment.id);
    setActive(segment.id);
    setOpen(false);
  };
  return <nav className="turn-rail" aria-label="按提问跳转" data-open={open || undefined}
    onMouseEnter={show} onMouseLeave={hide} onFocus={show}
    onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) hide(); }}
    onKeyDown={(event) => {
      if (event.key !== "Escape") return;
      // 收起后列表不可见，焦点不能留在里面；交还给输入框，与"读回复时直接打字"同一落点。
      setOpen(false);
      const composer = document.querySelector<HTMLTextAreaElement>(".composer-wrap textarea");
      if (composer) composer.focus({ preventScroll: true });
      else (document.activeElement as HTMLElement | null)?.blur();
    }}>
    <div className="turn-rail__ticks" aria-hidden="true">
      {segments.map((segment) => <i key={segment.id} data-active={segment.id === active || undefined} />)}
    </div>
    <ol ref={listRef} className="turn-rail__list">
      {segments.map((segment) => <li key={segment.id}>
        <button type="button" aria-current={segment.id === active ? "true" : undefined}
          tabIndex={open ? 0 : segment.id === active ? 0 : -1} onClick={() => jump(segment)}><MarqueeText>{segment.preview}</MarqueeText></button>
      </li>)}
    </ol>
  </nav>;
}

interface ReadingPosition {
  id: string;
  offset: number;
  seq?: number;
}

// 本标签页内每个会话读到哪里；贴近底部时不记，回来照常贴底。按最近使用保留 50 个会话并同步到 sessionStorage。
const READING_POSITIONS_KEY = "akashic.chat.reading-positions";
const READING_POSITIONS_LIMIT = 50;
const READING_PERSIST_DEBOUNCE_MS = 500;
const readingPositions = loadReadingPositions();
let readingPersistTimer = 0;
let readingPersistDirty = false;
let readingPageHideBound = false;

function loadReadingPositions(): Map<string, ReadingPosition> {
  const map = new Map<string, ReadingPosition>();
  try {
    const raw = window.sessionStorage.getItem(READING_POSITIONS_KEY);
    if (!raw) return map;
    const entries: unknown = JSON.parse(raw);
    if (!Array.isArray(entries)) return map;
    for (const entry of entries) {
      if (!Array.isArray(entry) || entry.length < 2) continue;
      const [key, value] = entry;
      if (typeof key !== "string" || !key || typeof value !== "object" || value === null) continue;
      const candidate = value as Record<string, unknown>;
      if (typeof candidate.id !== "string" || !candidate.id || typeof candidate.offset !== "number" || !Number.isFinite(candidate.offset)) continue;
      const seq = typeof candidate.seq === "number" && Number.isInteger(candidate.seq) && candidate.seq > 0 ? candidate.seq : undefined;
      map.set(key, seq === undefined ? { id: candidate.id, offset: candidate.offset } : { id: candidate.id, offset: candidate.offset, seq });
    }
  } catch (error) {
    if (!(error instanceof DOMException || error instanceof SyntaxError)) throw error;
  }
  return map;
}

function persistReadingPositions(): void {
  if (readingPersistTimer) { window.clearTimeout(readingPersistTimer); readingPersistTimer = 0; }
  if (!readingPersistDirty) return;
  readingPersistDirty = false;
  try {
    if (readingPositions.size === 0) window.sessionStorage.removeItem(READING_POSITIONS_KEY);
    else window.sessionStorage.setItem(READING_POSITIONS_KEY, JSON.stringify([...readingPositions.entries()]));
  } catch (error) {
    if (!(error instanceof DOMException)) throw error;
  }
}

function schedulePersistReadingPositions(): void {
  readingPersistDirty = true;
  if (!readingPageHideBound && typeof window !== "undefined") {
    readingPageHideBound = true;
    window.addEventListener("pagehide", persistReadingPositions);
  }
  if (readingPersistTimer) window.clearTimeout(readingPersistTimer);
  readingPersistTimer = window.setTimeout(persistReadingPositions, READING_PERSIST_DEBOUNCE_MS);
}

function rememberReading(sessionId: string, position: ReadingPosition): void {
  const prev = readingPositions.get(sessionId);
  if (prev && prev.id === position.id && prev.seq === position.seq && Math.abs(prev.offset - position.offset) < 0.5) return;
  readingPositions.delete(sessionId);
  readingPositions.set(sessionId, position);
  if (readingPositions.size > READING_POSITIONS_LIMIT) {
    const oldest = readingPositions.keys().next().value;
    if (oldest !== undefined) readingPositions.delete(oldest);
  }
  schedulePersistReadingPositions();
}

function forgetReading(sessionId: string): void {
  if (!readingPositions.delete(sessionId)) return;
  schedulePersistReadingPositions();
}

// 阅读区顶缘下的第一条可见消息：按文档顺序二分定位，不受窄屏抽屉、浮层或消息间隙遮挡影响。
function readingPosition(scroller: HTMLElement): ReadingPosition | null {
  const anchors = scroller.querySelectorAll<HTMLElement>(".web-message-anchor[data-message-id]");
  if (!anchors.length) return null;
  const box = scroller.getBoundingClientRect();
  const top = box.top + readingTopInset(scroller);
  let low = 0;
  let high = anchors.length - 1;
  let found = anchors.length - 1;
  while (low <= high) {
    const middle = (low + high) >> 1;
    if (anchors[middle].getBoundingClientRect().bottom > top) {
      found = middle;
      high = middle - 1;
    } else low = middle + 1;
  }
  for (let index = found; index < anchors.length; index += 1) {
    const hit = anchors[index];
    const rect = hit.getBoundingClientRect();
    const id = hit.dataset.messageId ?? "";
    if (!id || rect.height <= 0) continue;
    const parsedSeq = Number(hit.dataset.messageSeq);
    const seq = Number.isInteger(parsedSeq) && parsedSeq > 0 ? parsedSeq : undefined;
    return seq === undefined ? { id, offset: rect.top - box.top } : { id, offset: rect.top - box.top, seq };
  }
  return null;
}

// 切换定位落定状态（模块级极简订阅，供 DesktopHistoryLoader 避免在切会话首帧抢跑加载更早一页，不引起父树重渲染）。
let sessionScrollSettled = true;
const settledListeners = new Set<() => void>();
function setSessionScrollSettled(next: boolean): void {
  if (sessionScrollSettled === next) return;
  sessionScrollSettled = next;
  settledListeners.forEach((listener) => listener());
}
function subscribeSessionScrollSettled(listener: () => void): () => void {
  settledListeners.add(listener);
  return () => { settledListeners.delete(listener); };
}

/** 当前会话的初始定位（恢复阅读位置或贴底）是否已落定。 */
export function useSessionScrollSettled(): boolean {
  return useSyncExternalStore(subscribeSessionScrollSettled, () => sessionScrollSettled, () => true);
}

// 当前已稳定就绪的滚动容器与会话 ID；切换前同步抓拍依赖它，避免覆盖尚未恢复完的会话位置。
let activeReadySession: { sessionId: string; scroller: HTMLElement } | null = null;

function snapshotReading(scroller: HTMLElement, sessionId: string): void {
  if (!sessionId || scroller.dataset.sessionSwitching) return;
  const content = scroller.querySelector<HTMLElement>(".conversation-content");
  if (scroller.dataset.turnAnchored) {
    // 提问锚定态底部有 minHeight 留白，不能用 scrollHeight 差值判贴底，改看真实内容是否超出阅读底缘。
    if (hasUnseenContentBelow(scroller, content)) {
      const position = readingPosition(scroller);
      if (position?.id) rememberReading(sessionId, position);
    } else {
      forgetReading(sessionId);
    }
    return;
  }
  const gap = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
  if (gap > 80) {
    const position = readingPosition(scroller);
    if (position?.id) rememberReading(sessionId, position);
  } else {
    forgetReading(sessionId);
  }
}

/** 在切换或离开当前会话前同步抓拍阅读位置（此时旧会话 DOM 与滚动偏移仍完整）。 */
export function captureSessionReading(sessionId: string): void {
  if (!sessionId || activeReadySession?.sessionId !== sessionId) return;
  const { scroller } = activeReadySession;
  if (scroller.isConnected) snapshotReading(scroller, sessionId);
}

interface PendingSwitchTask {
  sessionId: string;
  target: ReadingPosition | null;
  revealed: boolean;
}

const RESTORE_MAX_MS = 850;
const RESTORE_MIN_MS = 560;

/** 切走再切回会话时回到上次读到的位置；没记位置时干净贴底，不继承上一会话的锁态或偏移。 */
export function SessionReadingMemory({
  sessionId,
  ready,
  hasMore = false,
  onRevealMissing,
  virtualRef,
}: {
  sessionId: string;
  ready: string;
  hasMore?: boolean;
  onRevealMissing?: (seq: number) => Promise<void>;
  virtualRef?: React.RefObject<TimelineVirtualHandle | null>;
}) {
  const { contentRef, escapedFromLock, scrollRef, scrollToBottom, stopScroll } = useStickToBottomContext();
  const previousSessionRef = useRef(sessionId);
  const pendingTaskRef = useRef<PendingSwitchTask | null>(null);
  const activeCancelRef = useRef<(() => void) | null>(null);
  const applyingRef = useRef(false);
  const latestRef = useRef({ hasMore, onRevealMissing, escapedFromLock });

  // 必要 effect：同步最新回调与锁态供异步定位循环读取，避免把它们加入会中断恢复的依赖列表
  useLayoutEffect(() => {
    latestRef.current = { hasMore, onRevealMissing, escapedFromLock };
  }, [escapedFromLock, hasMore, onRevealMissing]);

  // 必要 effect：换会话时建立本次切换定位任务、打上切换锁并中止上一会话未完的定位循环
  useLayoutEffect(() => {
    const previous = previousSessionRef.current;
    previousSessionRef.current = sessionId;
    activeCancelRef.current?.();
    activeCancelRef.current = null;
    activeReadySession = null;
    const scroller = scrollRef.current;
    if (!sessionId) {
      pendingTaskRef.current = null;
      applyingRef.current = false;
      if (scroller) delete scroller.dataset.sessionSwitching;
      setSessionScrollSettled(true);
      return;
    }
    // 新会话首条消息获配 ID 不算换会话：保留刚建立的提问顶缘锚定与留白。
    if (!previous && scroller?.dataset.turnAnchored) {
      pendingTaskRef.current = null;
      applyingRef.current = false;
      delete scroller.dataset.sessionSwitching;
      setSessionScrollSettled(true);
      activeReadySession = { sessionId, scroller };
      return;
    }
    const target = readingPositions.get(sessionId) ?? null;
    pendingTaskRef.current = { sessionId, target, revealed: false };
    applyingRef.current = true;
    if (scroller) scroller.dataset.sessionSwitching = "true";
    setSessionScrollSettled(false);
    if (target) stopScroll();
  }, [scrollRef, sessionId, stopScroll]);

  // 必要 effect：卸载时清理活跃定位循环与切换锁
  useEffect(() => () => {
    activeCancelRef.current?.();
    activeCancelRef.current = null;
    activeReadySession = null;
    setSessionScrollSettled(true);
  }, []);

  // 必要 effect：目标会话消息就绪后执行定位（恢复阅读位置或重置锁态贴底）；启动后不因后续 ready 变化中途腰斩
  useLayoutEffect(() => {
    const task = pendingTaskRef.current;
    if (!task || task.sessionId !== sessionId || !ready) return;
    if (activeCancelRef.current) return;

    const finishSettle = (scroller: HTMLElement | null) => {
      pendingTaskRef.current = null;
      applyingRef.current = false;
      if (scroller) delete scroller.dataset.sessionSwitching;
      setSessionScrollSettled(true);
      if (scroller?.isConnected) activeReadySession = { sessionId, scroller };
    };

    const startStickToBottom = () => {
      const scroller = scrollRef.current;
      let cancelled = false;
      let touched = false;
      let frame = 0;
      let frames = 0;
      let stable = 0;
      let nudgedUnlock = false;
      const inputs = ["wheel", "touchmove", "keydown", "pointerdown"] as const;
      const onInput = () => { touched = true; };
      inputs.forEach((type) => window.addEventListener(type, onInput, { passive: true, capture: true }));

      const snapBottom = (el: HTMLElement) => {
        const targetTop = Math.max(0, el.scrollHeight - el.clientHeight);
        // 上一会话残留 escapedFromLock 且恰巧已在最底时，先退 2px 再贴底，让 use-stick-to-bottom 收到向下滚动并解除锁定。
        if (latestRef.current.escapedFromLock && !nudgedUnlock && targetTop >= 2 && Math.abs(el.scrollTop - targetTop) <= 1) {
          nudgedUnlock = true;
          el.scrollTop = targetTop - 2;
          return;
        }
        el.scrollTop = targetTop;
      };

      const cleanup = () => {
        cancelled = true;
        window.cancelAnimationFrame(frame);
        inputs.forEach((type) => window.removeEventListener(type, onInput, { capture: true }));
        if (activeCancelRef.current === cleanup) activeCancelRef.current = null;
      };
      activeCancelRef.current = cleanup;

      if (scroller?.isConnected) {
        snapBottom(scroller);
        void scrollToBottom({ animation: "instant", ignoreEscapes: true });
      }

      const step = () => {
        frame = 0;
        const currentScroller = scrollRef.current;
        if (cancelled || touched || frames >= 12) {
          cleanup();
          finishSettle(currentScroller);
          return;
        }
        frames += 1;
        if (currentScroller?.isConnected) {
          const gap = currentScroller.scrollHeight - currentScroller.scrollTop - currentScroller.clientHeight;
          if (gap > 2 || (latestRef.current.escapedFromLock && !nudgedUnlock)) {
            snapBottom(currentScroller);
            void scrollToBottom({ animation: "instant", ignoreEscapes: true });
            stable = 0;
          } else {
            stable += 1;
          }
          if (stable >= 2 && !latestRef.current.escapedFromLock) {
            cleanup();
            finishSettle(currentScroller);
            return;
          }
        }
        frame = window.requestAnimationFrame(step);
      };
      // 同步已贴底一次；再借几帧吸收 content-visibility / 字体首帧高度变化。
      frame = window.requestAnimationFrame(step);
    };

    const target = task.target;
    if (!target) {
      startStickToBottom();
      return;
    }

    const findAnchor = () => {
      const scroller = scrollRef.current;
      const anchor = scroller?.isConnected
        ? scroller.querySelector<HTMLElement>(`.web-message-anchor[data-message-id="${CSS.escape(target.id)}"]`)
        : null;
      return scroller && anchor ? { scroller, anchor } : null;
    };

    // 目标消息已在可见列表但尚未挂载（虚拟窗口外）时先挂载对齐；不在已载入范围内再按 seq 拉取。
    const immediate = findAnchor();
    const virtualMounted = !immediate && Boolean(virtualRef?.current?.ensureMounted(target.id, target.offset));
    if (!immediate && !virtualMounted && target.seq !== undefined && latestRef.current.hasMore && !task.revealed && latestRef.current.onRevealMissing) {
      task.revealed = true;
      let cancelled = false;
      const cancelReveal = () => {
        cancelled = true;
        if (activeCancelRef.current === cancelReveal) activeCancelRef.current = null;
      };
      activeCancelRef.current = cancelReveal;
      void latestRef.current.onRevealMissing(target.seq).then(
        () => {
          if (cancelled || pendingTaskRef.current !== task) return;
          cancelReveal();
          virtualRef?.current?.ensureMounted(target.id, target.offset);
          window.requestAnimationFrame(() => {
            if (cancelled || pendingTaskRef.current !== task || activeCancelRef.current) return;
            if (!findAnchor()) {
              forgetReading(sessionId);
              task.target = null;
              startStickToBottom();
            }
          });
        },
        () => {
          if (cancelled || pendingTaskRef.current !== task) return;
          cancelReveal();
          forgetReading(sessionId);
          task.target = null;
          startStickToBottom();
        },
      );
      return;
    }

    // 同步首帧定位（paint 前完成，消除闪烁），再用 rAF + ResizeObserver 吸收延迟占位与异步内容展开。
    let stopTimer = 0;
    const keepStopped = () => {
      stopScroll();
      window.clearTimeout(stopTimer);
      // use-stick-to-bottom 的 handleScroll 在 1ms 后可能把向下调位误判成解除锁定，紧随其后补一次 stopScroll。
      stopTimer = window.setTimeout(() => {
        stopTimer = 0;
        if (!cancelled && !touched) stopScroll();
      }, 4);
    };
    const align = (scroller: HTMLElement, anchor: HTMLElement): number => {
      const delta = anchor.getBoundingClientRect().top - scroller.getBoundingClientRect().top - target.offset;
      if (Math.abs(delta) > 1) scroller.scrollTop = Math.max(0, scroller.scrollTop + delta);
      keepStopped();
      return delta;
    };

    const startedAt = performance.now();
    let cancelled = false;
    let touched = false;
    let located = Boolean(immediate);
    let missingFrames = 0;
    let stableFrames = 0;
    let frame = 0;
    if (immediate) align(immediate.scroller, immediate.anchor);

    const inputs = ["wheel", "touchmove", "keydown", "pointerdown"] as const;
    const onInput = () => { touched = true; };
    inputs.forEach((type) => window.addEventListener(type, onInput, { passive: true, capture: true }));

    let resizeObserver: ResizeObserver | null = null;
    const schedule = () => {
      if (!cancelled && !frame) frame = window.requestAnimationFrame(step);
    };
    const cleanup = () => {
      cancelled = true;
      window.cancelAnimationFrame(frame);
      window.clearTimeout(stopTimer);
      frame = 0;
      stopTimer = 0;
      resizeObserver?.disconnect();
      resizeObserver = null;
      inputs.forEach((type) => window.removeEventListener(type, onInput, { capture: true }));
      if (activeCancelRef.current === cleanup) activeCancelRef.current = null;
    };
    activeCancelRef.current = cleanup;

    const currentContent = contentRef.current;
    if (currentContent && typeof ResizeObserver !== "undefined") {
      resizeObserver = new ResizeObserver(schedule);
      resizeObserver.observe(currentContent);
    }

    const step = () => {
      frame = 0;
      const elapsed = performance.now() - startedAt;
      const currentScroller = scrollRef.current;
      if (cancelled || touched || elapsed >= RESTORE_MAX_MS) {
        cleanup();
        if (!located && !touched && !cancelled) {
          forgetReading(sessionId);
          task.target = null;
          startStickToBottom();
          return;
        }
        finishSettle(currentScroller);
        return;
      }
      const found = findAnchor();
      if (found) {
        located = true;
        const delta = align(found.scroller, found.anchor);
        if (Math.abs(delta) <= 1) stableFrames += 1;
        else stableFrames = 0;
        if (stableFrames >= 3 && elapsed >= RESTORE_MIN_MS) {
          cleanup();
          finishSettle(found.scroller);
          return;
        }
      } else if (!located) {
        missingFrames += 1;
        if (missingFrames >= 12) {
          cleanup();
          forgetReading(sessionId);
          task.target = null;
          startStickToBottom();
          return;
        }
      }
      frame = window.requestAnimationFrame(step);
    };
    frame = window.requestAnimationFrame(step);
  }, [contentRef, ready, scrollRef, scrollToBottom, sessionId, stopScroll, virtualRef]);

  // 必要 effect：随滚动与页面离开记录阅读位置（合并到每帧一次）；等待定位与恢复期间绝不覆盖。
  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller || !sessionId || !ready) return;
    let frame = 0;
    const record = () => {
      frame = 0;
      if (pendingTaskRef.current || applyingRef.current || scroller.dataset.sessionSwitching) return;
      snapshotReading(scroller, sessionId);
    };
    const onScroll = () => { if (!frame) frame = window.requestAnimationFrame(record); };
    const flushNow = () => {
      if (frame) { window.cancelAnimationFrame(frame); record(); }
      persistReadingPositions();
    };
    const onHide = () => { if (document.visibilityState === "hidden") flushNow(); };
    scroller.addEventListener("scroll", onScroll, { passive: true });
    scroller.addEventListener("scrollend", flushNow, { passive: true });
    window.addEventListener("pagehide", flushNow);
    document.addEventListener("visibilitychange", onHide);
    return () => {
      window.cancelAnimationFrame(frame);
      scroller.removeEventListener("scroll", onScroll);
      scroller.removeEventListener("scrollend", flushNow);
      window.removeEventListener("pagehide", flushNow);
      document.removeEventListener("visibilitychange", onHide);
    };
  }, [ready, scrollRef, sessionId]);

  return null;
}
