import React from "react";
import { createRoot, type Root } from "react-dom/client";

import { BotStatusDashboard, type BotStatusSnapshot } from "./BotStatusDashboard";

declare global {
  interface Window {
    __VEIDA_MOUNT_BOT_STATUS__?: (
      container: HTMLElement,
      initialData?: BotStatusSnapshot | null,
    ) => () => void;
  }
}

const activeRoots = new WeakMap<HTMLElement, Root>();

export function mountBotStatusDashboard(
  container: HTMLElement,
  initialData: BotStatusSnapshot | null = null,
): () => void {
  let root = activeRoots.get(container);
  if (!root) {
    root = createRoot(container);
    activeRoots.set(container, root);
  }
  root.render(
    <React.StrictMode>
      <BotStatusDashboard initialData={initialData} />
    </React.StrictMode>,
  );

  return () => {
    const existing = activeRoots.get(container);
    if (existing) {
      existing.unmount();
      activeRoots.delete(container);
    }
  };
}

if (typeof window !== "undefined") {
  window.__VEIDA_MOUNT_BOT_STATUS__ = mountBotStatusDashboard;
  window.dispatchEvent(new CustomEvent("veida:bot-status-ready"));
}
