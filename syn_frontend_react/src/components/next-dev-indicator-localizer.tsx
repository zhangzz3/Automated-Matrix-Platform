"use client";

import { useEffect } from "react";

const DEV_INDICATOR_TEXT: Record<string, string> = {
  Route: "路由",
  Static: "静态",
  Dynamic: "动态",
  Turbopack: "构建引擎",
  Enabled: "已启用",
  Disabled: "已禁用",
  "Route Info": "路由信息",
  Preferences: "偏好设置",
  "Route Info ": "路由信息",
  "Preferences ": "偏好设置",
  Server: "服务端",
  Client: "客户端",
  "Open in editor": "在编辑器中打开",
  Theme: "主题",
  "Select your theme preference.": "选择开发工具主题。",
  "Select your theme preference": "选择开发工具主题",
  System: "跟随系统",
  Light: "浅色",
  Dark: "深色",
  Position: "位置",
  "Adjust the placement of your dev tools.": "调整开发工具显示位置。",
  "Adjust the placement of your dev tools": "调整开发工具显示位置",
  "Bottom Left": "左下角",
  "Bottom Right": "右下角",
  "Top Left": "左上角",
  "Top Right": "右上角",
  Size: "大小",
  "Adjust the size of your dev tools.": "调整开发工具显示大小。",
  "Adjust the size of your dev tools": "调整开发工具显示大小",
  Small: "小",
  Medium: "中",
  Large: "大",
  "Hide Dev Tools for this session": "本次会话隐藏开发工具",
  "Hide Dev Tools until you restart your dev server, or 1 day.": "隐藏开发工具，直到重启开发服务或 1 天后恢复。",
  "Hide Dev Tools until you restart your dev server, or 1 day": "隐藏开发工具，直到重启开发服务或 1 天后恢复",
  Hide: "隐藏",
  "Hide Dev Tools shortcut": "隐藏开发工具快捷键",
  "Set a custom keyboard shortcut to toggle visibility.": "设置用于切换显示状态的自定义快捷键。",
  "Set a custom keyboard shortcut to toggle visibility": "设置用于切换显示状态的自定义快捷键",
  "Record Shortcut": "录制快捷键",
  "Disable Dev Tools for this project": "在当前项目中禁用开发工具",
  "To disable this UI completely, set": "如需完全禁用这个界面，请设置",
  "To disable this UI completely": "如需完全禁用这个界面",
  "in your": "在你的",
  "file.": "文件中。",
};

function translateNodeText(node: Node) {
  if (node.nodeType !== Node.TEXT_NODE) {
    return;
  }

  const current = node.textContent ?? "";
  const key = current.trim();
  if (!key) {
    return;
  }

  const translated = DEV_INDICATOR_TEXT[key];
  if (translated) {
    node.textContent = current.replace(key, translated);
  }
}

function translateElementAttributes(element: Element) {
  for (const attr of ["aria-label", "title"]) {
    const value = element.getAttribute(attr);
    if (!value) {
      continue;
    }

    const translated = DEV_INDICATOR_TEXT[value.trim()];
    if (translated) {
      element.setAttribute(attr, translated);
    }
  }
}

const observedRoots = new WeakSet<Node>();

function localizeDevIndicator(root: Node) {
  const queryRoot = root as Node & {
    querySelectorAll?: (selectors: string) => {
      forEach: (callback: (element: Element) => void) => void;
    };
  };
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  while (node) {
    translateNodeText(node);
    node = walker.nextNode();
  }

  if (root instanceof Element) {
    translateElementAttributes(root);
  }

  queryRoot.querySelectorAll?.("[aria-label], [title]").forEach(translateElementAttributes);
  queryRoot.querySelectorAll?.("*").forEach((element) => {
    if (element.shadowRoot) {
      localizeDevIndicator(element.shadowRoot);
    }
  });
}

export function NextDevIndicatorLocalizer() {
  useEffect(() => {
    if (process.env.NODE_ENV !== "development") {
      return;
    }

    const run = () => {
      localizeDevIndicator(document.body);
    };

    const observeRoot = (root: Node) => {
      if (observedRoots.has(root)) {
        return;
      }
      observedRoots.add(root);

      const observer = new MutationObserver(() => {
        run();
        document.querySelectorAll("*").forEach((element) => {
          if (element.shadowRoot) {
            observeRoot(element.shadowRoot);
          }
        });
      });

      observer.observe(root, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
        attributeFilter: ["aria-label", "title"],
      });

      return observer;
    };

    run();
    const bodyObserver = observeRoot(document.body);
    const interval = window.setInterval(run, 500);

    return () => {
      bodyObserver?.disconnect();
      window.clearInterval(interval);
    };
  }, []);

  return null;
}
