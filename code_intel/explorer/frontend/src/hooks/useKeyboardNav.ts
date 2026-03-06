import { useEffect, useCallback } from "react";

interface UseKeyboardNavOptions {
  onEscape: () => void;
  onSlash: () => void;
  onQuestionMark: () => void;
  onEnter: () => void;
  onArrow: (direction: "up" | "down" | "left" | "right") => void;
  onTab: () => void;
  onBackspace?: () => void;
  onCmdF?: () => void;
  enabled: boolean;
}

/**
 * Global keyboard shortcut handler with scope-aware dispatch.
 * Disables all shortcuts when focused on INPUT, TEXTAREA, or SELECT elements.
 */
export function useKeyboardNav(options: UseKeyboardNavOptions): void {
  const handler = useCallback(
    (e: KeyboardEvent) => {
      if (!options.enabled) return;

      // Input guard: skip ALL shortcut handling when focused on form elements
      const tag = (e.target as HTMLElement)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
        // Allow Escape to blur the input field
        if (e.key === "Escape") {
          (e.target as HTMLElement).blur();
        }
        return;
      }

      // Cmd+F / Ctrl+F: prevent browser find, focus search input
      if (e.key === "f" && (e.metaKey || e.ctrlKey)) {
        if (options.onCmdF) {
          e.preventDefault();
          options.onCmdF();
          return;
        }
      }

      switch (e.key) {
        case "Escape":
          options.onEscape();
          break;
        case "/":
          e.preventDefault();
          options.onSlash();
          break;
        case "?":
          options.onQuestionMark();
          break;
        case "Enter":
          options.onEnter();
          break;
        case "ArrowUp":
          e.preventDefault();
          options.onArrow("up");
          break;
        case "ArrowDown":
          e.preventDefault();
          options.onArrow("down");
          break;
        case "ArrowLeft":
          e.preventDefault();
          options.onArrow("left");
          break;
        case "ArrowRight":
          e.preventDefault();
          options.onArrow("right");
          break;
        case "Tab":
          e.preventDefault();
          options.onTab();
          break;
        case "Backspace":
          e.preventDefault();
          options.onBackspace?.();
          break;
      }
    },
    [options],
  );

  useEffect(() => {
    document.addEventListener("keydown", handler);
    return () => document.removeEventListener("keydown", handler);
  }, [handler]);
}
