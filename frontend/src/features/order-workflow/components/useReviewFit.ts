import { useEffect, useRef } from "react";

export function useReviewFit(compact: boolean, sideBySide: boolean, hasSheet: boolean) {
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const pane = root.current;
    if (!pane || !hasSheet || typeof ResizeObserver === "undefined") return;
    let frame = 0;
    const fit = () => {
      const canvas = pane.querySelector<HTMLElement>(".step3-overlay-canvas");
      const table = pane.querySelector<HTMLTableElement>("table.sheet-table");
      const wrap = table?.parentElement;
      const available = (el: HTMLElement) => Math.max(80, window.innerHeight - Math.max(0, el.getBoundingClientRect().top + window.scrollY) - 24);
      if (canvas) {
        const image = canvas.querySelector("img");
        const height = available(canvas);
        canvas.style.setProperty("--fax-height", height + "px");
        canvas.style.width = image?.naturalHeight
          ? Math.min(canvas.parentElement!.clientWidth, height * image.naturalWidth / image.naturalHeight) + "px"
          : "100%";
      }
      if (!table || !wrap) return;
      table.style.removeProperty("zoom");
      if (!compact || !sideBySide || window.innerWidth < 960 || !wrap.clientWidth) return;
      const scale = Math.min(1, available(table) / table.offsetHeight, (wrap.clientWidth - 3) / table.scrollWidth);
      if (scale > 0) {
        table.style.zoom = String(scale);
        const bounds = table.getBoundingClientRect();
        const correction = Math.min(1, available(table) / bounds.height, (wrap.clientWidth - 3) / bounds.width);
        if (correction < 1) table.style.zoom = String(scale * correction * 0.97);
      }
    };
    const schedule = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(fit);
    };
    const resize = new ResizeObserver(schedule);
    resize.observe(pane);
    const page = pane.closest("main");
    if (page) resize.observe(page);
    const changes = new MutationObserver(schedule);
    changes.observe(page ?? pane, { childList: true, subtree: true });
    pane.addEventListener("load", schedule, true);
    window.addEventListener("resize", schedule);
    document.addEventListener("toggle", schedule, true);
    schedule();
    return () => {
      resize.disconnect();
      changes.disconnect();
      pane.removeEventListener("load", schedule, true);
      window.removeEventListener("resize", schedule);
      document.removeEventListener("toggle", schedule, true);
      cancelAnimationFrame(frame);
    };
  }, [compact, sideBySide, hasSheet]);
  return root;
}
