import { Menu } from "lucide-react";
import { memo, useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useExitPresence } from "./presence";
import { DesktopSidebar, type DesktopSidebarProps } from "./desktop-sidebar";
import { GroupFormDialog, type GroupFormRequest } from "./navigation-groups";
import { DestinationFormDialog } from "./navigation-destinations";
import type { DestinationForm } from "@akashic/chat-ui-v1";
import { reportShellOverlay } from "./shell-rail-actions";
import { chatLayerOpen, keyForChat } from "./chat-host";
import { chatLayout, chatPortalRoot, subscribeChatLayout } from "./chat-layout";
import { useSidebarPanelAlert } from "./sidebar-panels";

// 与 styles.css 紧凑外壳媒体块同一条件：不再满足时常驻侧栏回来，抽屉没有存在的理由。

const shown = (element: HTMLElement | null): element is HTMLElement => element !== null && element.isConnected && element.getClientRects().length > 0;
const DRAWER_FOCUSABLE = "a[href], button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex='-1'])";
const DRAWER_SUB_LAYERS = "[role='menu'], [role='listbox'], [data-radix-popper-content-wrapper]";

/** Expose the desktop navigation contract as a modal drawer on narrow viewports. */
export const CompactNavigation = memo(function CompactNavigation(props: DesktopSidebarProps) {
  const [open, setOpen] = useState(false);
  const drawer = useExitPresence(open, 260);
  const [formRequest, setFormRequest] = useState<GroupFormRequest | null>(null);
  const [destinationForm, setDestinationForm] = useState<DestinationForm | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const titleId = useId();
  // 分组对话框不叠在抽屉上：先关抽屉，关完再打开。
  const formAfterClose = useRef<GroupFormRequest | null>(null);
  // 插件面板同理：底部抽屉等导航抽屉关完、焦点处理完再弹出。
  const actionAfterClose = useRef<(() => void) | null>(null);
  const panelAlert = useSidebarPanelAlert();
  const navigationGroups = props.groups;
  const { onSelectSession, onPrefetchSession, destination } = props;
  const destinationOpen = destination?.open;
  const closeThen = useCallback((action: () => void) => {
    setOpen(false);
    action();
  }, []);
  const deferAfterClose = useCallback((action: () => void) => {
    setOpen(false);
    window.requestAnimationFrame(action);
  }, []);
  const selectSession = useCallback((sessionId: string) => {
    onPrefetchSession?.(sessionId);
    deferAfterClose(() => onSelectSession(sessionId));
  }, [deferAfterClose, onPrefetchSession, onSelectSession]);
  // 抽屉关完（焦点回到打开按钮）再执行：插件面板、功能设置这类压在页面上的层要等模态遮罩撤掉才能点。
  const afterClose = useCallback((action: () => void) => {
    actionAfterClose.current = action;
    setOpen(false);
  }, []);
  const overlayOpen = open || formRequest !== null || destinationForm !== null;
  const searchOnOpen = useRef(false);
  // 关闭后回到打开前的位置：快捷键打开时是当时的焦点（输入框里写到一半的草稿，光标位置由 textarea 自己保留），点按钮打开时是按钮。
  const returnFocus = useRef<HTMLElement | null>(null);
  // 必要 effect：常驻侧栏被隐藏时 Ctrl/⌘+K 没有可见的搜索框，改为打开抽屉并聚焦其中的搜索（平板竖屏接键盘）。
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!keyForChat(event) || !chatLayout().compact || !(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey || event.isComposing) return;
      if (event.key.toLowerCase() !== "k") return;
      if (chatLayerOpen()) return;
      event.preventDefault();
      searchOnOpen.current = true;
      returnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      setOpen(true);
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, []);
  // 必要 effect：平板旋转、分屏拖宽时视口离开紧凑断点，抽屉藏了但模态遮罩还压着整页，必须跟着关掉。
  useEffect(() => {
    if (!open) return;
    return subscribeChatLayout(() => { if (!chatLayout().compact) setOpen(false); });
  }, [open]);
  useEffect(() => {
    if (!overlayOpen) return;
    reportShellOverlay(true);
    return () => reportShellOverlay(false);
  }, [overlayOpen]);
  // 必要 effect：轻量模态隔离（仅标 .chat-shell 为 inert/aria-hidden，替代 react-remove-scroll 注入 <style> 重算整页）与焦点往返。
  useLayoutEffect(() => {
    if (!open) return;
    const trigger = triggerRef.current;
    const shell = trigger?.closest<HTMLElement>(".chat-shell") ?? null;
    if (shell) { shell.inert = true; shell.setAttribute("aria-hidden", "true"); }
    const dialog = dialogRef.current;
    if (dialog) {
      if (searchOnOpen.current) {
        searchOnOpen.current = false;
        (dialog.querySelector<HTMLInputElement>(".chat-sidebar__search input") ?? dialog).focus({ preventScroll: true });
      } else dialog.focus({ preventScroll: true });
    }
    return () => {
      if (shell) { shell.inert = false; shell.removeAttribute("aria-hidden"); }
      if (!trigger?.isConnected) return;
      if (formAfterClose.current) { setFormRequest(formAfterClose.current); formAfterClose.current = null; }
      else if (actionAfterClose.current) { trigger.focus({ preventScroll: true }); actionAfterClose.current(); actionAfterClose.current = null; }
      else {
        const composer = document.querySelector<HTMLElement>(".chat-main .composer textarea");
        [returnFocus.current, trigger, composer].find(shown)?.focus({ preventScroll: true });
      }
      returnFocus.current = null;
    };
  }, [open]);
  // 必要 effect：抽屉打开期间处理 Escape 关闭与 Tab 焦点环。
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || chatLayerOpen(DRAWER_SUB_LAYERS)) return;
      if (event.key === "Escape") {
        if (event.target instanceof HTMLInputElement && dialogRef.current?.contains(event.target) && event.target.value) return;
        event.preventDefault(); setOpen(false);
      } else if (event.key === "Tab" && dialogRef.current) {
        const focusable = [...dialogRef.current.querySelectorAll<HTMLElement>(DRAWER_FOCUSABLE)].filter(shown);
        if (!focusable.length) { event.preventDefault(); dialogRef.current.focus({ preventScroll: true }); return; }
        const first = focusable[0], last = focusable[focusable.length - 1], active = document.activeElement as HTMLElement | null;
        const outside = !active || !dialogRef.current.contains(active);
        if (event.shiftKey && (outside || active === first || active === dialogRef.current)) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && (outside || active === last)) { event.preventDefault(); first.focus(); }
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open]);

  return <>
    <button ref={triggerRef} className="compact-navigation-trigger" type="button" data-alert={panelAlert || undefined}
      aria-label={panelAlert ? "打开导航，插件面板有提醒" : "打开导航"} onClick={() => {
      returnFocus.current = triggerRef.current;
      setOpen(true);
    }}>
      <Menu aria-hidden="true" size={20} />
    </button>
    {drawer.present ? createPortal(<>
      <div data-chat-modal="" data-state={open ? "open" : "closed"} aria-hidden="true"
        className="ak-dialog-overlay fixed inset-0 z-50 !animate-none compact-navigation-overlay"
        onPointerDown={(event) => event.preventDefault()} onClick={() => setOpen(false)} />
      <div ref={dialogRef} role="dialog" aria-modal="true" aria-labelledby={titleId} tabIndex={-1}
        data-state={open ? "open" : "closed"} inert={!open ? true : undefined}
        className="fixed z-50 compact-navigation-dialog" onTransitionEnd={drawer.onTransitionEnd}>
        <h2 id={titleId} className="sr-only">Akashic 导航</h2>
        <DesktopSidebar
          {...props}
          compactDrawer
          groups={navigationGroups ? {
            ...navigationGroups,
            startChat: (ref) => closeThen(() => navigationGroups.startChat(ref)),
            onOpenForm: (request) => {
              formAfterClose.current = request;
              setOpen(false);
            },
          } : undefined}
          destination={destination ? {
            ...destination,
            open: (sessionId) => {
              if (sessionId) onPrefetchSession?.(sessionId);
              deferAfterClose(() => destinationOpen?.(sessionId));
            },
          } : undefined}
          onOpenDestinationForm={(form) => afterClose(() => setDestinationForm(form))}
          onSelectSession={selectSession}
          onNewChat={() => closeThen(props.onNewChat)}
          onOpenPanels={afterClose}
          onRailAction={afterClose}
        />
      </div>
    </>, chatPortalRoot()) : null}
    {destinationForm && props.destination?.source ? <DestinationFormDialog source={props.destination.source} form={destinationForm}
      controls={{ reload: props.destination.reload, open: props.destination.open, openForm: setDestinationForm }}
      onClose={() => { setDestinationForm(null); props.destination?.reload(); }} /> : null}
    {formRequest && navigationGroups ? <GroupFormDialog request={formRequest} groups={navigationGroups}
      onClose={() => setFormRequest(null)} onCloseFocus={() => triggerRef.current?.focus()} /> : null}
  </>;
});
