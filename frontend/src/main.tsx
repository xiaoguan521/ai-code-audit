import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./styles.css";

// 表格横向/纵向滚动条默认隐藏，滑动时自动显示，停止滚动后自动淡出隐藏
const scrollTimers = new WeakMap<Element, number>();
document.addEventListener(
  "scroll",
  (event) => {
    const target = event.target;
    if (!(target instanceof HTMLElement)) return;
    if (!target.classList.contains("table-wrap") && !target.classList.contains("dept-table-wrap")) return;
    target.classList.add("is-scrolling");
    const prev = scrollTimers.get(target);
    if (prev !== undefined) window.clearTimeout(prev);
    const next = window.setTimeout(() => {
      target.classList.remove("is-scrolling");
      scrollTimers.delete(target);
    }, 900);
    scrollTimers.set(target, next);
  },
  true
);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>
);
